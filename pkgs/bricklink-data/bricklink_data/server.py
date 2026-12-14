"""HTTP: Übersicht (/), Werkzeuge (/w/<name>, Daten unter /api/tools/<name>), System (/system),
Zustand (/api/status), Metriken (/metrics), Lese-API für bricklink-mcp (api.py) und die
Kontingent-Freigabe (POST /api/quota/acquire). Nur lesend — Jobs startet der Zeitplan oder die CLI."""

from __future__ import annotations

import hmac
import json
import logging
import re
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from . import api, graph, haendler, jobs, reports, sellers, snapshots, tools, ui
from .context import Context
from .state import Quota, quota_day

log = logging.getLogger("bricklink-data.server")

PAGE_TTL = 600
# Handlungslisten der Übersicht: Werkzeug, Ansicht.
OVERVIEW_CARDS = [("lager", {"view": "runter"}), ("nachkaufen", {"view": "fehlt"}), ("crossselling", {"view": "kaufen"}), ("partout", {})]
# Alte Adressen (Lesezeichen) auf die Werkzeuge.
MOVED = {"/preise": "/w/lager", "/r/roi": "/w/lager", "/r/market_top": "/w/nachkaufen?view=alle", "/r/finance": "/w/umsatz",
         "/r/shop_top": "/w/umsatz?view=teile", "/w/ergaenzungen": "/w/crossselling", "/w/zerlegen": "/w/partout"}


# Seiten, die den gewählten Shop (Cookie „shop“) übernehmen, wenn die Adresse keinen nennt.
SHOP_SCOPED = ("/", "/system", "/w/", "/api/tools/")


def shop_of(ctx: Context, query: dict[str, str]) -> str:
    """Gewählter Shop (slug) oder "" für alle — nur, wenn es ihn in den Einstellungen gibt."""
    v = query.get("store") or ""
    return v if v in {st.slug for st in ctx.settings.bl.stores} else ""


def nav(ctx: Context, shop: str = "") -> ui.Nav:
    specs = [tools.spec(ctx, n) for n in tools.TOOLS]
    links = ([("Übersicht", "/")] + [(sp["title"], f"/w/{sp['name']}") for sp in specs if not sp.get("hidden")]
             + [("Map", "/map"), ("System", "/system")])
    return {"links": links, "shops": [(st.slug, st.label) for st in ctx.settings.bl.stores], "shop": shop}


def system_page(ctx: Context, status: dict[str, Any], shop: str = "") -> bytes:
    return ui.dashboard(status, tools.coverage(ctx), nav(ctx, shop))


def metrics(status: dict[str, Any]) -> bytes:
    out = ["# TYPE bricklink_data_healthy gauge", f"bricklink_data_healthy {int(status['healthy'])}"]
    for name, job in status["jobs"].items():
        out.append(f'bricklink_data_job_last_success_timestamp_seconds{{job="{name}"}} {job["last_ok_timestamp"] or 0}')
        out.append(f'bricklink_data_job_last_run_ok{{job="{name}"}} {int(job["last_run_ok"])}')
        out.append(f'bricklink_data_job_last_duration_seconds{{job="{name}"}} {job["last_duration_seconds"] or 0}')
    for s in status["stores"]:
        out.append(f'bricklink_data_api_requests_used{{store="{s["slug"]}"}} {s["api_used_today"]}')
        out.append(f'bricklink_data_api_budget{{store="{s["slug"]}"}} {s["api_budget"]}')
        out.append(f'bricklink_data_web_token_age_days{{store="{s["slug"]}"}} {s["web_token_age_days"] or 0}')
    out.append(f"bricklink_data_known_active_combos {status['priceguide'].get('known_active_combos', 0)}")
    sp = status["priceguide"].get("sales") or {}
    out.append(f"bricklink_data_sales_targets {sp.get('targets', 0)}")
    out.append(f"bricklink_data_sales_fetched_total {sp.get('fetched_total', 0)}")
    out.append(f"bricklink_data_sales_capped_lists {sp.get('capped_lists', 0)}")
    for t, sweep in (status["priceguide"].get("discover") or {}).items():
        out.append(f'bricklink_data_discover_cursor{{type="{t}"}} {sweep.get("cursor", 0)}')
        out.append(f'bricklink_data_discover_total{{type="{t}"}} {sweep.get("total", 0)}')
    for i, used in enumerate(status["priceguide"].get("affiliate_used_24h", [])):
        out.append(f'bricklink_data_affiliate_requests_24h{{key="{i}"}} {used}')
    out.append(f"bricklink_data_affiliate_cap_24h {status['priceguide'].get('affiliate_cap_24h', 0)}")
    cov = status["priceguide"]["coverage"]
    out.append(f"bricklink_data_priceguide_universe {cov.get('universe', 0)}")
    for d in (1, 7, 30):
        out.append(f'bricklink_data_priceguide_fresh{{window="{d}d"}} {cov.get(f"fresh_{d}d", 0)}')
    hs = status.get("sellers") or {}
    if hs.get("enabled"):
        out.append(f"bricklink_data_sellers_bytes_today {(hs.get('traffic_today') or {}).get('bytes', 0)}")
        out.append(f"bricklink_data_sellers_stores {hs.get('stores', 0)}")
        out.append(f"bricklink_data_sellers_last_fetch_timestamp_seconds {hs.get('last_fetch') or 0}")
    for dataset, v in status["snapshots"].items():
        out.append(f'bricklink_data_snapshot_days{{dataset="{dataset}"}} {v["days"]}')
    for kind, n in status["bytes"].items():
        out.append(f'bricklink_data_bytes{{kind="{kind}"}} {n}')
    return ("\n".join(out) + "\n").encode()


class App:
    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx
        self._cache: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def overview(self, shop: str = "") -> dict[str, Any]:
        """Startseiten-Zahlen je Shop, 10 Minuten gehalten (Umsatz und Lager; die Listen cachen die Werkzeuge)."""
        key = json.dumps([shop] + [self.ctx.state.get(k) for k in ("snapshot:shop", "snapshot:sales")])
        with self._lock:
            hit = self._cache.get(key)
            if hit and time.time() - hit[0] < PAGE_TTL:
                return hit[1]
        result = reports.overview(self.ctx, shop)
        with self._lock:
            if len(self._cache) > 16:
                self._cache.clear()
            self._cache[key] = (time.time(), result)
        return result

    def overview_page(self, shop: str = "") -> bytes:
        ctx = self.ctx
        cards = [(tools.run(ctx, name, {**p, "limit": "4", "store": shop}), f"/w/{name}" + (f"?view={p['view']}" if p.get("view") else ""))
                 for name, p in OVERVIEW_CARDS]
        hueter = tools.run(ctx, "lager", {"view": "hueter", "limit": "1", "store": shop})
        head, worth = hueter["summary"][0], hueter["summary"][1]
        ov = {**self.overview(shop), "dead": {"lots": hueter["total"], "value": worth.get("value"), "label": head["label"], "rule": head.get("detail")}}
        stores = [s.label for s in ctx.settings.bl.stores]
        return ui.overview(jobs.status(ctx), ov, cards, tools.coverage(ctx), nav(ctx, shop), stores, ctx.settings.shop_sync_minutes)

    def acquire(self, query: dict[str, str]) -> tuple[int, str, bytes]:
        """Kontingent-Freigabe für Store-API-Calls anderer Dienste (bricklink-mcp), VOR jedem
        Call. Ein Zähler je Shop und BrickLink-Tag (06:00 UTC); interactive darf bis zum
        Gesamtdeckel, die Hintergrund-Jobs halten ihm `interactive_reserve` frei."""
        s = self.ctx.settings
        store, cls = query.get("store", ""), query.get("class", "interactive")
        if store not in {st.slug for st in s.bl.stores}:
            return _json(400, {"ok": False, "reason": f"unbekannter Shop {store!r}"})
        if cls != "interactive":
            return _json(400, {"ok": False, "reason": "nur class=interactive"})
        try:
            n = int(query.get("n") or 1)
        except ValueError:
            n = 0
        if not 1 <= n <= 50:
            return _json(400, {"ok": False, "reason": "n muss 1..50 sein"})
        try:
            got = self.ctx.state.acquire(store, n, cls, class_cap=s.api_cap, total_cap=s.api_cap, keep_free=0)
        except Quota as exc:
            return _json(429, {"ok": False, "store": store, "reason": str(exc), **self.ctx.state.quota_detail(store)})
        return _json(200, {"ok": True, "store": store, "n": n, "day": quota_day(), **got})

    def _agent_ok(self, auth: str) -> bool:
        """Der Händler-Abrufer auf dem NAS weist sich mit dem gemeinsamen Token aus."""
        token = self.ctx.settings.seller_token
        return bool(token) and hmac.compare_digest(auth.encode(), f"Bearer {token}".encode())

    def snapshot(self, body: bytes, headers: dict[str, str]) -> tuple[int, str, bytes]:
        """Datenstand einer BrickLink-Shopseite aus dem Browser (Erfassung noch nicht ausgerollt, siehe snapshots.py).
        Erreichbar nur hinter der Anmeldung (oauth2-proxy); der eigene Kopf verhindert, dass eine fremde
        Seite im selben Browser per Formular etwas einschleust (der Browser schickt ihn nur same-origin)."""
        if headers.get("x-bricklink-snapshot") != "1":
            return _json(403, {"ok": False, "reason": "Kopf X-Bricklink-Snapshot fehlt"})
        try:
            payload = json.loads(body.decode("utf-8") or "{}")
        except (UnicodeDecodeError, ValueError):
            return _json(400, {"ok": False, "reason": "kein JSON"})
        if not isinstance(payload, dict):
            return _json(400, {"ok": False, "reason": "kein Objekt"})
        return _json(*snapshots.store(self.ctx, payload))

    def handle_post(self, path: str, query: dict[str, str], body: bytes = b"", auth: str = "",
                    headers: dict[str, str] | None = None) -> tuple[int, str, bytes]:
        if path == "/api/quota/acquire":
            return self.acquire(query)
        if path == "/api/shops/snapshot":
            return self.snapshot(body, headers or {})
        if path == "/api/sellers/ingest":
            if not self._agent_ok(auth):
                return _json(403, {"ok": False, "reason": "Token fehlt oder falsch"})
            try:
                at, status, wire = float(query["at"]), int(query["status"]), int(query.get("wire") or len(body))
            except (KeyError, ValueError):
                return _json(400, {"ok": False, "reason": "at, status, wire"})
            return _json(200, sellers.ingest(self.ctx, query.get("path") or "", at, status, wire, body, _agent(query),
                                             location=query.get("location") or None))
        return 404, "text/plain", b"not found\n"

    def handle_agent(self, path: str, query: dict[str, str], auth: str) -> tuple[int, str, bytes] | None:
        if path != "/api/sellers/next":
            return None
        if not self._agent_ok(auth):
            return _json(403, {"ok": False, "reason": "Token fehlt oder falsch"})
        sellers.heartbeat(self.ctx, _agent(query), query.get("v"))
        return _json(200, sellers.next_path(self.ctx, agent=_agent(query)))

    def handle(self, path: str, query: dict[str, str]) -> tuple[int, str, bytes]:
        ctx = self.ctx
        if path == "/healthz":
            return 200, "text/plain", b"ok\n"
        if path == "/api/status":
            return _json(200, jobs.status(ctx))
        if path == "/metrics":
            return 200, "text/plain; version=0.0.4", metrics(jobs.status(ctx))
        shop = shop_of(ctx, query)
        if path == "/":
            return 200, "text/html; charset=utf-8", self.overview_page(shop)
        if path == "/system":
            return 200, "text/html; charset=utf-8", system_page(ctx, jobs.status(ctx), shop)
        if path in MOVED or path.startswith("/r/"):
            return 302, MOVED.get(path, "/"), b""
        if path.startswith("/w/") and path[3:] in tools.TOOLS:
            return 200, "text/html; charset=utf-8", ui.tool_page(tools.spec(ctx, path[3:]), nav(ctx, shop))
        if path == "/api/tools":
            return _json(200, tools.specs(ctx))
        if path == "/map":
            return 200, "text/html; charset=utf-8", ui.map_page(nav(ctx, shop), embed=query.get("embed") == "1")
        if path.startswith("/api/graph/"):
            store = query.get("store") or ""
            store = store if store in {st.slug for st in ctx.settings.bl.stores} else ""
            if path == "/api/graph/nodes":
                return _json(200, graph.nodes(ctx, [k for k in (query.get("keys") or "").split(",") if k], store))
            if path == "/api/graph/search":
                return _json(200, {"results": graph.search(ctx, query.get("q") or "", store)})
            if path == "/api/graph/start":
                return _json(200, {"results": graph.start(ctx, store)})
        if path.startswith("/api/tools/") and path[11:] in tools.TOOLS:
            return _json(200, tools.run(ctx, path[11:], query))
        if path.startswith("/api/export/wantedlist/") and path[23:] in tools.TOOLS:
            res = tools.run(ctx, path[23:], {**query, "limit": query.get("limit") or "500"})
            if not res.get("export"):
                return 404, "text/plain", b"kein Export\n"
            return 200, "application/xml; charset=utf-8", tools.wanted_list_xml(res["rows"])
        routed = api.handle(ctx, path, query)
        if routed is not None:
            return _json(*routed)
        if path == "/api/quota":
            s = ctx.settings
            return _json(200, {"cap": s.api_cap, "interactive_reserve": s.interactive_reserve,
                               "background_budget": s.api_budget,
                               "stores": {st.slug: ctx.state.quota_detail(st.slug) for st in s.bl.stores}})
        if path == "/api/sellers/status":
            return _json(200, sellers.status(ctx))
        if path == "/api/shops/snapshot":
            last = snapshots.latest(ctx, query.get("u") or "")
            return _json(200, {"last": last.get("at_ts") if last else None, "min_gap": snapshots.MIN_GAP})
        if path == "/api/market/rows":
            since = int(query.get("since") or 0)
            return _json(200, reports.market_rows(ctx, since, query.get("limit") or 2000))
        return 404, "text/plain", b"not found\n"


def _agent(query: dict[str, str]) -> str:
    """Name des Abrufers (je Ausgang/IP einer); unbekannte Form = der erste."""
    a = query.get("agent") or sellers.AGENT
    return a if re.fullmatch(r"[a-z0-9-]{1,32}", a) else sellers.AGENT


def _json(code: int, data: Any) -> tuple[int, str, bytes]:
    return code, "application/json", json.dumps(data, default=str).encode()


def make_server(ctx: Context) -> ThreadingHTTPServer:
    app = App(ctx)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            self.do_GET(post=True)

        def do_GET(self, post: bool = False) -> None:  # noqa: N802
            url = urlsplit(self.path)
            try:
                query = dict(parse_qsl(url.query, keep_blank_values=True))
                # Gewählter Shop aus dem Cookie, wenn die Adresse keinen nennt (nur für die Seiten und Werkzeuge).
                if "store" not in query and (url.path == "/" or url.path.startswith(SHOP_SCOPED[1:])):
                    jar = SimpleCookie(self.headers.get("Cookie") or "")
                    if "shop" in jar:
                        query["store"] = jar["shop"].value
                length = int(self.headers.get("Content-Length") or 0)
                # Nur der Händler-Abrufer schickt Inhalt (eine Länderseite, gzip, < 1 MB); 8 MB Deckel.
                data = self.rfile.read(min(length, 8 << 20)) if length else b""
                auth = self.headers.get("Authorization") or ""
                if post:
                    code, ctype, body = app.handle_post(url.path, query, data, auth,
                                                        {k.lower(): v for k, v in self.headers.items()})
                else:
                    code, ctype, body = app.handle_agent(url.path, query, auth) or app.handle(url.path, query)
            except Exception as exc:  # noqa: BLE001
                log.exception("Anfrage %s fehlgeschlagen", self.path)
                code, ctype, body = 500, "text/plain; charset=utf-8", f"{type(exc).__name__}: {exc}\n".encode()
            self.send_response(code)
            if code == 302:
                self.send_header("Location", ctype)
                ctype = "text/plain"
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            return

    return ThreadingHTTPServer((ctx.settings.host, ctx.settings.port), Handler)


def _warm(ctx: Context) -> None:
    """Hält die Werkzeug-Grundlagen der Übersicht warm (Ledger-Scans dauern Sekunden), damit die
    Startseite sofort lädt. Läuft nacheinander, nie parallel zu sich selbst."""
    app = App(ctx)
    while True:
        try:
            haendler.current(ctx, wait=0)  # Händler-Zuordnung im Hintergrund neu rechnen, sobald neue Daten da sind
            for shop in ["", *(st.slug for st in ctx.settings.bl.stores)]:
                app.overview_page(shop)
            graph.get(ctx, wait=0)  # Map-Index im Hintergrund bauen/erneuern, bevor jemand klickt
        except Exception:  # noqa: BLE001 - Vorwärmen darf nie stören
            log.exception("Vorwärmen der Übersicht fehlgeschlagen")
        time.sleep(tools.CACHE_TTL - 60)


def serve(ctx: Context) -> None:
    ctx.lake.clean_tmp()
    jobs.track_tokens(ctx)
    if not ctx.state.get("first_start"):
        ctx.state.set("first_start", time.time())
    jobs.Scheduler(ctx).start()
    jobs.ShopSync(ctx).start()
    threading.Thread(target=_warm, args=(ctx,), name="warm", daemon=True).start()
    server = make_server(ctx)
    log.info("bricklink-data auf %s:%s, Daten in %s", ctx.settings.host, ctx.settings.port, ctx.settings.data_dir)
    server.serve_forever()

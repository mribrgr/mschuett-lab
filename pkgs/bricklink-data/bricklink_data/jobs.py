"""Ablauf: Tageslauf (Katalog → Shops → Preis-Guide), Zeitplan und Gesamtzustand.

Ein Prozess, ein Zeitplan im selben Pod wie der HTTP-Dienst: das PVC ist ReadWriteOnce, ein
CronJob-Pod daneben ginge nur, solange der Cluster ein Node bleibt.
"""

from __future__ import annotations

import fcntl
import hashlib
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

from . import catalog, discover, graph, haendler, priceguide, relations, roi, sales, sellers, sets, shops, worker
from .context import Context
from .state import quota_day, today

log = logging.getLogger("bricklink-data.jobs")

# Set-Inhalte vor dem Verkaufs-Ledger: sie nehmen sich ihr kleines Tagesbudget, der Ledger den Rest.
# Reihenfolge = Tageslauf. relations zuletzt: braucht Ledger (sales) und Lager (shops).
JOBS = {"catalog": catalog, "shops": shops, "priceguide": priceguide, "discover": discover, "sets": sets, "sales": sales, "roi": roi,
        "relations": relations}
# Ein Tageslauf plus Puffer; älter heißt: der Lauf ist ausgefallen.
MAX_AGE_HOURS = 26
RETRY_HOURS = 3


# Web-Tokens gelten 30 Tage und sind nur im Browser erneuerbar. Gewarnt wird vorher, damit
# keine Lücke entsteht: 2026 lagen zwei abgelaufene Tokens zwei Monate unbemerkt herum.
TOKEN_DAYS = 30
TOKEN_WARN_DAYS = 25


def track_tokens(ctx: Context) -> None:
    """Merkt sich, seit wann jedes Web-Token im Dienst ist (Fingerabdruck, nicht der Wert).
    Das ist frühestens der Tag der Erzeugung — die Warnung kommt also eher zu spät als zu früh,
    aber ein abgelaufenes Token meldet ohnehin der scheiternde Tageslauf."""
    for store in ctx.settings.bl.stores:
        if not store.has_web:
            continue
        mark = hashlib.sha256(store.web_token.encode()).hexdigest()[:16]
        key = f"webtoken:{store.slug}"
        if (ctx.state.get(key) or {}).get("mark") != mark:
            ctx.state.set(key, {"mark": mark, "since": time.time()})


class Busy(Exception):
    pass


class _Lock:
    """Dateisperre statt Thread-Lock: auch ein `kubectl exec … run` daneben muss draußen bleiben."""

    def __init__(self, ctx: Context) -> None:
        self._path = os.path.join(ctx.settings.data_dir, "run.lock")

    def __enter__(self) -> "_Lock":
        self._fh = open(self._path, "w")
        try:
            fcntl.flock(self._fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._fh.close()
            raise Busy("Es läuft bereits ein Job.") from exc
        return self

    def __exit__(self, *_exc: Any) -> None:
        fcntl.flock(self._fh, fcntl.LOCK_UN)
        self._fh.close()


def _call(ctx: Context, isolate: bool, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    return worker.run(ctx, fn, *args, **kwargs) if isolate else fn(ctx, *args, **kwargs)


def _run(ctx: Context, name: str, day: str, isolate: bool = False) -> dict[str, Any]:
    run_id = ctx.state.run_start(name, day)
    started = time.time()
    try:
        detail = _call(ctx, isolate, JOBS[name].run, day)
        ok = True
    except Exception as exc:  # noqa: BLE001 - der Fehler gehört in den Lauf, nicht in den Prozess
        log.exception("Job %s fehlgeschlagen", name)
        detail = {"error": f"{type(exc).__name__}: {exc}"[:2000]}
        ok = False
    ctx.state.run_finish(run_id, ok, detail)
    log.info("Job %s %s in %.0fs", name, "ok" if ok else "FEHLER", time.time() - started)
    return {"ok": ok, **detail}


def run_job(ctx: Context, name: str, day: str | None = None) -> dict[str, Any]:
    with _Lock(ctx):
        return _run(ctx, name, day or today())


def run_daily(ctx: Context, day: str | None = None, force: bool = False, isolate: bool = False) -> dict[str, Any]:
    """Alle Jobs, die heute noch keinen erfolgreichen Lauf haben, in fester Reihenfolge. `isolate`: je Job ein
    eigener Prozess (worker.py) — im Dienst, damit er ihren Speicher nicht behält."""
    day = day or today()
    out: dict[str, Any] = {}
    track_tokens(ctx)
    with _Lock(ctx):
        for name in JOBS:
            if not force and ctx.state.ok_on(name, day):
                continue
            out[name] = _run(ctx, name, day, isolate)
        ctx.lake.prune_raw(ctx.settings.raw_keep_days)
        ctx.lake.prune("priceguide", ctx.settings.priceguide_keep_days)
        ctx.lake.prune("sales/lines", ctx.settings.sales_keep_days)
        for ds in ("items", "categories", "colors", "part_colors"):
            ctx.lake.prune(f"catalog/{ds}", ctx.settings.catalog_keep_days, protect=[ctx.state.get("snapshot:catalog")])
    return out


def run_leftover(ctx: Context, isolate: bool = False) -> dict[str, Any]:
    """Einzelverkäufe mit dem Rest des BrickLink-Tags (inkl. ungenutzter MCP-Reserve). Eigener
    Lauf-Name, damit der Tageslauf um 07:00 seinen `sales`-Job trotzdem fährt."""
    with _Lock(ctx):
        qday = quota_day()
        run_id = ctx.state.run_start("sales-nachlauf", today())
        try:
            detail = _call(ctx, isolate, sales.run, today(), leftover=True)
            ok = True
        except Exception as exc:  # noqa: BLE001
            log.exception("Nachlauf fehlgeschlagen")
            detail, ok = {"error": f"{type(exc).__name__}: {exc}"[:2000]}, False
        ctx.state.run_finish(run_id, ok, detail)
        ctx.state.set("sales_leftover:day", qday)
        return {"ok": ok, **detail}


def _new_job(ctx: Context, name: str, now: float) -> bool:
    """Ein Job, der gerade erst eingeführt wurde, bekommt dieselbe Schonfrist wie der Dienst beim
    Erststart — sonst meldet der Heartbeat nach jedem Deploy mit neuem Job bis zum ersten
    Tageslauf fälschlich rot."""
    key = f"job_first_seen:{name}"
    first = ctx.state.get(key)
    if first is None:
        ctx.state.set(key, now)
        first = now
    return now - first < MAX_AGE_HOURS * 3600


def status(ctx: Context) -> dict[str, Any]:
    now = time.time()
    s = ctx.settings
    jobs: dict[str, Any] = {}
    problems: list[str] = []
    # Frisch gestartet und der erste Tageslauf war noch nicht fällig: kein Befund, sonst
    # alarmiert der Heartbeat nach jedem Erst-Deploy, bevor überhaupt etwas laufen konnte.
    young = now - (ctx.state.get("first_start") or 0) < MAX_AGE_HOURS * 3600
    waiting: list[str] = []
    for name in JOBS:
        last = ctx.state.last_run(name)
        good = ctx.state.last_run(name, ok_only=True)
        age = round((now - good["finished"]) / 3600, 1) if good else None
        jobs[name] = {
            "last_ok": good and datetime.fromtimestamp(good["finished"], timezone.utc).isoformat(timespec="seconds"),
            "last_ok_age_hours": age,
            "last_ok_timestamp": good and good["finished"],
            "last_duration_seconds": good and round(good["finished"] - good["started"], 1),
            "last_run_ok": bool(last and last["ok"]),
            "last_detail": (last or {}).get("detail", {}),
        }
        off = (
            (name == "discover" and not s.affiliate_keys)
            or (name in ("sales", "sets") and not any(st.usable for st in s.bl.stores))
        )
        skipped = isinstance((last or {}).get("detail"), dict) and "skipped" in last["detail"] and last["ok"]
        if off or skipped:
            pass  # bewusst aus (z.B. ohne Affiliate-Key) — kein Befund
        elif age is None and last is None and (young or _new_job(ctx, name, now)):
            waiting.append(name)
        elif age is None and not (last and last["ok"]):
            problems.append(f"{name}: noch kein erfolgreicher Lauf")
        elif age > MAX_AGE_HOURS:
            problems.append(f"{name}: letzter Erfolg vor {age} h")
    token_age: dict[str, float | None] = {}
    for st in s.bl.stores:
        since = (ctx.state.get(f"webtoken:{st.slug}") or {}).get("since")
        age_days = round((now - since) / 86400, 1) if since and st.has_web else None
        token_age[st.slug] = age_days
        if not st.has_web:
            problems.append(f"Web-Token {st.label}: fehlt")
        elif age_days is not None and age_days >= TOKEN_DAYS:
            problems.append(f"Web-Token {st.label}: seit {age_days:.0f} Tagen im Dienst, vermutlich abgelaufen — erneuern")
        elif age_days is not None and age_days >= TOKEN_WARN_DAYS:
            problems.append(f"Web-Token {st.label}: läuft in etwa {TOKEN_DAYS - age_days:.0f} Tagen ab — jetzt erneuern")
    backup = ctx.state.get("state_backup") or {}
    if backup and now - backup.get("at", 0) > 50 * 3600:
        problems.append(f"Sicherungskopie state.db seit {(now - backup['at']) / 3600:.0f} h nicht erneuert")
    hs = sellers.status(ctx)
    if hs["enabled"]:
        for name, ag in (hs.get("agents") or {}).items():
            if now - ag.get("at", 0) > 7 * 86400:
                continue  # stillgelegter Ausgang
            if now - ag.get("at", 0) > 3 * hs["interval_minutes"] * 60:
                problems.append(f"Händler-Sync: Abrufer {name} meldet sich seit {(now - ag['at']) / 60:.0f} min nicht")
            elif (ag.get("pause") or {}).get("streak", 0) >= 3:
                problems.append(f"Händler-Sync ({name}): {ag['pause']['streak']}× zurückgezogen ({ag['pause'].get('reason')})")
    sync = ctx.state.get("shop:sync") or {}
    if sync and not sync.get("ok"):
        problems.append(f"Shop-Abgleich (30 Min): {sync.get('error', 'fehlgeschlagen')}"[:300])
    try:
        with _Lock(ctx):
            running = False
    except Busy:
        running = True
    datasets = ("catalog/items", "shop/inventory", "shop/orders", "shop/order_items", "priceguide", "sales/lines", "sets/inventory",
                "sellers/changes")
    return {
        "healthy": not problems,
        "problems": problems,
        "waiting": waiting,
        # Läuft gerade ein Job, ist „überfällig" noch kein Befund (Heartbeat wartet dann ab).
        "running": running,
        "jobs": jobs,
        "priceguide": {
            "backend": "affiliate" if s.affiliate_keys else "store_api",
            "blocks": list(s.api_blocks),
            "affiliate_keys": len(s.affiliate_keys),
            "affiliate_cap_24h": s.affiliate_daily_requests,
            "discover": {t: ctx.state.get(f"discover:sweep:{t}") or {} for t in ("P", "G")},
            "known_active_combos": ctx.state.active_count(),
            "sales": ctx.state.get("sales:progress") or {},
            "sales_next": ctx.state.get("sales:next") or [],
            "sales_order": s.sales_order,
            "affiliate_used_24h": [
                ctx.state.window_used("aff:" + hashlib.sha256(k.encode()).hexdigest()[:12]) for k in s.affiliate_keys
            ],
            "coverage": ctx.state.get("priceguide:coverage") or {},
        },
        "stores": [
            {
                "slug": st.slug,
                "label": st.label,
                "api": st.usable,
                "web": st.has_web,
                "web_token_age_days": token_age[st.slug],
                "api_used_today": ctx.state.used(st.slug),
                "api_budget": s.api_budget,
                "api_cap": s.api_cap,
                "api_by_class": ctx.state.quota_detail(st.slug)["classes"],
                "synced_at": ctx.state.get(f"shop:synced:{st.slug}"),
            }
            for st in s.bl.stores
        ],
        "snapshots": {d: {"days": len(ctx.lake.days(d)), "latest": ctx.lake.latest(d)} for d in datasets},
        "bytes": ctx.lake.usage(),
        "schedule": {"run_hour_utc": s.run_hour_utc, "shop_sync_minutes": s.shop_sync_minutes},
        "shop_sync": {k: v for k, v in sync.items() if k != "detail"},
        # Quelle je Shop aus dem jüngeren von 30-Min-Abgleich und Tageslauf (Web-Export oder Store-API-Rückfall).
        "shop_sources": {
            slug: d.get("source")
            for slug, d in (
                (sync.get("detail") or {})
                if sync.get("ok") and sync.get("at", 0) > ((ctx.state.last_run("shops", ok_only=True) or {}).get("finished") or 0)
                else {}
            ).items()
            if isinstance(d, dict)
        },
        "state_backup": backup,
        "sets": _sets_status(ctx),
        "sellers": hs,
        "roi": {k: v for k, v in (ctx.state.get("roi:model") or {}).items() if k in ("day", "stores")},
        "history": {
            "quota": ctx.state.quota_history(14),
            "ledger": [
                {"day": r["day"], "finished": r["finished"], "fetched_total": (r["detail"] or {}).get("fetched_total"),
                 "lines": (r["detail"] or {}).get("lines"), "requests": (r["detail"] or {}).get("requests")}
                for r in ctx.state.job_history("sales", 60) if (r["detail"] or {}).get("fetched_total") is not None
            ],
        },
        "recent_runs": [
            {"job": r["job"], "day": r["day"], "started": r["started"], "seconds": round((r["finished"] or now) - r["started"]),
             "ok": r["ok"], "running": r["finished"] is None}
            for r in ctx.state.recent_runs(15)
        ],
    }


def _sets_status(ctx: Context) -> dict[str, Any]:
    """Stand der Set-Inhalte: was da ist (auch auf Anfrage Geholtes), was laut letztem Lauf offen ist."""
    progress = ctx.state.get("sets:progress") or {}
    done = len(sets.fetched(ctx))
    if not progress and not done:
        return {}
    return {**progress, "fetched_total": done,
            "open": max(0, progress.get("open", 0) + progress.get("fetched_total", 0) - done) if progress else None}


class ShopSync(threading.Thread):
    """Eigene Shops alle `shop_sync_minutes` abgleichen (Web-Exporte kosten kein API-Kontingent,
    die Liste offener Bestellungen einen Call). Läuft neben dem Tageslauf; der gemeinsame
    Dateizugriff ist über shops.shop_lock geregelt."""

    def __init__(self, ctx: Context) -> None:
        super().__init__(name="shop-sync", daemon=True)
        self._ctx = ctx

    def run(self) -> None:
        minutes = self._ctx.settings.shop_sync_minutes
        if minutes <= 0:
            return
        while True:
            time.sleep(minutes * 60)
            # Vor dem ersten Tageslauf gibt es keinen Vortagsstand zum Mischen: dann wartet der Abgleich.
            if not self._ctx.state.get("snapshot:shop"):
                continue
            try:
                detail = shops.run(self._ctx, today(), archive=False)
                self._ctx.state.set("shop:sync", {"at": time.time(), "ok": True, "detail": detail})
            except Exception as exc:  # noqa: BLE001 - der Abgleich darf nie sterben
                log.exception("Shop-Abgleich fehlgeschlagen")
                self._ctx.state.set("shop:sync", {"at": time.time(), "ok": False, "error": f"{type(exc).__name__}: {exc}"[:400]})


class Scheduler(threading.Thread):
    """Startet den Tageslauf ab der eingestellten Stunde; ein gescheiterter Job wird am selben
    Tag frühestens nach RETRY_HOURS noch einmal versucht."""

    def __init__(self, ctx: Context) -> None:
        super().__init__(name="scheduler", daemon=True)
        self._ctx = ctx
        self._last_attempt = 0.0

    def _index_building(self) -> bool:
        """Kein Job neben einem Index-Bau (andersherum achten die Indizes selbst auf laufende Jobs)."""
        return haendler.building(self._ctx) or graph.building()

    def due(self) -> bool:
        now = datetime.now(timezone.utc)
        if now.hour < self._ctx.settings.run_hour_utc or self._index_building():
            return False
        if all(self._ctx.state.ok_on(name, today()) for name in JOBS):
            return False
        return time.time() - self._last_attempt >= RETRY_HOURS * 3600

    def backup_due(self) -> bool:
        now = datetime.now(timezone.utc)
        return now.hour >= self._ctx.settings.state_backup_hour_utc and self._ctx.state.get("state_backup:day") != today()

    def backup(self) -> None:
        size = self._ctx.state.snapshot(os.path.join(self._ctx.settings.data_dir, "backup", "state.db"))
        self._ctx.state.set("state_backup:day", today())
        self._ctx.state.set("state_backup", {"at": time.time(), "bytes": size})

    def leftover_due(self) -> bool:
        hour = self._ctx.settings.sales_leftover_hour_utc
        return (0 <= hour < 6 and datetime.now(timezone.utc).hour == hour and not self._index_building()
                and self._ctx.state.get("sales_leftover:day") != quota_day())

    def run(self) -> None:
        while True:
            try:
                if self.backup_due():
                    self.backup()
            except Exception:  # noqa: BLE001
                log.exception("Sicherungskopie von state.db fehlgeschlagen")
            try:
                if self.leftover_due():
                    log.info("Nachlauf: %s", run_leftover(self._ctx, isolate=True))
            except Busy:
                pass
            except Exception:  # noqa: BLE001
                log.exception("Nachlauf fehlgeschlagen")
            try:
                if self.due():
                    self._last_attempt = time.time()
                    log.info("Tageslauf: %s", run_daily(self._ctx, isolate=True))
            except Busy:
                pass
            except Exception:  # noqa: BLE001 - der Zeitplan darf nie sterben
                log.exception("Zeitplan-Durchlauf fehlgeschlagen")
            time.sleep(60)

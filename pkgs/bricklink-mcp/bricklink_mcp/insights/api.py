"""HTTP-API für die Browser-Erweiterung („BrickLink Insights").

Läuft als EIGENER Container im bricklink-mcp-Pod, ohne Store-Credentials: er sieht nur
/data/insights (insights.db) und den OpenWebUI-Dienst. Öffentlich erreichbar über die
HTTPRoute /bricklink-insights/ auf den chat-Hostnamen.

Anmeldung = Chat-Anmeldung: Die Erweiterung liest das OpenWebUI-Cookie `token`
(JWT, 4 Wochen gültig, gesetzt beim kanidm-Login auf chat.steinaberfein.de) und
schickt es als Bearer. Geprüft wird es hier NICHT selbst (dafür bräuchte es
WEBUI_SECRET_KEY, mit dem man beliebige Admin-Tokens bauen könnte), sondern per
`GET /api/v1/auths/` bei OpenWebUI — das prüft Signatur, Ablauf und Konto. Ergebnis
5 Minuten gecacht. Welche Shops ein Konto sehen darf, steht in INSIGHTS_USERS
(aus modules/bricklink-mcp.nix).

Schreibend ist nur die Abruf-Warteschlange (`fetch_queue`): eine Detailseite fordert
fehlende/alte Marktdaten an, abgearbeitet wird im MCP-Prozess (der hat Credentials und
führt das Kontingent). Pro Nutzer und Tag gedeckelt.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import urllib.request
from datetime import date
from typing import Any

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from . import db as idb
from . import query

log = logging.getLogger("bricklink-insights-api")

PREFIX = os.environ.get("INSIGHTS_PREFIX", "/bricklink-insights")
DB_PATH = os.environ.get("INSIGHTS_DB", "/data/insights/insights.db")
OWUI_URL = os.environ.get("INSIGHTS_OPENWEBUI_URL", "http://open-webui.chat.svc.cluster.local:8080").rstrip("/")
MARKET_MAX_AGE_H = float(os.environ.get("INSIGHTS_MARKET_MAX_AGE_HOURS", "24"))
ONDEMAND_PER_USER_DAY = int(os.environ.get("INSIGHTS_ONDEMAND_PER_USER_DAY", "250"))

ITEM_TYPES = set(idb.TYPE_TO_API)
ITEM_NO_RE = re.compile(r"^[A-Za-z0-9._\-]{1,40}$")


def _parse_users(raw: str) -> dict[str, list[str]]:
    """"a@x=steinaberfein|dinoland,b@y=dinoland" → {"a@x": [...], ...} (E-Mail klein)."""
    out: dict[str, list[str]] = {}
    for entry in (raw or "").split(","):
        email, _, stores = entry.partition("=")
        email = email.strip().lower()
        stores_l = [s.strip().lower() for s in stores.split("|") if s.strip()]
        if email and stores_l:
            out[email] = stores_l
    return out


USERS = _parse_users(os.environ.get("INSIGHTS_USERS", ""))

_auth_cache: dict[str, tuple[float, dict[str, Any] | None]] = {}
_auth_lock = threading.Lock()
_ondemand_count: dict[str, int] = {}


class AuthError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _verify_with_openwebui(token: str) -> dict[str, Any] | None:
    req = urllib.request.Request(
        f"{OWUI_URL}/api/v1/auths/",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return None
        raise
    except (urllib.error.URLError, TimeoutError) as exc:
        raise AuthError(503, f"OpenWebUI nicht erreichbar: {exc}") from exc


def authenticate(request: Request) -> dict[str, Any]:
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        raise AuthError(401, "Nicht angemeldet: bitte auf chat.steinaberfein.de einloggen.")
    token = header[7:].strip()
    if len(token) < 20 or len(token) > 4096:
        raise AuthError(401, "Ungültiges Token.")
    key = hashlib.sha256(token.encode()).hexdigest()
    now = time.time()
    with _auth_lock:
        hit = _auth_cache.get(key)
    if hit and now - hit[0] < 300:
        user = hit[1]
    else:
        user = _verify_with_openwebui(token)
        with _auth_lock:
            _auth_cache[key] = (now, user)
            if len(_auth_cache) > 500:
                for k in sorted(_auth_cache, key=lambda k: _auth_cache[k][0])[:250]:
                    _auth_cache.pop(k, None)
    if not user:
        raise AuthError(401, "Chat-Anmeldung abgelaufen: bitte chat.steinaberfein.de neu öffnen und einloggen.")
    email = (user.get("email") or "").strip().lower()
    stores = USERS.get(email)
    if not stores:
        raise AuthError(403, f"Konto {email or '?'} ist für BrickLink Insights nicht freigeschaltet.")
    if user.get("role") not in ("user", "admin"):
        raise AuthError(403, "Konto ist im Chat noch nicht freigegeben (Rolle pending).")
    return {"email": email, "name": user.get("name"), "stores": stores}


def _store(user: dict[str, Any], request: Request) -> str:
    wanted = (request.query_params.get("store") or "").strip().lower()
    if not wanted:
        return user["stores"][0]
    if wanted not in user["stores"]:
        raise AuthError(403, f"Shop {wanted!r} ist für dieses Konto nicht freigegeben.")
    return wanted


def _db():
    if not os.path.exists(DB_PATH):
        raise AuthError(503, "Insights-Datenbank existiert noch nicht (erster Sync läuft).")
    db = idb.connect(DB_PATH, readonly=True)
    return db


def _json(payload: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(payload, status_code=status, headers={"Cache-Control": "no-store"})


def handler(fn):
    async def wrapped(request: Request):
        try:
            user = authenticate(request)
            return _json(fn(request, user))
        except AuthError as exc:
            return _json({"error": str(exc)}, exc.status)
        except ValueError as exc:
            return _json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001
            log.exception("Fehler in %s", request.url.path)
            return _json({"error": f"Serverfehler: {type(exc).__name__}"}, 500)

    return wrapped


def _check_item(item_type: str, item_no: str) -> tuple[str, str]:
    item_type = (item_type or "").upper()[:1]
    if item_type not in ITEM_TYPES or not ITEM_NO_RE.match(item_no or ""):
        raise ValueError(f"Ungültiges Item: {item_type}:{item_no}")
    return item_type, item_no


def _request_market(user: dict[str, Any], wanted: list[tuple[str, str, int, str]]) -> list[dict[str, Any]]:
    """Fehlende/alte Marktdaten anfordern. Liefert die angeforderten Kombinationen."""
    if not wanted:
        return []
    day_key = f"{date.today().isoformat()}:{user['email']}"
    used = _ondemand_count.get(day_key, 0)
    db = idb.connect(DB_PATH)
    pending = []
    try:
        cutoff = time.time() - MARKET_MAX_AGE_H * 3600
        with idb.tx(db):
            for t, no, c, cond in wanted:
                row = db.execute(
                    "SELECT fetched_at FROM market WHERE item_type=? AND item_no=? AND color_id=? AND cond=?",
                    (t, no, c, cond),
                ).fetchone()
                if row and row[0] >= cutoff:
                    continue
                q = db.execute(
                    "SELECT attempts FROM fetch_queue WHERE item_type=? AND item_no=? AND color_id=? AND cond=?",
                    (t, no, c, cond),
                ).fetchone()
                if q and q[0] >= 3:
                    continue  # dreimal gescheitert (z.B. Item/Farbe gibt es nicht) — nicht endlos neu
                if used >= ONDEMAND_PER_USER_DAY:
                    break
                idb.enqueue(db, t, no, c, cond, 100, f"Erweiterung {user['email']}")
                used += 1
                pending.append({"item_type": t, "item_no": no, "color_id": c, "cond": cond})
    finally:
        db.close()
    _ondemand_count[day_key] = used
    return pending


# ── Endpunkte ────────────────────────────────────────────────────────────────


def me(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    db = _db()
    try:
        return {**user, "store": _store(user, request), "freshness": query.freshness(db, _store(user, request))}
    finally:
        db.close()


def lookup(request: Request, user: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    store = _store(user, request)
    items = []
    for it in (body.get("items") or [])[:500]:
        t, no = _check_item(it.get("t"), str(it.get("no") or ""))
        c = it.get("c")
        items.append((t, no, int(c) if c is not None and str(c).lstrip("-").isdigit() else None))
    db = _db()
    try:
        return {"store": store, "items": query.batch(db, store, items)}
    finally:
        db.close()


def item(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    store = _store(user, request)
    t, no = _check_item(request.path_params["type"], request.path_params["no"])
    color = request.query_params.get("color")
    db = _db()
    try:
        detail = query.item_detail(db, store, t, no)
        # Welche Marktdaten fehlen? Gewählte Farbe, sonst die Farben, die Max führt/verkauft.
        wanted: list[tuple[str, str, int, str]] = []
        if t != "P":
            combos = [(0, "N"), (0, "U")]
        elif color is not None and color.isdigit():
            combos = [(int(color), "N"), (int(color), "U")]
        else:
            own = [
                (v["color_id"], v["cond"])
                for v in detail["variants"]
                if (v.get("sales") or {}).get("qty_all") or (v.get("stock") or {}).get("qty")
            ]
            combos = own[:4]
        wanted = [(t, no, c, cond) for c, cond in combos]
    finally:
        db.close()
    want_market = request.query_params.get("market", "1") != "0"
    detail["pending_market"] = _request_market(user, wanted) if want_market else []
    detail["market_requested_for"] = [{"color_id": c, "cond": cond} for _, _, c, cond in wanted]
    return detail


def top(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    store = _store(user, request)
    qp = request.query_params
    db = _db()
    try:
        return query.ranking(
            db, store,
            metric=qp.get("metric", "qty"),
            days=int(qp.get("days", "365")),
            item_type=qp.get("type") or None,
            limit=int(qp.get("limit", "10")),
        )
    finally:
        db.close()


def signals(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    store = _store(user, request)
    flag = request.query_params.get("flag", "nachkaufen")
    if flag not in query.FLAG_TEXT:
        raise ValueError(f"Unbekanntes Signal {flag!r}")
    db = _db()
    try:
        return query.flagged(db, store, flag, limit=int(request.query_params.get("limit", "20")))
    finally:
        db.close()


def overview(request: Request, user: dict[str, Any]) -> dict[str, Any]:
    store = _store(user, request)
    db = _db()
    try:
        return query.overview(db, store, months=int(request.query_params.get("months", "12")))
    finally:
        db.close()


async def lookup_route(request: Request):
    try:
        user = authenticate(request)
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError("JSON-Objekt erwartet")
        return _json(lookup(request, user, body))
    except AuthError as exc:
        return _json({"error": str(exc)}, exc.status)
    except (ValueError, json.JSONDecodeError) as exc:
        return _json({"error": str(exc)}, 400)
    except Exception as exc:  # noqa: BLE001
        log.exception("lookup")
        return _json({"error": f"Serverfehler: {type(exc).__name__}"}, 500)


async def healthz(_request: Request):
    return PlainTextResponse("ok\n")


def build_app() -> Starlette:
    api = f"{PREFIX}/api/v1"
    routes = [
        Route(f"{PREFIX}/healthz", healthz, methods=["GET"]),
        Route(f"{api}/me", handler(me), methods=["GET"]),
        Route(f"{api}/lookup", lookup_route, methods=["POST"]),
        Route(f"{api}/item/{{type}}/{{no:path}}", handler(item), methods=["GET"]),
        Route(f"{api}/top", handler(top), methods=["GET"]),
        Route(f"{api}/signals", handler(signals), methods=["GET"]),
        Route(f"{api}/overview", handler(overview), methods=["GET"]),
    ]
    middleware = [
        # Nur Erweiterungs-Ursprünge. Webseiten (auch bricklink.com) bekommen keine
        # CORS-Freigabe — die Erweiterung fragt aus dem Hintergrundskript, nicht aus der Seite.
        Middleware(
            CORSMiddleware,
            allow_origin_regex=r"^(moz|chrome)-extension://[a-z0-9\-]+$",
            allow_methods=["GET", "POST"],
            allow_headers=["Authorization", "Content-Type"],
            max_age=600,
        )
    ]
    return Starlette(routes=routes, middleware=middleware)


app = build_app()


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not USERS:
        log.warning("INSIGHTS_USERS ist leer — jede Anfrage wird mit 403 abgelehnt")
    uvicorn.run(
        app,
        host=os.environ.get("INSIGHTS_HOST", "0.0.0.0"),
        port=int(os.environ.get("INSIGHTS_PORT", "8083")),
        proxy_headers=True,
        forwarded_allow_ips="*",
        access_log=False,
    )


if __name__ == "__main__":
    main()

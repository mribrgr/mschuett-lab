"""Datenstände von BrickLink-Shopseiten (Lots, Teile, Aufrufe, Fans, Bewertungen) — erfasst im Browser
eines Nutzers, nie vom Server: die Shopseiten stehen hinter einer Bot-Prüfung, und die umgehen wir nicht.

Bisher nur die Schnittstelle (`POST /api/shops/snapshot`) und die Ablage. Die Erfassung im Browser
(Userscript) ist bewusst noch nicht ausgerollt — erst, wenn sie sich deklarativ und mit Open Source
auf allen Geräten ausrollen lässt (Entscheidung Mauritius, 2026-12-03).

Jeder Datenstand ist eine eigene, nie überschriebene Zeile im Lake (`shops/snapshots`, Tagespartition).
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any

from .context import Context

DATASET = "shops/snapshots"
COLUMNS = {
    "username": "VARCHAR",
    "at": "TIMESTAMP",
    "client_at": "TIMESTAMP",
    "source": "VARCHAR",
    "lots": "BIGINT",
    "items": "BIGINT",
    "fans": "BIGINT",
    "views": "BIGINT",
    "feedback": "BIGINT",
    "feedback_pct": "DOUBLE",
    "data": "VARCHAR",
}
# Kennzahl → (Typ, Obergrenze). Was fehlt, bleibt leer; Unplausibles wird abgewiesen, nicht geraten.
FIELDS: dict[str, tuple[type, float]] = {
    "lots": (int, 10_000_000), "items": (int, 1_000_000_000), "fans": (int, 10_000_000), "views": (int, 1_000_000_000),
    "feedback": (int, 10_000_000), "feedback_pct": (float, 100.0),
}
MIN_GAP = 300  # höchstens ein Datenstand je Shop und 5 Minuten (Doppel-Aufrufe, Neuladen)


def _ts(v: float) -> str:
    return datetime.fromtimestamp(v, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def store(ctx: Context, payload: dict[str, Any], now: float | None = None) -> tuple[int, dict[str, Any]]:
    """Einen Datenstand prüfen und ablegen. Rückgabe (HTTP-Code, Antwort)."""
    now = now or time.time()
    user = str(payload.get("username") or "")
    if not user or len(user) > 64 or ctx.state.seller_find(user) is None:
        return 400, {"ok": False, "reason": "unbekannter Shop (nicht im Shopverzeichnis)"}
    raw = payload.get("fields") or {}
    if not isinstance(raw, dict):
        return 400, {"ok": False, "reason": "fields fehlt"}
    values: dict[str, Any] = {}
    for key, (typ, hi) in FIELDS.items():
        v = raw.get(key)
        if v is None or v == "":
            continue
        try:
            v = typ(v)
        except (TypeError, ValueError):
            return 400, {"ok": False, "reason": f"{key} ist keine Zahl"}
        if not 0 <= v <= hi:
            return 400, {"ok": False, "reason": f"{key} außerhalb des Plausiblen"}
        values[key] = v
    if not values:
        return 422, {"ok": False, "reason": "keine Kennzahl gelesen (Seitenaufbau geändert?)"}
    last = latest(ctx, user)
    if last and now - last["at_ts"] < MIN_GAP:
        return 200, {"ok": True, "skipped": "letzter Datenstand jünger als 5 min", "at": last["at"]}
    try:
        client_at = float(payload.get("client_at") or now)
    except (TypeError, ValueError):
        client_at = now
    extra = {k: str(v)[:200] for k, v in (payload.get("extra") or {}).items() if isinstance(k, str) and len(k) <= 40}
    row = (user, _ts(now), _ts(client_at), str(payload.get("source") or "")[:80],
           *(values.get(k) for k in FIELDS), json.dumps(extra, ensure_ascii=False)[:4000])
    ctx.lake.write(DATASET, _ts(now)[:10], COLUMNS, [row], part=f"snap-{time.time_ns()}")
    ctx.state.set("snapshots:version", (ctx.state.get("snapshots:version") or 0) + 1)
    return 200, {"ok": True, "stored": values}


def history(ctx: Context, username: str, limit: int = 100) -> list[dict[str, Any]]:
    if not ctx.lake.days(DATASET):
        return []
    con = ctx.lake.con()
    try:
        cur = con.execute(
            f"SELECT * FROM read_parquet('{ctx.lake.glob(DATASET)}', hive_partitioning=true, union_by_name=true) "
            "WHERE username = ? ORDER BY \"at\" DESC LIMIT ?", [username, limit])
        names = [d[0] for d in cur.description]
        out = []
        for r in cur.fetchall():
            d = dict(zip(names, r))
            d["at_ts"] = d["at"].replace(tzinfo=timezone.utc).timestamp()
            d["at"] = d["at"].strftime("%Y-%m-%d %H:%M") + " UTC"
            d["extra"] = json.loads(d.pop("data") or "{}")
            d.pop("date", None)
            d.pop("client_at", None)
            out.append(d)
        return out
    finally:
        con.close()


def latest(ctx: Context, username: str) -> dict[str, Any] | None:
    h = history(ctx, username, 1)
    return h[0] if h else None

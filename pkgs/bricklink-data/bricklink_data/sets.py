"""Set-Inhalte für „Sets zerlegen" (tools.py): je Set die Teileliste über die Store API
(/items/SET/{no}/subsets, ein Call je Set). Inhalte ändern sich praktisch nie: jedes Set wird
einmal geholt (erneut nur mit `sets_refresh_days` > 0).

Reihenfolge: Sets mit dem höchsten Verkaufswert der letzten sechs Monate zuerst (Preis-Guide) —
das sind die Sets, die man überhaupt kaufen kann. Budget: `sets_daily` Calls je Tag im
Hintergrund-Kontingent, vor dem Verkaufs-Ledger; der nimmt sich danach den Rest.
"""

from __future__ import annotations

import logging
import time
from datetime import date, timedelta
from typing import Any, Callable

import requests
from bricklink_mcp.store import BrickLinkError, StoreApi

from .context import Context
from .priceguide import API_TYPES
from .state import Quota

log = logging.getLogger("bricklink-data.sets")

COLUMNS = {
    "set_no": "VARCHAR",
    "item_type": "VARCHAR",
    "item_no": "VARCHAR",
    "color_id": "INTEGER",
    "qty": "INTEGER",
    "extra": "INTEGER",
    "alternate": "BOOLEAN",
    "counterpart": "BOOLEAN",
    "match_no": "INTEGER",
}
TYPE_LETTER = {v: k for k, v in API_TYPES.items()}
DATASET = "sets/inventory"


def _rows(set_no: str, groups: list[dict[str, Any]]) -> list[tuple]:
    out = []
    for g in groups or []:
        for e in g.get("entries") or []:
            item = e.get("item") or {}
            letter = TYPE_LETTER.get(str(item.get("type") or "").upper())
            if not letter or not item.get("no"):
                continue
            out.append((set_no, letter, str(item["no"]), int(e.get("color_id") or 0), int(e.get("quantity") or 0),
                        int(e.get("extra_quantity") or 0), bool(e.get("is_alternate")), bool(e.get("is_counterpart")),
                        int(g.get("match_no") or 0)))
    return out


def fetched(ctx: Context) -> dict[str, str]:
    """Set-Nr. → Abruftag (auch Sets ohne Inhalt, damit sie nicht täglich wiederkommen)."""
    return ctx.state.get("sets:fetched") or {}


def fetch(ctx: Context, nos: list[str], api_for: Callable[[], list[StoreApi]], day: str, limit: int | None = None) -> dict[str, Any]:
    """Holt die Inhalte für `nos` (in dieser Reihenfolge) mit den StoreApi-Objekten aus api_for;
    hört bei erschöpftem Kontingent auf allen Konten auf."""
    apis = api_for()
    done = fetched(ctx)
    rows: list[tuple] = []
    stats: dict[str, Any] = {"requests": 0, "sets": 0, "entries": 0, "errors": 0}
    turn = 0
    for no in nos:
        if not apis or (limit is not None and stats["requests"] >= limit):
            break
        data = None
        while apis:
            api = apis[turn % len(apis)]
            try:
                data = api.subsets("SET", no, False, False)
            except Quota:
                apis.remove(api)
                continue
            except (BrickLinkError, requests.RequestException) as exc:
                stats["errors"] += 1
                stats["last_error"] = f"{no}: {exc}"[:300]
                data = []
            stats["requests"] += 1
            turn += 1
            break
        if data is None:
            break
        got = _rows(no, data)
        rows.extend(got)
        done[no] = day
        stats["sets"] += 1
        stats["entries"] += len(got)
        time.sleep(ctx.settings.api_pause)
    if rows:
        ctx.lake.write(DATASET, day, COLUMNS, rows, part=f"sets-{time.time_ns()}")
    if stats["sets"]:
        ctx.state.set("sets:fetched", done)
        ctx.state.set("sets:version", (ctx.state.get("sets:version") or 0) + 1)
    return stats


def candidates(ctx: Context, day: str) -> list[str]:
    """Sets mit Verkäufen (Preis-Guide, sechs Monate), nach Verkaufswert; ohne die schon geholten."""
    from .reports import connect

    con, have = connect(ctx)
    try:
        if "pg" not in have:
            return []
        rows = con.execute(
            """
            SELECT item_no FROM pg WHERE item_type = 'S'
              AND coalesce(ord_new_units, 0) + coalesce(ord_used_units, 0) > 0
            ORDER BY coalesce(ord_new_units * ord_new_qty_avg, 0) + coalesce(ord_used_units * ord_used_qty_avg, 0) DESC, item_no
            """
        ).fetchall()
    finally:
        con.close()
    done = fetched(ctx)
    refresh = ctx.settings.sets_refresh_days
    stale = (date.fromisoformat(day) - timedelta(days=refresh)).isoformat() if refresh > 0 else None
    return [no for (no,) in rows if no not in done or (stale and done[no] < stale)]


def run(ctx: Context, day: str) -> dict[str, Any]:
    from .sales import _ReservedBudget

    s = ctx.settings
    stores = [st for st in s.bl.stores if st.usable]
    if not stores or s.sets_daily <= 0:
        return {"skipped": "keine Store-API-Credentials" if not stores else "sets_daily = 0"}
    todo = candidates(ctx, day)
    budget = _ReservedBudget(ctx)
    stats = fetch(ctx, todo, lambda: [StoreApi(s.bl, budget, st) for st in stores], day, limit=s.sets_daily)
    stats["open"] = max(0, len(todo) - stats["sets"])
    stats["total"] = len(fetched(ctx))
    ctx.state.set("sets:progress", {"day": day, "fetched_total": stats["total"], "open": stats["open"]})
    return stats

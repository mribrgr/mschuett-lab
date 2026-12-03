"""Entdeckung aller Farbkombinationen: jedes Teil (und jede farbige Gear) × jede Farbe gegen
price_guide_batch. Teil-Farbcodes und Bildfarbe aus dem Katalog kennen nur ~78% der real
gehandelten Kombinationen (Stichprobe 2026-11-29: 1.000 Teile × 216 Farben). Was hier Angebot
oder Verkäufe zeigt, nimmt der tägliche Preis-Guide-Lauf danach fest ins Universum auf.

Ein Durchlauf sind ~21 Mio. Kombinationen ≈ 1.400 Requests ≈ 2,5 h und ~13 GB Antworten —
deshalb nur alle `discover_interval_days`, mit Cursor (setzt nach Abbruch fort) und einer
Reserve im gleitenden 24-h-Fenster, damit der nächste Tageslauf nicht leer ausgeht. Die aktiven
Zeilen sind echte Preise und landen gleich im Snapshot des Tages.
"""

from __future__ import annotations

import time
from datetime import date
from typing import Any, Iterator

from .context import Context
from .priceguide import COLUMNS, Key, _batches, affiliate_rows, affiliate_stream

# Typen, die in Farben gehandelt werden. Je Typ ein eigener Durchlauf mit eigenem Cursor.
# Gear ganz, nicht nur mit Bildfarbe: Stichprobe 2026-11-29 (1.000 Gear ohne Bildfarbe ×
# 215 Farben) fand 675 aktive Kombinationen — farbige Varianten, die der Katalog nicht nennt.
TYPES = ("P", "G")


def _space(ctx: Context, catalog_day: str, item_type: str) -> tuple[list[tuple[str, str]], list[int]]:
    """Alle Items eines Typs und alle Katalogfarben (plus 0)."""
    con = ctx.lake.con()
    try:
        items_glob = ctx.lake.glob("catalog/items", catalog_day)
        items = con.execute(
            f"SELECT item_type, item_no FROM read_parquet('{items_glob}') WHERE item_type = ? ORDER BY item_no",
            [item_type],
        ).fetchall()
        colors_day = ctx.lake.latest("catalog/colors")
        colors = (
            [r[0] for r in con.execute(f"SELECT color_id FROM read_parquet('{ctx.lake.glob('catalog/colors', colors_day)}')").fetchall()]
            if colors_day
            else []
        )
    finally:
        con.close()
    return [(t, no) for t, no in items], sorted({0, *colors})


def _migrate(ctx: Context) -> None:
    """Der erste Durchlauf (2026-11-29) lief als ein Durchlauf über Teile + Gear mit Bildfarbe.
    Er zählt als abgeschlossener Teile-Durchlauf; Gear startet vollständig neu."""
    old = ctx.state.get("discover:sweep")
    if old and ctx.state.get("discover:sweep:P") is None:
        ctx.state.set("discover:sweep:P", {**old, "cursor": old.get("total"), "migrated": True})
        ctx.state.set("discover:sweep", None)


def _sweep_type(ctx: Context, day: str, catalog_day: str, item_type: str, stats: dict[str, Any]) -> dict[str, Any]:
    s = ctx.settings
    key = f"discover:sweep:{item_type}"
    sweep = ctx.state.get(key) or {}
    if sweep.get("completed"):
        age = (date.fromisoformat(day) - date.fromisoformat(sweep["completed"])).days
        if age < s.discover_interval_days:
            return {"skipped": f"fertig {sweep['completed']}, nächster in {s.discover_interval_days - age} Tagen"}
        sweep = {}
    items, colors = _space(ctx, catalog_day, item_type)
    total = len(items) * len(colors)
    if not sweep:
        sweep = {"started": day, "cursor": 0, "total": total, "completed": None}
    sweep["total"] = total
    begin = min(sweep["cursor"], total)
    n = len(colors)

    def keys() -> Iterator[Key]:
        for i in range(begin, total):
            t, no = items[i // n]
            yield (t, no, colors[i % n])

    cap = s.affiliate_daily_requests
    reserve = s.discover_reserve

    def budget_left(kh: str) -> bool:
        return cap <= 0 or ctx.state.window_used(kh) < max(0, cap - reserve)

    progress = {"keys": 0, "active": 0, "rows": 0}
    buffer: list[tuple] = []
    requests_before = stats.get("requests", 0)

    def flush() -> None:
        # Teil-Snapshot schreiben, BEVOR der Cursor als gesichert gilt: bricht der Lauf ab, fehlen
        # höchstens die Preise seit dem letzten Teil, nicht die eines ganzen Laufs.
        if buffer:
            progress["rows"] += ctx.lake.write("priceguide", day, COLUMNS, buffer, part=f"discover-{item_type}-{time.time_ns()}")
            buffer.clear()
        ctx.state.set(key, sweep)

    batches = _batches(keys(), s.affiliate_batch, s.affiliate_max_body)
    for batch, payload in affiliate_stream(ctx, batches, stats, budget_left):
        active = [(k, row) for k, row, is_active in affiliate_rows(batch, payload, s.currency) if is_active]
        found = [k for k, _ in active]
        ctx.state.mark_active(found, day)
        ctx.state.mark_seen(found, day)
        progress["keys"] += len(batch)
        progress["active"] += len(found)
        buffer.extend(row for _, row in active)
        sweep["cursor"] = begin + progress["keys"]
        if stats.get("requests", 0) % s.discover_flush_requests == 0:
            flush()
        if stats.get("requests", 0) >= s.discover_max_requests:
            break
    flush()
    if sweep["cursor"] >= total:
        sweep["completed"] = day
    ctx.state.set(key, sweep)
    return {
        "requests": stats.get("requests", 0) - requests_before,
        "checked": progress["keys"],
        "active_found": progress["active"],
        "rows": progress["rows"],
        "cursor": sweep["cursor"],
        "total": total,
        "completed": sweep["completed"],
    }


def run(ctx: Context, day: str) -> dict[str, Any]:
    s = ctx.settings
    if not s.affiliate_keys:
        return {"skipped": "kein Affiliate-Key"}
    catalog_day = ctx.state.get("snapshot:catalog")
    if not catalog_day:
        return {"skipped": "noch kein Katalog-Snapshot"}
    _migrate(ctx)
    stats: dict[str, Any] = {}
    out: dict[str, Any] = {}
    for item_type in TYPES:
        out[item_type] = _sweep_type(ctx, day, catalog_day, item_type, stats)
        if stats.get("aborted") or stats.get("requests", 0) >= s.discover_max_requests:
            break
    if any(isinstance(v, dict) and v.get("rows") for v in out.values()):
        ctx.state.set("snapshot:priceguide", day)
    out.update({k: v for k, v in stats.items() if k in ("requests", "errors", "split_413", "capped_keys", "reserved_keys", "max_batch")})
    out["known_active_combos"] = ctx.state.active_count()
    if all(isinstance(out.get(t), dict) and "skipped" in out[t] for t in TYPES):
        return {"skipped": "alle Durchläufe aktuell", **out}
    if stats.get("aborted"):
        raise RuntimeError(f"Entdeckung nach wiederholten Fehlern abgebrochen: {out}")
    return out

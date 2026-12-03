"""Verkaufs-Ledger: einzelne Verkäufe (`price_detail`) über die Store API.

Das Affiliate-Batch liefert je Item-Farbe nur Summen. Die Store API liefert zu jeder
Item-Farbe und jedem Zustand die Einzelverkäufe der letzten sechs Monate: Datum, Menge,
Stückpreis, Käufer- und Verkäuferland, Zeitpunkt auf die Millisekunde. Die Liste ist
vollständig (Einträge = unit_quantity, Σ Menge = total_quantity; 3024/11 N am 2026-11-29: 21.207)
und fast live. Daraus entsteht ein Ledger ohne Doppelte: je Ziel wird die Liste als Multimenge
gegen den letzten Abruf abgeglichen (diff_lines); gespeichert wird nur, was dazukam.

Ziele: JEDE Item-Farbe × Zustand mit Verkäufen in den letzten sechs Monaten (laut täglichem
Affiliate-Stand; 2026-11-29: 268.135). Ohne Verkäufe ist price_detail leer — kommt einer dazu,
wird die Kombination automatisch zum Ziel.

Planung je Lauf, im Budget der Store-API-Calls dieses Dienstes (dataBudget je Shop):
  1. Erstabruf: noch nie abgefragte Ziele, eigenes Sortiment zuerst, dann nach Verkäufen.
  2. Nachführen (höchstens `sales_refresh_share` des Budgets, solange Erstabrufe offen sind):
     Ziele, deren Verkaufszahl im Affiliate-Stand sich seit dem letzten Abruf geändert hat —
     dort sind neue Verkäufe —, oder die älter als `sales_max_age_days` sind.
Ein voller Erstdurchlauf: ~268k Ziele ÷ Calls/Tag — ~7 Wochen mit 2.800 je Shop, ~4 Wochen mit
zentralem Kontingent (modules/_bricklink.nix: centralQuota).

Was das NICHT liefert: Bestellnummer, Shop oder Käufer. Positionen mit gleichem Zeitstempel und
gleichem Länderpaar gehören aber fast sicher zur selben Bestellung.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from array import array
from collections import Counter
from datetime import date, timedelta
from typing import Any

import requests
from bricklink_mcp.store import BrickLinkError, StoreApi

from .context import Context
from .priceguide import API_TYPES, Key, _Budget, _f, background_caps
from .state import Quota

log = logging.getLogger("bricklink-data.sales")

COLUMNS = {
    "item_type": "VARCHAR",
    "item_no": "VARCHAR",
    "color_id": "INTEGER",
    "cond": "VARCHAR",
    "date_ordered": "TIMESTAMP",
    "quantity": "INTEGER",
    "unit_price": "DOUBLE",
    "currency": "VARCHAR",
    "buyer_country": "VARCHAR",
    "seller_country": "VARCHAR",
    "fetched_at": "BIGINT",
}

Target = tuple[str, str, int, str]  # item_type, item_no, color_id, cond


class _ReservedBudget(_Budget):
    """Wie das Preis-Guide-Budget, aber mit Reserve für andere Jobs desselben Tages."""

    def spend(self, store: str, n: int = 1) -> None:
        s = self._ctx.settings
        self._ctx.state.acquire(store, n, "background", **background_caps(s, s.sales_reserve))


class _LeftoverBudget(_Budget):
    """Nachlauf kurz vor BrickLinks Tageswechsel: was vom Tag übrig ist, bis zum Gesamtdeckel —
    auch die für interaktive Calls freigehaltene Reserve, die bis dahin niemand gebraucht hat.
    Das Notbudget des MCP (nicht gezählt) liegt außerhalb des Deckels und bleibt unberührt."""

    def spend(self, store: str, n: int = 1) -> None:
        s = self._ctx.settings
        # Ein kleiner Rest bleibt bis zum Tageswechsel für Shop-Aktionen im Chat.
        keep = min(s.sales_leftover_keep, s.interactive_reserve)
        self._ctx.state.acquire(store, n, "background", class_cap=s.api_cap, total_cap=s.api_cap, keep_free=keep)


def _norm(ts: Any) -> str:
    """'2018-03-09T13:38:07.643Z' → '2018-03-09 13:38:07.643'. Millisekunden bleiben: Positionen
    derselben Bestellung teilen sich den Zeitstempel, darüber lassen sich Bestellungen
    rekonstruieren."""
    text = str(ts or "").rstrip("Z")
    return text[:23].replace("T", " ") if len(text) >= 10 else ""


def _line(sale: dict[str, Any]) -> tuple:
    return (
        _norm(sale.get("date_ordered")),
        int(sale.get("quantity") or 0),
        round(_f(sale.get("unit_price")) or 0.0, 4),
        sale.get("buyer_country_code") or None,
        sale.get("seller_country_code") or None,
    )


def _hash(line: tuple) -> int:
    digest = hashlib.blake2b(json.dumps(line).encode(), digest_size=8).digest()
    return int.from_bytes(digest, "little", signed=True)


def diff_lines(sales: list[dict[str, Any]], previous: bytes | None) -> tuple[list[tuple], bytes, int]:
    """Was gegenüber dem letzten Abruf derselben Liste neu ist, als Multimenge: jede Zeile, die
    öfter vorkommt als beim letzten Mal, ist (so oft) neu. Ein Zeitstempel-Cursor reicht nicht:
    BrickLink nimmt auch Verkäufe mit ALTEM Datum nachträglich auf (spät abgeschlossene
    Bestellungen, Einträge bis 2017 zurück), und zwei Lots derselben Bestellung können völlig
    gleich sein. Gemerkt wird je Ziel nur die sortierte Liste der 64-Bit-Hashes.
    Rückgabe: neue Zeilen, neuer Vorstand, Zahl weggefallener Zeilen."""
    lines = [_line(s) for s in sales if _norm(s.get("date_ordered"))]
    hashes = [_hash(line) for line in lines]
    before = array("q")
    if previous:
        before.frombytes(previous)
    left = Counter(before)
    fresh: list[tuple] = []
    for line, h in zip(lines, hashes):
        if left[h] > 0:
            left[h] -= 1
        else:
            fresh.append(line)
    gone = sum(n for n in left.values() if n > 0)
    return fresh, array("q", sorted(hashes)).tobytes(), gone


def targets(ctx: Context) -> list[tuple[Target, int, int, float]]:
    """(Ziel, Rang, Verkäufe 6 Monate, Gewicht). Rang 0 = eigenes Sortiment, 1 = Markt.

    Gewicht = Reihenfolge innerhalb eines Rangs, wählbar über `sales_order`:
    revenue (Standard) = Stück × mengengewichteter Durchschnittspreis (6 Monate, Affiliate-Stand),
    units = verkaufte Stück, sales = Anzahl Verkäufe (bis 2026-12-01 die einzige Sortierung).
    Ändert nur, was als Nächstes drankommt — Abgefragtes bleibt abgefragt."""
    from .reports import connect

    con, have = connect(ctx)
    try:
        if "pg" not in have:
            return []
        own_parts = [f"SELECT DISTINCT item_type, item_no, color_id FROM {v}" for v in ("inventory", "order_items") if v in have]
        own = " UNION ".join(own_parts) if own_parts else "SELECT NULL AS item_type, NULL AS item_no, NULL AS color_id WHERE false"
        rows = con.execute(
            f"""
            WITH t AS (
                SELECT item_type, item_no, color_id, 'N' AS cond, ord_new_lots AS lots, ord_new_units AS units,
                       ord_new_units * coalesce(ord_new_qty_avg, 0) AS revenue FROM pg WHERE ord_new_lots > 0
                UNION ALL
                SELECT item_type, item_no, color_id, 'U', ord_used_lots, ord_used_units,
                       ord_used_units * coalesce(ord_used_qty_avg, 0) FROM pg WHERE ord_used_lots > 0),
            own AS ({own})
            SELECT t.item_type, t.item_no, t.color_id, t.cond, t.lots, t.units, t.revenue, own.item_no IS NOT NULL AS is_own
            FROM t LEFT JOIN own USING (item_type, item_no, color_id)
            """
        ).fetchall()
    finally:
        con.close()
    order = ctx.settings.sales_order

    def weight(lots: Any, units: Any, revenue: Any) -> float:
        return float({"units": units, "sales": lots}.get(order, revenue) or 0)

    mine = sorted(
        (((t, no, int(c), cond), 0, int(lots), weight(lots, units, rev)) for t, no, c, cond, lots, units, rev, is_own in rows if is_own),
        key=lambda x: (-x[3], x[0]),
    )
    market = sorted(
        (((t, no, int(c), cond), 1, int(lots), weight(lots, units, rev)) for t, no, c, cond, lots, units, rev, is_own in rows if not is_own),
        key=lambda x: (-x[3], x[0]),
    )
    cap = ctx.settings.sales_market_top
    return mine + (market[:cap] if cap > 0 else market)


def plan(ctx: Context, day: str, all_targets: list[tuple], cursors: dict) -> list[Target]:
    """Abrufreihenfolge: Erstabrufe und Nachführungen verzahnt, Nachführungen höchstens mit
    `sales_refresh_share` Anteil, solange Erstabrufe offen sind."""
    s = ctx.settings
    old = (date.fromisoformat(day) - timedelta(days=s.sales_max_age_days)).isoformat()
    recent = (date.fromisoformat(day) - timedelta(days=s.sales_refresh_min_days)).isoformat()
    first: list[tuple[int, float, Target]] = []
    refresh: list[tuple[int, float, Target]] = []
    for entry in all_targets:
        tgt, tier, lots = entry[0], entry[1], entry[2]
        w = entry[3] if len(entry) > 3 else lots
        cur = cursors.get(tgt)
        if not cur or not cur.get("fetched"):
            first.append((tier, -w, tgt))
        elif cur["fetched"] <= recent and (cur.get("lots") != lots or cur["fetched"] <= old):
            # Neue Verkäufe (Zahl im Affiliate-Stand anders als beim letzten Abruf) oder zu alt.
            refresh.append((tier, -w, tgt))
    first.sort()
    refresh.sort()
    share = min(1.0, max(0.0, s.sales_refresh_share))
    out: list[Target] = []
    fi = ri = 0
    while fi < len(first) or ri < len(refresh):
        # Nachführung, solange ihr Anteil an den bisherigen Schritten die Quote nicht übersteigt.
        if ri < len(refresh) and (fi >= len(first) or ri + 1 <= share * (len(out) + 1) + 1e-9):
            out.append(refresh[ri][2]); ri += 1
        else:
            out.append(first[fi][2]); fi += 1
    return out


def hot_targets(ctx: Context, day: str, cursors: dict) -> list[Target]:
    """Die `sales_hot_refresh` Ziele mit den meisten Verkäufen im Shop-Land (30 Tage), die vor
    `day` zuletzt abgefragt wurden. Nur mit laufendem Händler-Sync — sonst bringt Frische nichts."""
    s = ctx.settings
    if s.sales_hot_refresh <= 0 or not s.sellers_enabled or not ctx.lake.days("sales/lines"):
        return []
    from .reports import connect
    from .tools import _market

    con, _have = connect(ctx)
    try:
        _market(ctx, con, 30)
        rows = con.execute("SELECT item_type, item_no, color_id, cond FROM m ORDER BY sales DESC LIMIT ?",
                           [4 * s.sales_hot_refresh]).fetchall()
    finally:
        con.close()
    out = [(t, n, int(c), cond) for t, n, c, cond in rows if (cursors.get((t, n, int(c), cond)) or {}).get("fetched", day) < day]
    return out[: s.sales_hot_refresh]


def run(ctx: Context, day: str, leftover: bool = False) -> dict[str, Any]:
    s = ctx.settings
    stores = [st for st in s.bl.stores if st.usable]
    if not stores:
        return {"skipped": "keine Store-API-Credentials"}
    all_targets = targets(ctx)
    if not all_targets:
        return {"skipped": "noch kein Preis-Guide-Snapshot"}
    cursors = ctx.state.sales_cursors()
    lots_of = {entry[0]: entry[2] for entry in all_targets}
    due = plan(ctx, day, all_targets, cursors)
    if leftover:
        # Händler-Zuordnung (tools.py, Werkzeug „Händler“) braucht frische Ledger-Zeilen: der
        # Nachlauf führt zuerst die im Shop-Land meistverkauften Ziele nach, die seit gestern nicht
        # abgefragt wurden — so sind die Bestellungen des Vortags am Morgen zuordenbar statt nach 7+ Tagen.
        first = hot_targets(ctx, day, cursors)
        due = first + [t for t in due if t not in set(first)]
    never = sum(1 for entry in all_targets if not (cursors.get(entry[0]) or {}).get("fetched"))

    budget = _LeftoverBudget(ctx) if leftover else _ReservedBudget(ctx)
    apis = [StoreApi(s.bl, budget, st) for st in stores]
    stats: dict[str, Any] = {
        "targets": len(all_targets), "never_fetched": never, "due": len(due),
        "requests": 0, "fetched": 0, "lines": 0, "gone": 0, "capped_lists": 0, "max_list": 0,
    }
    seen: dict[Target, bytes] = {}
    rows: list[tuple] = []
    pending: dict[Target, dict[str, Any]] = {}
    turn = streak = 0

    def flush() -> None:
        if rows:
            stats["lines"] += ctx.lake.write("sales/lines", day, COLUMNS, rows, part=f"sales-{time.time_ns()}")
            rows.clear()
        if seen:
            ctx.state.set_sales_seen(seen)
            seen.clear()
        if pending:
            ctx.state.set_sales_cursors(pending)
            pending.clear()

    for tgt in due:
        if not apis:
            break
        t, no, c, cond = tgt
        data = None
        while apis:
            api = apis[turn % len(apis)]
            try:
                data = api.price_guide(API_TYPES[t], no, c, "sold", cond, currency_code=s.currency)
            except Quota:
                stats.setdefault("exhausted", []).append(api.store.slug)
                apis.remove(api)
                continue
            except (BrickLinkError, requests.RequestException) as exc:
                stats["errors"] = stats.get("errors", 0) + 1
                stats["last_error"] = f"{tgt}: {exc}"[:300]
                streak += 1
                data = None
            else:
                streak = 0
            stats["requests"] += 1
            turn += 1
            break
        if not apis and data is None:
            break
        if streak >= 20:
            stats["aborted"] = True
            break
        cur = cursors.get(tgt) or {}
        if data is None:
            # Ein Ziel, das BrickLink ablehnt, blockiert nicht die Warteschlange.
            pending[tgt] = {**cur, "fetched": day}
            continue
        detail = data.get("price_detail") or []
        fresh, blob, gone = diff_lines(detail, seen.get(tgt) or ctx.state.sales_seen(tgt))
        seen[tgt] = blob
        stats["gone"] += gone
        now = int(time.time())
        currency = data.get("currency_code") or s.currency
        rows.extend((t, no, c, cond, *line[:3], currency, line[3], line[4], now) for line in fresh)
        # Kappt BrickLink lange Listen? Dann liefert price_detail weniger Einträge, als die
        # Verkaufszahl derselben Antwort sagt. Gemessen, um die Nachführung danach auszurichten.
        reported = int(data.get("unit_quantity") or 0)
        stats["max_list"] = max(stats["max_list"], len(detail))
        if reported and len(detail) < 0.9 * reported:
            stats["capped_lists"] += 1
        pending[tgt] = {
            "fetched": day,
            "lots": lots_of.get(tgt), "detail": len(detail), "reported": reported,
        }
        stats["fetched"] += 1
        # Nach Zielen UND nach Zeilen: die ersten Ziele (meistverkauft) bringen je 10–23k Zeilen,
        # 500 davon im Speicher sprengten das Pod-Limit (2026-11-29 abgebrochen bei 400 MiB).
        if stats["fetched"] % s.sales_flush == 0 or len(rows) >= s.sales_flush_rows:
            flush()
        time.sleep(s.api_pause)
    flush()
    done_total = sum(1 for v in ctx.state.sales_cursors().values() if v.get("fetched"))
    stats["fetched_total"] = done_total
    budget_day = max(1, len(stores) * max(0, s.api_budget - s.sales_reserve))
    stats["first_pass_days_left"] = round(max(0, len(all_targets) - done_total) / (budget_day * (1 - min(0.9, s.sales_refresh_share))), 1)
    # Vorschau für die System-Seite: was als Nächstes drankommt (nach dem Lauf neu geplant).
    upcoming = plan(ctx, (date.fromisoformat(day) + timedelta(days=1)).isoformat(), all_targets, ctx.state.sales_cursors())[:25]
    weights = {entry[0]: (entry[1], entry[3] if len(entry) > 3 else entry[2]) for entry in all_targets}
    ctx.state.set("sales:next", [[*t, weights[t][0], round(weights[t][1], 2)] for t in upcoming])
    ctx.state.set("sales:progress", {"targets": len(all_targets), "fetched_total": done_total, "day": day,
                                     "days_left": stats["first_pass_days_left"], "capped_lists": stats["capped_lists"],
                                     "max_list": stats["max_list"]})
    if stats["lines"]:
        ctx.state.set("snapshot:sales", day)
    if stats.get("aborted"):
        raise RuntimeError(f"Verkaufs-Ledger nach wiederholten Fehlern abgebrochen: {stats}")
    return stats

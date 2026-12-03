"""DuckDB-Zugriff auf die Parquet-Snapshots (eine View je Datensatz), der Marktzeilen-Feed für
bricklink-mcp und die Umsatz-/Lagerzahlen der Startseite. Die Auswertungen selbst sind die
Werkzeuge (tools.py)."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from typing import Any

import duckdb

from .context import Context

CATALOG_VIEWS = {
    "items": "catalog/items",
    "categories": "catalog/categories",
    "colors": "catalog/colors",
    "part_colors": "catalog/part_colors",
}
SHOP_VIEWS = {"inventory": "shop/inventory", "orders": "shop/orders", "order_items": "shop/order_items"}
NOT_CANCELLED = "lower(coalesce(o.status, '')) NOT LIKE 'cancel%'"


def connect(ctx: Context) -> tuple[duckdb.DuckDBPyConnection, dict[str, str]]:
    """Verbindung mit einer View pro vorhandenem Datensatz. Rückgabe: View → Stichtag."""
    con = ctx.lake.con()
    have: dict[str, str] = {}
    for pointer, views in (("snapshot:catalog", CATALOG_VIEWS), ("snapshot:shop", SHOP_VIEWS)):
        for view, dataset in views.items():
            # Farben und Kategorien sind kleine Nachschlagelisten und kommen notfalls ohne den
            # restlichen Katalog (Store API): dafür zählt einfach der jüngste Stand.
            day = ctx.lake.latest(dataset) if view in ("colors", "categories") else ctx.state.get(pointer)
            if day and day in ctx.lake.days(dataset):
                con.execute(
                    f"CREATE VIEW {view} AS SELECT * FROM read_parquet('{ctx.lake.glob(dataset, day)}', union_by_name=true)"
                )
                have[view] = day

    days = ctx.lake.days("priceguide")
    if days:
        # Jüngster Stand je Item-Farbe über alle Tage: bei der Rotation liegt er für jedes
        # Item an einem anderen Tag. Deckt der letzte Tag allein (fast) alles ab, reicht er.
        latest = con.execute(f"SELECT count(*) FROM read_parquet('{ctx.lake.glob('priceguide', days[-1])}')").fetchone()[0]
        universe = (ctx.state.get("priceguide:coverage") or {}).get("universe") or 0
        source = ctx.lake.glob("priceguide", days[-1] if universe and latest >= 0.8 * universe else None)
        con.execute(
            "CREATE VIEW pg AS SELECT * EXCLUDE (rn, filename) FROM ("
            'SELECT *, row_number() OVER (PARTITION BY item_type, item_no, color_id ORDER BY "date" DESC, filename DESC) AS rn '
            f"FROM read_parquet('{source}', hive_partitioning=true, union_by_name=true, filename=true)) WHERE rn = 1"
        )
        have["pg"] = days[-1]

    # Verkaufs-Ledger: alle Abruftage zusammen (jede Zeile ist ein Verkauf, ohne Doppelte).
    if ctx.lake.days("sales/lines"):
        con.execute(
            f"CREATE VIEW sales AS SELECT * EXCLUDE (date) FROM read_parquet('{ctx.lake.glob('sales/lines')}', hive_partitioning=true, union_by_name=true)"
        )
        have["sales"] = ctx.lake.latest("sales/lines")

    return con, have


def _limit(value: Any, default: int = 50, maximum: int = 1000) -> int:
    try:
        return max(1, min(maximum, int(value)))
    except (TypeError, ValueError):
        return default


def _market_conditions(r: dict[str, Any]) -> list[dict[str, Any]]:
    """Eine Preis-Guide-Zeile (je Item-Farbe) → je Zustand ein Eintrag."""
    out = []
    for cond, sold, stock in (("N", "ord_new", "inv_new"), ("U", "ord_used", "inv_used")):
        if r.get(f"{sold}_lots") is None and r.get(f"{stock}_lots") is None:
            continue  # dieser Zustand wurde für das Item nicht abgerufen
        monthly = r.get(f"{sold}_monthly")
        out.append(
            {
                "cond": cond,
                "sold_times": r.get(f"{sold}_lots"),
                "sold_qty": r.get(f"{sold}_units"),
                "sold_qty_avg_price": r.get(f"{sold}_qty_avg"),
                # BrickLinks „Avg Price": Durchschnitt pro Verkauf, ungewichtet.
                "sold_avg_price": r.get(f"{sold}_avg"),
                # Umrechnung der Verkaufspreise: "per_sale" = jeder Verkauf zum Kurs seines Tages
                # (Store API, wie BrickLinks Webseite); "spot" = 6-Monats-Summe zum heutigen Kurs
                # (Affiliate-Batch). Bei fallendem Euro liegt "spot" einige Prozent darüber
                # (2026-11-29 gemessen: Median +4,4 % gebraucht, +6,2 % neu). Angebot ist exakt.
                "sold_fx": "spot" if r.get("source") == "affiliate" else "per_sale",
                "sold_min": r.get(f"{sold}_min"),
                "sold_max": r.get(f"{sold}_max"),
                "stock_lots": r.get(f"{stock}_lots"),
                "stock_qty": r.get(f"{stock}_units"),
                "stock_qty_avg_price": r.get(f"{stock}_qty_avg"),
                "stock_min": r.get(f"{stock}_min"),
                "stock_max": r.get(f"{stock}_max"),
                "stock_avg_price": r.get(f"{stock}_avg"),
                "monthly": json.loads(monthly) if monthly else [],
            }
        )
    return out


def market_rows(ctx: Context, since: int = 0, limit: int = 2000) -> dict[str, Any]:
    """Preis-Guide-Zeilen in Abrufreihenfolge, für Abnehmer, die inkrementell mitlesen
    (bricklink-mcp/insights). Eine Zeile je Item-Farbe UND Zustand; eine Seite endet nie
    mitten in einem Zeitstempel, `next_since` ist also immer ein sauberer Wiedereinstieg."""
    if not ctx.lake.days("priceguide"):
        return {"rows": [], "next_since": since, "more": False}
    since_day = datetime.fromtimestamp(max(0, since), timezone.utc).date().isoformat()
    con = ctx.lake.con()
    try:
        cur = con.execute(
            f"""
            WITH src AS (
                SELECT * FROM read_parquet('{ctx.lake.glob("priceguide")}', hive_partitioning=true, union_by_name=true)
                WHERE "date" >= CAST(? AS DATE) AND fetched_at > ?),
            cut AS (SELECT max(fetched_at) AS hi FROM (SELECT fetched_at FROM src ORDER BY fetched_at LIMIT ?))
            SELECT src.*, (SELECT count(*) FROM src) AS total FROM src, cut
            WHERE fetched_at <= cut.hi ORDER BY fetched_at, item_type, item_no, color_id
            """,
            [since_day, since, _limit(limit, 2000, 20000)],
        )
        names = [d[0] for d in cur.description]
        raw = [dict(zip(names, row)) for row in cur.fetchall()]
    finally:
        con.close()
    rows = []
    for r in raw:
        for cond in _market_conditions(r):
            rows.append({"item_type": r["item_type"], "item_no": r["item_no"], "color_id": r["color_id"],
                         "fetched_at": r["fetched_at"], "source": r["source"], "currency": r["currency"], **cond})
    return {
        "rows": rows,
        "next_since": max((r["fetched_at"] for r in raw), default=since),
        "more": bool(raw) and raw[0]["total"] > len(raw),
    }


IMG = ("'https://img.bricklink.com/ItemImage/' || {t}.item_type || 'T/' || CASE WHEN {t}.item_type = 'P' THEN {t}.color_id ELSE 0 END"
       " || '/' || {t}.item_no || '.t1.png'")


def overview(ctx: Context, store: str = "") -> dict[str, Any]:
    """Zahlen für die Startseite: Umsatz (30 Tage, Vergleich, Wochen) und Lager. Die Handlungslisten
    kommen aus den Werkzeugen."""
    con, have = connect(ctx)
    out: dict[str, Any] = {}
    today = date.today()
    try:
        if "orders" in have:
            rows = con.execute(
                f"""
                SELECT o.order_date, count(*), sum(o.subtotal), any_value(o.currency) FROM orders o
                WHERE o.order_date >= CAST(? AS DATE) AND {NOT_CANCELLED} AND lower(coalesce(o.status, '')) <> 'purged'
                  AND (? = '' OR o.store = ?)
                GROUP BY 1
                """,
                [(today - timedelta(days=84)).isoformat(), store, store],
            ).fetchall()
            daily = {d: (int(n), float(g or 0)) for d, n, g, _c in rows}
            currency = next((c for *_r, c in rows if c), "EUR")

            def window(start: int, end: int) -> tuple[int, float]:
                days = [today - timedelta(days=i) for i in range(end, start)]
                return sum(daily.get(d, (0, 0))[0] for d in days), sum(daily.get(d, (0, 0))[1] for d in days)

            n30, r30 = window(30, 0)
            n_prev, r_prev = window(60, 30)
            monday = today - timedelta(days=today.weekday())
            weekly = []
            for w in range(11, -1, -1):
                start = monday - timedelta(weeks=w)
                weekly.append((start.isoformat(), round(sum(daily.get(start + timedelta(days=i), (0, 0))[1] for i in range(7)), 2),
                               sum(daily.get(start + timedelta(days=i), (0, 0))[0] for i in range(7))))
            out["shop"] = {"revenue_30": round(r30, 2), "revenue_prev": round(r_prev, 2), "orders_30": n30, "orders_prev": n_prev,
                           "avg_order": round(r30 / n30, 2) if n30 else None, "weekly": weekly, "currency": currency}
        if "inventory" in have:
            lots, units, value, cost, with_cost = con.execute(
                "SELECT count(*), sum(qty), sum(qty * price), sum(qty * my_cost) FILTER (WHERE my_cost > 0), "
                "count(*) FILTER (WHERE my_cost > 0) FROM inventory WHERE stockroom IS NULL AND qty > 0 AND (? = '' OR store = ?)",
                [store, store],
            ).fetchone()
            out["stock"] = {"lots": lots, "units": units, "value": round(value or 0, 2), "cost": round(cost or 0, 2), "lots_with_cost": with_cost}
    finally:
        con.close()
    return out

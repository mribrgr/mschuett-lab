"""Lesende Abfragen auf die Insights-DB — gemeinsam für MCP-Tools und Erweiterungs-API.

Keine Credentials, kein Netz: läuft auch im API-Container, der nur das
insights-Verzeichnis sieht. Namen und Farben stehen deshalb als Kopie in der DB
(`names`, `colors`), geschrieben vom Sammler aus catalog.db.
"""

from __future__ import annotations

import math
import sqlite3
import time
from datetime import date, timedelta
from typing import Any, Iterable

from .db import SALE_STATUSES, meta_get
from .score import MARKTRENNER_DEMAND, components, is_marktrenner, load_anchors, market_score

FLAG_TEXT = {
    "nachkaufen": "Nachkaufen: verkauft sich, Lager reicht < 45 Tage",
    "ausverkauft": "Ausverkauft, obwohl es sich verkauft",
    "ladenhueter": "Ladenhüter: > 1 Jahr kein Verkauf",
    "marktrenner": "Markt-Renner, nicht im Lager",
    "teuer": "Eigener Preis ≥ 140 % des Markt-Ø",
    "guenstig": "Eigener Preis ≤ 70 % des Markt-Ø",
}

NAMES_SCHEMA = """
CREATE TABLE IF NOT EXISTS names (item_type TEXT, item_no TEXT, name TEXT, category TEXT,
                                  PRIMARY KEY(item_type, item_no));
CREATE TABLE IF NOT EXISTS colors (id INTEGER PRIMARY KEY, name TEXT, rgb TEXT);
"""


def ensure_names(db: sqlite3.Connection) -> None:
    db.executescript(NAMES_SCHEMA)


def _r(v: Any, n: int = 2) -> Any:
    return round(v, n) if isinstance(v, float) else v


def _color_names(db: sqlite3.Connection) -> dict[int, str]:
    try:
        return {r[0]: r[1] for r in db.execute("SELECT id, name FROM colors")}
    except sqlite3.OperationalError:
        return {}


def _name(db: sqlite3.Connection, item_type: str, item_no: str) -> str | None:
    try:
        row = db.execute(
            "SELECT name FROM names WHERE item_type=? AND item_no=?", (item_type, item_no)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def _market_row(m: sqlite3.Row | None) -> dict[str, Any] | None:
    if m is None:
        return None
    q, s, t = m["sold_qty"], m["stock_qty"], m["sold_times"]
    eu = m["sold_eu_times"]
    return {
        "sold_times_6m": t,
        "sold_qty_6m": q,
        # Marktpreis = Ø pro Verkauf (BrickLinks „Avg Price"); fehlt er, Qty Avg als Notnagel.
        "sold_avg_price": _r(m["sold_avg"] if m["sold_avg"] is not None else m["sold_qty_avg"], 4),
        "sold_avg_basis": "Verkauf" if m["sold_avg"] is not None else "Stück",
        "sold_fx": m["sold_fx"],
        "sold_qty_avg_price": _r(m["sold_qty_avg"], 4),
        "sold_min": _r(m["sold_min"], 4),
        "sold_max": _r(m["sold_max"], 4),
        "eu_buyer_share": _r(eu / t, 2) if t and eu is not None else None,
        "for_sale_lots": m["stock_lots"],
        "for_sale_qty": s,
        "for_sale_avg_price": _r(m["stock_qty_avg"], 4),
        "for_sale_min": _r(m["stock_min"], 4),
        "sell_through": _r(q / (q + s), 3) if s is not None and (q + s) else None,
        "months_of_supply": _r(s / (q / 6.0), 1) if s is not None and q else None,
        "source": m["source"],
        "fetched_at": m["fetched_at"],
        "age_hours": _r((time.time() - m["fetched_at"]) / 3600.0, 1),
    }


def _trend(rows: list[sqlite3.Row]) -> dict[str, Any] | None:
    """Markt-Trend: Verkaufsrate der letzten 2 Monate gegen die 4 davor (pro Tag)."""
    if not rows:
        return None
    today = date.today()
    recent_start = (today - timedelta(days=61)).strftime("%Y-%m")
    older_start = (today - timedelta(days=183)).strftime("%Y-%m")  # ältere Historie zählt nicht mit
    recent = sum(r["times"] for r in rows if r["month"] >= recent_start)
    older = sum(r["times"] for r in rows if older_start <= r["month"] < recent_start)
    if recent + older < 12 or older == 0:
        return {"ratio": None, "label": "zu wenig Daten"}
    ratio = (recent / 2.0) / (older / 4.0)
    label = "steigend" if ratio >= 1.3 else "fallend" if ratio <= 0.7 else "stabil"
    return {"ratio": round(ratio, 2), "label": label}


def _stats_dict(s: sqlite3.Row, colors: dict[int, str]) -> dict[str, Any]:
    return {
        "color_id": s["color_id"],
        "color": colors.get(s["color_id"]) or (None if s["color_id"] == 0 else f"#{s['color_id']}"),
        "cond": s["cond"],
        "score": s["score"],
        "score_basis": s["score_basis"],
        "own_score": s["own_score"],
        "market_score": s["market_score"],
        "sales": {
            "qty_30": s["qty_30"], "qty_90": s["qty_90"], "qty_365": s["qty_365"], "qty_all": s["qty_all"],
            "orders_30": s["orders_30"], "orders_90": s["orders_90"],
            "orders_365": s["orders_365"], "orders_all": s["orders_all"],
            "revenue_365": s["revenue_365"], "revenue_all": s["revenue_all"],
            "avg_price_365": s["avg_price_365"],
            "first_sold": s["first_sold"], "last_sold": s["last_sold"],
        },
        "stock": {
            "qty": s["stock_qty"], "lots": s["stock_lots"], "price": s["stock_price"],
            "since": s["stock_since"], "coverage_days": s["coverage_days"],
        },
        "flags": [f for f in (s["flags"] or "").split(",") if f],
    }


# ── Einzel-Item (Detailseite) ────────────────────────────────────────────────


def item_detail(db: sqlite3.Connection, store: str, item_type: str, item_no: str) -> dict[str, Any]:
    colors = _color_names(db)
    stats = db.execute(
        "SELECT * FROM item_stats WHERE store=? AND item_type=? AND item_no=? ORDER BY score DESC",
        (store, item_type, item_no),
    ).fetchall()
    markets = {
        (m["color_id"], m["cond"]): m
        for m in db.execute(
            "SELECT * FROM market WHERE item_type=? AND item_no=?", (item_type, item_no)
        )
    }
    monthly: dict[tuple, list] = {}
    for r in db.execute(
        "SELECT * FROM market_monthly WHERE item_type=? AND item_no=? ORDER BY month",
        (item_type, item_no),
    ):
        monthly.setdefault((r["color_id"], r["cond"]), []).append(r)

    variants = []
    seen = set()
    for s in stats:
        key = (s["color_id"], s["cond"])
        seen.add(key)
        v = _stats_dict(s, colors)
        v["market"] = _market_row(markets.get(key))
        v["market_trend"] = _trend(monthly.get(key, []))
        v["market_monthly"] = [
            {"month": r["month"], "times": r["times"], "qty": r["qty"]} for r in monthly.get(key, [])
        ]
        if v["stock"]["price"] and v["market"] and v["market"]["sold_avg_price"]:
            v["price_position"] = round(v["stock"]["price"] / v["market"]["sold_avg_price"], 2)
        variants.append(v)
    anchors = load_anchors(db) if any(k not in seen for k in markets) else None
    for key, m in markets.items():  # nur Markt (nie verkauft, nicht im Lager): Score aus den Ankern
        if key not in seen:
            c = components(m, anchors)
            variants.append(
                {"color_id": key[0], "color": colors.get(key[0]), "cond": key[1],
                 "score": round(market_score(c), 1), "score_basis": "market",
                 "market": _market_row(m), "market_trend": _trend(monthly.get(key, [])),
                 "sales": None, "stock": None, "flags": ["marktrenner"] if is_marktrenner(c) else []}
            )
    variants.sort(key=lambda v: v["score"] if v["score"] is not None else -1, reverse=True)

    own_months = db.execute(
        f"""SELECT substr(o.order_date,1,7) AS month, SUM(i.qty) AS qty, COUNT(DISTINCT o.order_id) AS orders
            FROM order_items i JOIN orders o ON o.store=i.store AND o.order_id=i.order_id
            WHERE i.store=? AND i.item_type=? AND i.item_no=?
              AND o.status IN ({','.join('?' * len(SALE_STATUSES))})
            GROUP BY month ORDER BY month DESC LIMIT 24""",
        (store, item_type, item_no, *SALE_STATUSES),
    ).fetchall()

    totals = {
        "qty_365": sum((v["sales"] or {}).get("qty_365", 0) for v in variants),
        "qty_all": sum((v["sales"] or {}).get("qty_all", 0) for v in variants),
        "orders_365": len(_orders_with(db, store, item_type, item_no, 365)),
        "orders_all": len(_orders_with(db, store, item_type, item_no, None)),
        "stock_qty": sum((v["stock"] or {}).get("qty", 0) for v in variants),
        "best_score": max((v["score"] for v in variants if v["score"] is not None), default=None),
    }
    return {
        "store": store,
        "item_type": item_type,
        "item_no": item_no,
        "name": _name(db, item_type, item_no),
        "totals": totals,
        "variants": variants,
        "own_monthly": [dict(r) for r in reversed(own_months)],
        "freshness": freshness(db, store),
    }


def _orders_with(db, store, item_type, item_no, days):
    q = f"""SELECT DISTINCT o.order_id FROM order_items i
            JOIN orders o ON o.store=i.store AND o.order_id=i.order_id
            WHERE i.store=? AND i.item_type=? AND i.item_no=?
              AND o.status IN ({','.join('?' * len(SALE_STATUSES))})"""
    args: list[Any] = [store, item_type, item_no, *SALE_STATUSES]
    if days:
        q += " AND o.order_date >= ?"
        args.append((date.today() - timedelta(days=days)).isoformat())
    return [r[0] for r in db.execute(q, args)]


# ── Batch (Listen-Badges) ────────────────────────────────────────────────────


def batch(
    db: sqlite3.Connection, store: str, items: Iterable[tuple[str, str, int | None]]
) -> dict[str, Any]:
    """Kompakte Kennzahlen für viele Items. Schlüssel: "P:3001" oder "P:3001:11".

    Ohne Farbe: Summe über alle Farben, Score = bester Farb-Score (mit Farbe dazu).
    """
    colors = _color_names(db)
    out: dict[str, Any] = {}
    anchors = None
    for item_type, item_no, color_id in items:
        key = f"{item_type}:{item_no}" + (f":{color_id}" if color_id is not None else "")
        if key in out:
            continue
        q = "SELECT * FROM item_stats WHERE store=? AND item_type=? AND item_no=?"
        args: list[Any] = [store, item_type, item_no]
        if color_id is not None:
            q += " AND color_id=?"
            args.append(int(color_id))
        rows = db.execute(q, args).fetchall()
        mq = "SELECT * FROM market WHERE item_type=? AND item_no=?"
        margs: list[Any] = [item_type, item_no]
        if color_id is not None:
            mq += " AND color_id=?"
            margs.append(int(color_id))
        mrows = db.execute(mq, margs).fetchall()
        if not rows and not mrows:
            out[key] = None
            continue
        best = max((r for r in rows if r["score"] is not None), key=lambda r: r["score"], default=None)
        own_keys = {(r["color_id"], r["cond"]) for r in rows}
        # Varianten nur mit Marktdaten (Max führt/verkauft sie nicht): Score aus den Ankern
        mkt_best = None
        mkt_flag = False
        for m in mrows:
            if (m["color_id"], m["cond"]) in own_keys:
                continue
            anchors = anchors or load_anchors(db)
            c = components(m, anchors)
            sc = round(market_score(c), 1)
            mkt_flag = mkt_flag or is_marktrenner(c)
            if mkt_best is None or sc > mkt_best[0]:
                mkt_best = (sc, m)
        t = sum(m["sold_times"] for m in mrows)
        with_stock = [m for m in mrows if m["stock_qty"] is not None]
        mq_ = sum(m["sold_qty"] for m in with_stock)
        ms = sum(m["stock_qty"] for m in with_stock)
        flags = sorted({f for r in rows for f in (r["flags"] or "").split(",") if f} | ({"marktrenner"} if mkt_flag else set()))
        use_mkt = mkt_best is not None and (best is None or mkt_best[0] > best["score"])
        if use_mkt:
            b_score, b_basis, b_color, b_cond = mkt_best[0], "market", mkt_best[1]["color_id"], mkt_best[1]["cond"]
        elif best is not None:
            b_score, b_basis, b_color, b_cond = best["score"], best["score_basis"], best["color_id"], best["cond"]
        else:
            b_score = b_basis = b_color = b_cond = None
        out[key] = {
            "score": b_score,
            "score_basis": b_basis,
            "best_color": (colors.get(b_color) if b_color is not None and color_id is None else None),
            "best_cond": b_cond,
            "qty_365": sum(r["qty_365"] for r in rows),
            "orders_365": sum(r["orders_365"] for r in rows),
            "qty_all": sum(r["qty_all"] for r in rows),
            "last_sold": max((r["last_sold"] for r in rows if r["last_sold"]), default=None),
            "stock_qty": sum(r["stock_qty"] for r in rows),
            "market_sold_times": t if mrows else None,
            "market_sell_through": round(mq_ / (mq_ + ms), 3) if with_stock and (mq_ + ms) else None,
            "flags": flags,
        }
    return out


# ── Ranglisten (MCP + Popup) ────────────────────────────────────────────────

RANK_METRICS = ("qty", "orders", "revenue", "score", "market_demand", "sell_through", "velocity")


def ranking(
    db: sqlite3.Connection,
    store: str,
    metric: str = "qty",
    days: int = 365,
    item_type: str | None = None,
    color_id: int | None = None,
    limit: int = 10,
    in_stock: bool | None = None,
) -> dict[str, Any]:
    metric = metric if metric in RANK_METRICS else "qty"
    limit = max(1, min(100, int(limit)))
    colors = _color_names(db)
    where = ["s.store = ?"]
    args: list[Any] = [store]
    if item_type:
        where.append("s.item_type = ?")
        args.append(item_type[:1].upper())
    if color_id is not None:
        where.append("s.color_id = ?")
        args.append(int(color_id))
    if in_stock is True:
        where.append("s.stock_qty > 0")
    elif in_stock is False:
        where.append("s.stock_qty = 0")

    if metric in ("qty", "orders", "revenue"):
        since = (date.today() - timedelta(days=max(1, int(days)))).isoformat()
        expr = {"qty": "SUM(i.qty)", "orders": "COUNT(DISTINCT o.order_id)",
                "revenue": "SUM(i.qty * i.unit_price)"}[metric]
        w2 = ["i.store = ?", "o.order_date >= ?",
              f"o.status IN ({','.join('?' * len(SALE_STATUSES))})"]
        a2: list[Any] = [store, since, *SALE_STATUSES]
        if item_type:
            w2.append("i.item_type = ?")
            a2.append(item_type[:1].upper())
        if color_id is not None:
            w2.append("i.color_id = ?")
            a2.append(int(color_id))
        rows = db.execute(
            f"""SELECT i.item_type, i.item_no, i.color_id, i.cond, {expr} AS value,
                       SUM(i.qty) AS qty, COUNT(DISTINCT o.order_id) AS orders,
                       ROUND(SUM(i.qty * i.unit_price), 2) AS revenue
                FROM order_items i JOIN orders o ON o.store=i.store AND o.order_id=i.order_id
                WHERE {' AND '.join(w2)}
                GROUP BY i.item_type, i.item_no, i.color_id, i.cond
                ORDER BY value DESC LIMIT ?""",
            (*a2, limit * 3),
        ).fetchall()
        stats = {
            (r["item_type"], r["item_no"], r["color_id"], r["cond"]): r
            for r in db.execute(f"SELECT * FROM item_stats s WHERE {' AND '.join(where)}", args)
        }
        out = []
        for r in rows:
            s = stats.get((r["item_type"], r["item_no"], r["color_id"], r["cond"]))
            if in_stock is not None and s is None:
                continue
            out.append({
                "item_type": r["item_type"], "item_no": r["item_no"],
                "name": _name(db, r["item_type"], r["item_no"]),
                "color": colors.get(r["color_id"]), "color_id": r["color_id"], "cond": r["cond"],
                "qty": r["qty"], "orders": r["orders"], "revenue": r["revenue"],
                "stock_qty": s["stock_qty"] if s else 0,
                "score": s["score"] if s else None,
                "flags": [f for f in ((s["flags"] if s else "") or "").split(",") if f],
            })
            if len(out) >= limit:
                break
        return {"store": store, "metric": metric, "days": days, "rows": out}

    if metric in ("market_demand", "sell_through"):
        # BrickLink-weit (ganze Markttabelle), eigene Zahlen per LEFT JOIN dazu.
        mw, ma = [], []
        if item_type:
            mw.append("m.item_type = ?")
            ma.append(item_type[:1].upper())
        if color_id is not None:
            mw.append("m.color_id = ?")
            ma.append(int(color_id))
        if in_stock is True:
            mw.append("COALESCE(s.stock_qty, 0) > 0")
        elif in_stock is False:
            mw.append("COALESCE(s.stock_qty, 0) = 0")
        order = "m.sold_times DESC" if metric == "market_demand" else \
            "CAST(m.sold_qty AS REAL) / (m.sold_qty + m.stock_qty + 20) DESC"
        if metric == "sell_through":
            mw.append("m.stock_qty IS NOT NULL AND m.sold_times >= 10")
        anchors = load_anchors(db)
        rows = db.execute(
            f"""SELECT m.*, s.score AS s_score, s.score_basis AS s_basis, s.qty_365, s.orders_365,
                       s.stock_qty AS s_stock, s.flags AS s_flags
                FROM market m LEFT JOIN item_stats s ON s.store = ? AND s.item_type=m.item_type
                     AND s.item_no=m.item_no AND s.color_id=m.color_id AND s.cond=m.cond
                {('WHERE ' + ' AND '.join(mw)) if mw else ''} ORDER BY {order} LIMIT ?""",
            (store, *ma, limit),
        ).fetchall()
        out = []
        for r in rows:
            q, s_ = r["sold_qty"], r["stock_qty"]
            c = components(r, anchors)
            out.append({
                "item_type": r["item_type"], "item_no": r["item_no"],
                "name": _name(db, r["item_type"], r["item_no"]),
                "color": colors.get(r["color_id"]), "color_id": r["color_id"], "cond": r["cond"],
                "score": r["s_score"] if r["s_score"] is not None else round(market_score(c), 1),
                "score_basis": r["s_basis"] or "market",
                "qty_365": r["qty_365"] or 0, "orders_365": r["orders_365"] or 0, "stock_qty": r["s_stock"] or 0,
                "market_sold_times_6m": r["sold_times"],
                "market_sell_through": round(q / (q + s_), 3) if s_ is not None and (q + s_) else None,
                "market_avg_price": _r(r["sold_avg"] if r["sold_avg"] is not None else r["sold_qty_avg"], 4),
                "flags": [f for f in (r["s_flags"] or "").split(",") if f],
            })
        return {"store": store, "metric": metric, "rows": out}

    # score / velocity: Max' eigene Teile
    col = "s.score" if metric == "score" else "s.velocity"
    rows = db.execute(
        f"""SELECT s.*, m.sold_times, m.sold_qty, m.stock_qty AS m_stock_qty, COALESCE(m.sold_avg, m.sold_qty_avg) AS m_avg
            FROM item_stats s LEFT JOIN market m ON m.item_type=s.item_type AND m.item_no=s.item_no
                 AND m.color_id=s.color_id AND m.cond=s.cond
            WHERE {' AND '.join(where)} AND {col} IS NOT NULL ORDER BY {col} DESC LIMIT ?""",
        (*args, limit),
    ).fetchall()
    out = []
    for r in rows:
        q, s_ = r["sold_qty"], r["m_stock_qty"]
        out.append({
            "item_type": r["item_type"], "item_no": r["item_no"],
            "name": _name(db, r["item_type"], r["item_no"]),
            "color": colors.get(r["color_id"]), "color_id": r["color_id"], "cond": r["cond"],
            "score": r["score"], "score_basis": r["score_basis"],
            "qty_365": r["qty_365"], "orders_365": r["orders_365"], "stock_qty": r["stock_qty"],
            "market_sold_times_6m": r["sold_times"],
            "market_sell_through": round(q / (q + s_), 3) if q is not None and s_ is not None and (q + s_) else None,
            "market_avg_price": _r(r["m_avg"], 4),
            "flags": [f for f in (r["flags"] or "").split(",") if f],
        })
    return {"store": store, "metric": metric, "rows": out}


def flagged(db: sqlite3.Connection, store: str, flag: str, limit: int = 20, order: str = "score") -> dict[str, Any]:
    """Teile mit einem Signal (nachkaufen, ausverkauft, ladenhueter, marktrenner, teuer, guenstig)."""
    colors = _color_names(db)
    if flag == "marktrenner":
        return _marktrenner(db, store, limit, colors)
    order_sql = {
        "score": "score DESC",
        "velocity": "velocity DESC",
        "value": "stock_qty * COALESCE(stock_price, 0) DESC",
        "age": "COALESCE(last_sold, stock_since) ASC",
    }.get(order, "score DESC")
    rows = db.execute(
        f"""SELECT * FROM item_stats WHERE store=? AND (',' || flags || ',') LIKE ?
            ORDER BY {order_sql} LIMIT ?""",
        (store, f"%,{flag},%", max(1, min(200, int(limit)))),
    ).fetchall()
    total = db.execute(
        "SELECT COUNT(*), SUM(stock_qty * COALESCE(stock_price,0)) FROM item_stats WHERE store=? AND (',' || flags || ',') LIKE ?",
        (store, f"%,{flag},%"),
    ).fetchone()
    return {
        "store": store,
        "flag": flag,
        "meaning": FLAG_TEXT.get(flag, flag),
        "total": total[0],
        "stock_value_total": round(total[1] or 0, 2),
        "rows": [
            {
                "item_type": r["item_type"], "item_no": r["item_no"],
                "name": _name(db, r["item_type"], r["item_no"]),
                "color": colors.get(r["color_id"]), "color_id": r["color_id"], "cond": r["cond"],
                "score": r["score"], "qty_365": r["qty_365"], "orders_365": r["orders_365"],
                "stock_qty": r["stock_qty"], "stock_price": r["stock_price"],
                "coverage_days": r["coverage_days"], "last_sold": r["last_sold"],
                "stock_since": r["stock_since"],
            }
            for r in rows
        ],
    }


def _marktrenner(db: sqlite3.Connection, store: str, limit: int, colors: dict[int, str]) -> dict[str, Any]:
    """BrickLink-weit gefragt und schnell abverkauft, aber bei Max NICHT im Lager — über die
    ganze Markttabelle. Vorfilter per SQL auf die Nachfrage-Schwelle (D ≥ 0,6 ⇔ T ≥ T95^0,6 − 1)."""
    anchors = load_anchors(db)
    t_min = math.expm1(MARKTRENNER_DEMAND * math.log1p(anchors["t95"]))
    rows = db.execute(
        """SELECT m.*, s.qty_365, s.orders_365 FROM market m
           LEFT JOIN item_stats s ON s.store = ? AND s.item_type=m.item_type AND s.item_no=m.item_no
                AND s.color_id=m.color_id AND s.cond=m.cond
           WHERE m.sold_times >= ? AND COALESCE(s.stock_qty, 0) = 0""",
        (store, t_min),
    ).fetchall()
    hits = []
    for r in rows:
        c = components(r, anchors)
        if is_marktrenner(c):
            hits.append((market_score(c), r))
    hits.sort(key=lambda x: x[0], reverse=True)
    return {
        "store": store,
        "flag": "marktrenner",
        "meaning": FLAG_TEXT["marktrenner"],
        "total": len(hits),
        "stock_value_total": 0.0,
        "rows": [
            {
                "item_type": r["item_type"], "item_no": r["item_no"],
                "name": _name(db, r["item_type"], r["item_no"]),
                "color": colors.get(r["color_id"]), "color_id": r["color_id"], "cond": r["cond"],
                "score": round(sc, 1), "qty_365": r["qty_365"] or 0, "orders_365": r["orders_365"] or 0,
                "stock_qty": 0, "market_sold_times_6m": r["sold_times"],
                "market_sell_through": round(r["sold_qty"] / (r["sold_qty"] + r["stock_qty"]), 3)
                if r["stock_qty"] is not None and (r["sold_qty"] + r["stock_qty"]) else None,
                "market_avg_price": _r(r["sold_avg"] if r["sold_avg"] is not None else r["sold_qty_avg"], 4),
            }
            for sc, r in hits[: max(1, min(200, int(limit)))]
        ],
    }


def own_trends(db: sqlite3.Connection, store: str, limit: int = 15, min_orders: int = 3) -> dict[str, Any]:
    """Eigene Aufsteiger/Absteiger: Bestellzeilen der letzten 90 Tage gegen die 275 davor (pro Tag)."""
    colors = _color_names(db)
    rows = db.execute(
        "SELECT * FROM item_stats WHERE store=? AND orders_365 >= ?", (store, int(min_orders))
    ).fetchall()
    scored = []
    for r in rows:
        recent = r["orders_90"] / 90.0
        older = (r["orders_365"] - r["orders_90"]) / 275.0
        ratio = (recent + 0.5 / 90) / (older + 0.5 / 275)
        scored.append((ratio, r))
    scored.sort(key=lambda x: x[0], reverse=True)

    def fmt(ratio, r):
        return {
            "item_type": r["item_type"], "item_no": r["item_no"],
            "name": _name(db, r["item_type"], r["item_no"]),
            "color": colors.get(r["color_id"]), "cond": r["cond"],
            "orders_90": r["orders_90"], "orders_365": r["orders_365"],
            "trend_factor": round(ratio, 2), "stock_qty": r["stock_qty"], "score": r["score"],
        }

    return {
        "store": store,
        "rising": [fmt(*x) for x in scored[:limit] if x[0] > 1.2],
        "falling": [fmt(*x) for x in reversed(scored[-limit:]) if x[0] < 0.8],
    }


def overview(db: sqlite3.Connection, store: str, months: int = 12) -> dict[str, Any]:
    since = (date.today().replace(day=1) - timedelta(days=31 * (max(1, months) - 1))).replace(day=1).isoformat()
    st = ",".join("?" * len(SALE_STATUSES))
    per_month = db.execute(
        f"""SELECT substr(order_date,1,7) AS month, COUNT(*) AS orders, SUM(items) AS items,
                   ROUND(SUM(subtotal),2) AS revenue
            FROM orders WHERE store=? AND order_date >= ? AND status IN ({st})
            GROUP BY month ORDER BY month""",
        (store, since, *SALE_STATUSES),
    ).fetchall()
    types = db.execute(
        f"""SELECT i.item_type, SUM(i.qty) AS qty, ROUND(SUM(i.qty*i.unit_price),2) AS revenue,
                   COUNT(DISTINCT i.item_no || ':' || i.color_id) AS distinct_items
            FROM order_items i JOIN orders o ON o.store=i.store AND o.order_id=i.order_id
            WHERE i.store=? AND o.order_date >= ? AND o.status IN ({st})
            GROUP BY i.item_type ORDER BY revenue DESC""",
        (store, since, *SALE_STATUSES),
    ).fetchall()
    colors = _color_names(db)
    top_colors = db.execute(
        f"""SELECT i.color_id, SUM(i.qty) AS qty, ROUND(SUM(i.qty*i.unit_price),2) AS revenue
            FROM order_items i JOIN orders o ON o.store=i.store AND o.order_id=i.order_id
            WHERE i.store=? AND o.order_date >= ? AND o.status IN ({st}) AND i.item_type='P'
            GROUP BY i.color_id ORDER BY qty DESC LIMIT 10""",
        (store, since, *SALE_STATUSES),
    ).fetchall()
    inv = db.execute(
        """SELECT COUNT(*) AS lots, SUM(qty) AS qty, ROUND(SUM(qty*COALESCE(price,0)),2) AS value
           FROM inventory WHERE store=?""",
        (store,),
    ).fetchone()
    flags = {}
    for f in FLAG_TEXT:
        if f == "marktrenner":
            flags[f] = _marktrenner(db, store, 1, colors)["total"]
            continue
        flags[f] = db.execute(
            "SELECT COUNT(*) FROM item_stats WHERE store=? AND (',' || flags || ',') LIKE ?",
            (store, f"%,{f},%"),
        ).fetchone()[0]
    total_orders = sum(r["orders"] for r in per_month)
    total_rev = sum(r["revenue"] or 0 for r in per_month)
    return {
        "store": store,
        "since": since,
        "orders": total_orders,
        "revenue": round(total_rev, 2),
        "avg_order_value": round(total_rev / total_orders, 2) if total_orders else None,
        "per_month": [dict(r) for r in per_month],
        "by_item_type": [dict(r) for r in types],
        "top_part_colors": [
            {"color": colors.get(r["color_id"], r["color_id"]), "qty": r["qty"], "revenue": r["revenue"]}
            for r in top_colors
        ],
        "inventory": dict(inv) if inv else None,
        "signals": flags,
        "freshness": freshness(db, store),
    }


def freshness(db: sqlite3.Connection, store: str) -> dict[str, Any]:
    now = time.time()

    def age(key: str) -> float | None:
        v = meta_get(db, key)
        return round((now - int(v)) / 3600.0, 1) if v else None

    market = db.execute("SELECT COUNT(*), MIN(fetched_at), MAX(fetched_at) FROM market").fetchone()
    queue = db.execute(
        "SELECT COUNT(*), SUM(priority >= 100) FROM fetch_queue WHERE attempts < 3"
    ).fetchone()
    orders = db.execute(
        "SELECT COUNT(*), MIN(order_date), MAX(order_date), SUM(items_state='ok') FROM orders WHERE store=?",
        (store,),
    ).fetchone()
    return {
        "orders_age_hours": age(f"orders_synced:{store}"),
        "inventory_age_hours": age(f"inventory_synced:{store}"),
        "stats_age_hours": age("stats_computed"),
        "orders_known": orders[0],
        "orders_with_items": orders[3] or 0,
        "orders_first": orders[1],
        "orders_last": orders[2],
        "market_items": market[0],
        "market_oldest_hours": round((now - market[1]) / 3600.0, 1) if market[1] else None,
        "queue": queue[0] or 0,
        "queue_ondemand": queue[1] or 0,
    }


def score_badge_color(score: float | None) -> str:
    if score is None or (isinstance(score, float) and math.isnan(score)):
        return "none"
    return "high" if score >= 65 else "mid" if score >= 40 else "low"

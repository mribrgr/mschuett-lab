"""Kennzahlen und Score pro Shop × Item × Farbe × Zustand.

Score 0–100 = wie gut verkauft sich das Teil (für diesen Shop und am Markt):

    Own  = min(1, log1p(r) / log1p(r99))     r = Σ Bestellzeilen · 2^(−Alter/180 Tage)
    c    = n365 / (n365 + 3)                  Vertrauen in die eigenen Daten
    D    = min(1, log1p(T) / log1p(T95))      T = Verkäufe am Markt, letzte 6 Monate
    STR* = (Q + k·m) / (Q + S + k)            Sell-Through, geglättet (k=20 Stück)
    P    = Perzentil von log(Ø-Preis · Q/T)   Umsatz pro Verkauf (Pick-Aufwand ist fix)

    Score = 100 · (0,35·c·Own + 0,30·D + 0,25·STR* + 0,10·P) / (0,35·c + 0,65)

Log-Skalen, weil Verkaufszahlen extrem schief verteilt sind (3023 schwarz: 19.000
Verkäufe in 6 Monaten, die meisten Teile: eine Handvoll). Bestellzeilen statt Stück,
weil eine einzelne 500er-Bestellung sonst alles überstrahlt. `c` sorgt dafür, dass
ein einzelner eigener Verkauf ein Teil nicht nach oben spült: ohne eigene Historie
rechnet der Score nur mit dem Markt, mit viel Historie zählt sie voll.

Fehlen Marktdaten, ist der Score der Eigen-Wert × (0,6 + 0,4·c) (`score_basis = own`), fehlt
eigene Historie, der reine Markt-Wert (`market`). Die Basis wird immer mitgeliefert.
"""

from __future__ import annotations

import bisect
import json
import math
import sqlite3
import time
from datetime import date, timedelta
from typing import Any

from .db import SALE_STATUSES, meta_get, meta_set, tx

HALF_LIFE_DAYS = 180.0
STR_PRIOR_K = 20.0
WEIGHTS = {"own": 0.35, "demand": 0.30, "str": 0.25, "price": 0.10}


def _percentile(values: list[float], q: float, default: float) -> float:
    vals = sorted(v for v in values if v is not None and v > 0)
    if not vals:
        return default
    idx = min(len(vals) - 1, max(0, int(round(q * (len(vals) - 1)))))
    return vals[idx]


def _days_between(a: str, b: date) -> int:
    try:
        return (b - date.fromisoformat(a[:10])).days
    except (TypeError, ValueError):
        return 10**6


ANCHOR_QUANTILES = 200
MARKTRENNER_DEMAND = 0.6
MARKTRENNER_STR = 0.45


def compute_anchors(db: sqlite3.Connection) -> dict[str, Any]:
    """Bezugsgrößen für die Markt-Komponenten aus der GANZEN Markttabelle.

    Seit bricklink-data alle aktiven Teil-Farben liefert (Hunderttausende Zeilen), wird nichts
    davon mehr komplett in den Speicher geladen: Perzentile per SQL (ORDER BY … OFFSET), der
    Umsatz-je-Verkauf als 200 Stützstellen. Gespeichert in meta, Neuberechnung nach Feed-Läufen.
    """
    def nth(sql: str, n: int, args: tuple = ()) -> float | None:
        row = db.execute(sql + " LIMIT 1 OFFSET ?", (*args, max(0, n))).fetchone()
        return float(row[0]) if row else None

    n = db.execute("SELECT COUNT(*) FROM market WHERE sold_times > 0").fetchone()[0]
    t95 = nth("SELECT sold_times FROM market WHERE sold_times > 0 ORDER BY sold_times", int(0.95 * (n - 1))) if n else None
    ns = db.execute(
        "SELECT COUNT(*) FROM market WHERE stock_qty IS NOT NULL AND sold_qty + stock_qty > 0"
    ).fetchone()[0]
    median_str = nth(
        "SELECT CAST(sold_qty AS REAL) / (sold_qty + stock_qty) AS v FROM market "
        "WHERE stock_qty IS NOT NULL AND sold_qty + stock_qty > 0 ORDER BY v",
        ns // 2,
    ) if ns else None
    nr = db.execute("SELECT COUNT(*) FROM market WHERE sold_times > 0 AND sold_qty_avg > 0").fetchone()[0]
    quants: list[float] = []
    if nr:
        step = max(1, nr // ANCHOR_QUANTILES)
        last = None
        for i, (v,) in enumerate(db.execute(
            "SELECT sold_qty_avg * sold_qty / sold_times AS v FROM market "
            "WHERE sold_times > 0 AND sold_qty_avg > 0 ORDER BY v"
        )):
            if i % step == 0:
                quants.append(float(v))
            last = float(v)
        if last is not None and (not quants or quants[-1] != last):
            quants.append(last)
    return {
        "t95": max(10.0, t95 or 10.0),
        "median_str": median_str if median_str is not None else 0.3,
        "rps_q": quants,
        "rows": n,
        "computed_at": int(time.time()),
    }


def components(m: Any, anchors: dict[str, Any]) -> dict[str, float] | None:
    """D, STR*, P für EINE Marktzeile (sqlite3.Row oder dict)."""
    if m is None:
        return None
    q, t, s = (m["sold_qty"] or 0), (m["sold_times"] or 0), m["stock_qty"]
    d = min(1.0, math.log1p(t) / math.log1p(anchors["t95"]))
    med = anchors["median_str"]
    # Angebot unbekannt → neutral (Median), statt einen Sell-Through von 100 % zu erfinden
    str_s = med if s is None else (q + STR_PRIOR_K * med) / (q + s + STR_PRIOR_K)
    p = 0.0
    qs = anchors.get("rps_q") or []
    if t and m["sold_qty_avg"] and qs:
        p = bisect.bisect_left(qs, m["sold_qty_avg"] * q / t) / max(1, len(qs) - 1) if len(qs) > 1 else 0.5
    return {"demand": d, "str": str_s, "price": min(1.0, p)}


def market_score(c: dict[str, float]) -> float:
    return 100.0 * (
        WEIGHTS["demand"] * c["demand"] + WEIGHTS["str"] * c["str"] + WEIGHTS["price"] * c["price"]
    ) / (WEIGHTS["demand"] + WEIGHTS["str"] + WEIGHTS["price"])


def is_marktrenner(c: dict[str, float] | None) -> bool:
    return bool(c) and c["demand"] >= MARKTRENNER_DEMAND and c["str"] >= MARKTRENNER_STR


def load_anchors(db: sqlite3.Connection) -> dict[str, Any]:
    raw = meta_get(db, "market_anchors")
    if raw:
        try:
            return json.loads(raw)
        except ValueError:
            pass
    return compute_anchors(db)


def store_anchors(db: sqlite3.Connection, anchors: dict[str, Any]) -> None:
    with tx(db):
        meta_set(db, "market_anchors", json.dumps(anchors))


def recompute(
    db: sqlite3.Connection, store: str, today: date | None = None, anchors: dict[str, Any] | None = None
) -> dict[str, Any]:
    """item_stats für einen Shop neu berechnen — NUR für Max' eigene Teile (verkauft oder im
    Lager, ~14.000 Zeilen, < 2 s). Reine Marktteile bekommen ihren Score beim Abruf
    (query.py) aus denselben Ankern; Hunderttausende Katalogzeilen hier zu materialisieren
    kostete 46 s pro Lauf und lief nach jedem Marktabruf."""
    anchors = anchors or load_anchors(db)
    today = today or date.today()
    now = int(time.time())
    d30, d90, d365 = (today - timedelta(days=n) for n in (30, 90, 365))

    placeholders = ",".join("?" * len(SALE_STATUSES))
    sales = db.execute(
        f"""
        SELECT i.item_type, i.item_no, i.color_id, i.cond, o.order_date, i.qty, i.unit_price, o.order_id
        FROM order_items i JOIN orders o ON o.store = i.store AND o.order_id = i.order_id
        WHERE i.store = ? AND o.status IN ({placeholders})
        """,
        (store, *SALE_STATUSES),
    ).fetchall()

    agg: dict[tuple, dict[str, Any]] = {}

    def bucket(key: tuple) -> dict[str, Any]:
        b = agg.get(key)
        if b is None:
            b = agg[key] = {
                "qty_30": 0, "qty_90": 0, "qty_365": 0, "qty_all": 0,
                "o30": set(), "o90": set(), "o365": set(), "oall": set(),
                "revenue_365": 0.0, "revenue_all": 0.0,
                "first_sold": None, "last_sold": None, "velocity": 0.0,
                "stock_qty": 0, "stock_lots": 0, "stock_value": 0.0,
                "stock_since": None, "inv_last_sold": None,
            }
        return b

    for r in sales:
        key = (r["item_type"], r["item_no"], r["color_id"], r["cond"])
        b = bucket(key)
        day = r["order_date"][:10]
        try:
            dt = date.fromisoformat(day)
        except ValueError:
            continue
        qty, rev = r["qty"], r["qty"] * (r["unit_price"] or 0.0)
        b["qty_all"] += qty
        b["oall"].add(r["order_id"])
        b["revenue_all"] += rev
        if dt >= d365:
            b["qty_365"] += qty
            b["o365"].add(r["order_id"])
            b["revenue_365"] += rev
        if dt >= d90:
            b["qty_90"] += qty
            b["o90"].add(r["order_id"])
        if dt >= d30:
            b["qty_30"] += qty
            b["o30"].add(r["order_id"])
        b["velocity"] += 2 ** (-max(0, (today - dt).days) / HALF_LIFE_DAYS)
        b["first_sold"] = min(b["first_sold"] or day, day)
        b["last_sold"] = max(b["last_sold"] or day, day)

    for r in db.execute(
        """SELECT item_type, item_no, color_id, cond, qty, price, date_added, date_last_sold
           FROM inventory WHERE store = ?""",
        (store,),
    ):
        b = bucket((r["item_type"], r["item_no"], r["color_id"], r["cond"]))
        b["stock_qty"] += r["qty"]
        b["stock_lots"] += 1
        b["stock_value"] += r["qty"] * (r["price"] or 0.0)
        if r["date_added"]:
            b["stock_since"] = min(b["stock_since"] or r["date_added"], r["date_added"])
        if r["date_last_sold"]:
            b["inv_last_sold"] = max(b["inv_last_sold"] or r["date_last_sold"], r["date_last_sold"])

    market_rows = db.execute(
        """SELECT m.* FROM market m WHERE (m.item_type, m.item_no, m.color_id, m.cond) IN (
               SELECT item_type, item_no, color_id, cond FROM inventory WHERE store = ?
               UNION SELECT item_type, item_no, color_id, cond FROM order_items WHERE store = ?)""",
        (store, store),
    ).fetchall()
    market = {(r["item_type"], r["item_no"], r["color_id"], r["cond"]): r for r in market_rows}
    comps = {k: components(m, anchors) for k, m in market.items()}

    # Anker = 99. Perzentil: mit P95 lag bei SteinAberFein (120 Bestellungen mit Positionen)
    # jedes Teil mit ≥ 3 Bestellzeilen auf 100 — der Score unterschied die Renner nicht mehr.
    r95 = max(2.0, _percentile([b["velocity"] for b in agg.values()], 0.99, 2.0))

    out_rows = []
    for key, b in agg.items():
        n365 = len(b["o365"])
        own = min(1.0, math.log1p(b["velocity"]) / math.log1p(r95)) if b["velocity"] else 0.0
        c = n365 / (n365 + 3.0)
        mc = comps.get(key)
        has_own = bool(b["oall"])
        if mc:
            num = (
                WEIGHTS["own"] * c * own
                + WEIGHTS["demand"] * mc["demand"]
                + WEIGHTS["str"] * mc["str"]
                + WEIGHTS["price"] * mc["price"]
            )
            den = WEIGHTS["own"] * c + WEIGHTS["demand"] + WEIGHTS["str"] + WEIGHTS["price"]
            score = 100.0 * num / den
            mkt_score = market_score(mc)
            basis = "both" if has_own else "market"
        else:
            mkt_score = None
            # Ohne Markt bleibt nur die eigene Historie — dann zählt das Vertrauen c mit, sonst
            # stünde ein einzelner Verkauf eines seltenen Teils gleichauf mit einem Dauerrenner.
            score = 100.0 * own * (0.6 + 0.4 * c) if has_own else None
            basis = "own" if has_own else None

        last_sold = max(filter(None, [b["last_sold"], b["inv_last_sold"]]), default=None)
        daily = b["qty_365"] / 365.0
        coverage = (b["stock_qty"] / daily) if daily > 0 else None
        stock_price = (b["stock_value"] / b["stock_qty"]) if b["stock_qty"] else None

        flags = []
        if n365 >= 2 and b["stock_qty"] == 0:
            flags.append("ausverkauft")
        elif n365 >= 3 and coverage is not None and coverage < 45:
            flags.append("nachkaufen")
        if b["stock_qty"] > 0:
            since_sale = _days_between(last_sold, today) if last_sold else None
            since_stock = _days_between(b["stock_since"], today) if b["stock_since"] else 0
            if (since_sale is None and since_stock > 365) or (since_sale is not None and since_sale > 365):
                flags.append("ladenhueter")
        m = market.get(key)
        if mc and m is not None:
            if b["stock_qty"] == 0 and is_marktrenner(mc):
                flags.append("marktrenner")
            market_price = m["sold_avg"] if m["sold_avg"] is not None else m["sold_qty_avg"]
            if stock_price and market_price:
                ratio = stock_price / market_price
                if ratio >= 1.4:
                    flags.append("teuer")
                elif ratio <= 0.7:
                    flags.append("guenstig")

        out_rows.append(
            (
                store, *key,
                b["qty_30"], b["qty_90"], b["qty_365"], b["qty_all"],
                len(b["o30"]), len(b["o90"]), n365, len(b["oall"]),
                round(b["revenue_365"], 2), round(b["revenue_all"], 2),
                round(b["revenue_365"] / b["qty_365"], 4) if b["qty_365"] else None,
                b["first_sold"], last_sold, round(b["velocity"], 4),
                b["stock_qty"], b["stock_lots"],
                round(stock_price, 4) if stock_price else None,
                b["stock_since"],
                round(coverage, 1) if coverage is not None else None,
                round(100.0 * own, 1) if has_own else None,
                round(mkt_score, 1) if mkt_score is not None else None,
                round(score, 1) if score is not None else None,
                basis,
                ",".join(flags),
                now,
            )
        )

    with tx(db):
        db.execute("DELETE FROM item_stats WHERE store = ?", (store,))
        db.executemany(
            f"INSERT INTO item_stats VALUES ({','.join('?' * 30)})",
            out_rows,
        )
    return {
        "store": store,
        "rows": len(out_rows),
        "sales_lines": len(sales),
        "market_rows": len(market_rows),
        "anchors": {"r99": round(r95, 3), "t95": anchors["t95"], "market_total": anchors.get("rows")},
    }

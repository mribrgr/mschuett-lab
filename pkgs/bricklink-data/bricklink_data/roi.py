"""ROI-Prognose für das eigene Lager: wie schnell verkauft sich ein Lot, was bringt es, wie viel
Kapital steckt darin — aus dem Verkaufs-Ledger (Markt) und den eigenen Bestellungen.

Modell je Item-Farbe-Zustand (Ziel), täglich neu geschätzt, ohne Handarbeit:

  Markt m   = verkaufte Stück pro Tag durch Verkäufer aus dem Shop-Land (Ledger, Fenster W).
              Das ist der Markt, den ein Shop dieses Landes realistisch bedient (inkl. Export).
  Anteil s  = eigener Anteil daran. Gamma-Poisson: eigene Stück ~ Poisson(s · Markt-Stück),
              s ~ Gamma(α, α/s0). Schätzer (eigene + α) / (Markt + α/s0): wenig eigene Historie →
              Richtung Shop-Durchschnitt s0, viel Historie → eigene Zahl. α wird aus allen Zielen
              per Maximum-Likelihood gelernt (Negativ-Binomial-Randverteilung) — je mehr Daten,
              desto genauer, ohne dass jemand eine Konstante nachstellt.
  Kalibrierung c = Σ tatsächlich / Σ vorhergesagt aus dem Backtest: dasselbe Modell, gerechnet
              mit den Daten bis vor `backtest_days`, gegen die echten eigenen Verkäufe danach.
  Rate r    = c · m · s  (Stück/Tag, nur für Tage, an denen der Shop geöffnet war).

Geschlossene Zeiten (Urlaub) verzerren Anteil und Backtest: Lücken ≥ `closed_gap_days` ohne
eigene Bestellung zählen nicht als Verkaufstage.

Was das Modell (noch) NICHT kann: Preiselastizität (der eigene Preis im Verhältnis zum
Markt steht als Spalte daneben), Saison (braucht ≥ 12 Monate Ledger), Ziele ohne Ledger-Daten
(bis zum Ende des Erstdurchlaufs: Rückfall auf den Affiliate-Stand × Länder-Anteil).
"""

from __future__ import annotations

import logging
import math
import time
from datetime import date, timedelta
from typing import Any

from .context import Context

log = logging.getLogger("bricklink-data.roi")

LOTS = {
    "store": "VARCHAR",
    "lot_id": "BIGINT",
    "item_type": "VARCHAR",
    "item_no": "VARCHAR",
    "color_id": "INTEGER",
    "cond": "VARCHAR",
    "qty": "INTEGER",
    "price": "DOUBLE",
    "my_cost": "DOUBLE",
    "date_added": "DATE",
    "date_last_sold": "DATE",
    "market_source": "VARCHAR",
    "market_units_day": "DOUBLE",
    "market_price": "DOUBLE",
    "price_ratio": "DOUBLE",
    "own_units_window": "INTEGER",
    "share": "DOUBLE",
    "rate_day": "DOUBLE",
    "days_to_sell": "DOUBLE",
    "units_90d": "DOUBLE",
    "revenue_90d": "DOUBLE",
    "units_365d": "DOUBLE",
    "profit_365d": "DOUBLE",
    "capital": "DOUBLE",
    "roi_365d": "DOUBLE",
    # Tatsächlich gezahlte Stückpreise der Händler aus dem Shop-Land, letzte `market_days`, gleicher
    # Zustand (Ledger). Die Werkzeuge (tools.py) leiten daraus Preisvorschläge ab.
    "mkt_sales": "INTEGER",
    "mkt_p25": "DOUBLE",
    "mkt_p40": "DOUBLE",
    "mkt_p50": "DOUBLE",
    "mkt_p60": "DOUBLE",
    "mkt_p75": "DOUBLE",
}

PREDICTIONS = {
    "store": "VARCHAR",
    "item_type": "VARCHAR",
    "item_no": "VARCHAR",
    "color_id": "INTEGER",
    "cond": "VARCHAR",
    "rate_day": "DOUBLE",
    "made_on": "DATE",
}

Key = tuple[str, str, int, str]


# ── Statistik ────────────────────────────────────────────────────────────────


def _nb_loglik(alpha: float, s0: float, data: list[tuple[float, float]]) -> float:
    """Log-Likelihood der Negativ-Binomial-Randverteilung: y ~ Poisson(s·n), s ~ Gamma(α, α/s0)."""
    beta = alpha / s0
    total = 0.0
    lg_a = math.lgamma(alpha)
    for y, n in data:
        total += (
            math.lgamma(y + alpha) - lg_a - math.lgamma(y + 1)
            + alpha * math.log(beta / (beta + n))
            + (y * math.log(n / (beta + n)) if y else 0.0)
        )
    return total


def fit_alpha(data: list[tuple[float, float]], s0: float) -> float:
    """α per Goldener-Schnitt-Suche auf log α ∈ [1e-3, 1e3]. Wenige Daten → α bleibt mittel."""
    if len(data) < 10 or s0 <= 0:
        return 1.0
    lo, hi = math.log(1e-3), math.log(1e3)
    g = (math.sqrt(5) - 1) / 2
    a, b = hi - g * (hi - lo), lo + g * (hi - lo)
    fa, fb = _nb_loglik(math.exp(a), s0, data), _nb_loglik(math.exp(b), s0, data)
    for _ in range(60):
        if fa < fb:
            lo, a, fa = a, b, fb
            b = lo + g * (hi - lo)
            fb = _nb_loglik(math.exp(b), s0, data)
        else:
            hi, b, fb = b, a, fa
            a = hi - g * (hi - lo)
            fa = _nb_loglik(math.exp(a), s0, data)
    return math.exp((lo + hi) / 2)


def expected_sold(rate: float, days: float, qty: int) -> float:
    """E[min(N, qty)] mit N ~ Poisson(rate·days): mehr als das Lot kann nicht verkauft werden."""
    lam = rate * days
    if lam <= 0 or qty <= 0:
        return 0.0
    if lam > 400 or qty > 2000:
        return float(min(lam, qty))
    # E[min(N,q)] = Σ_{k<q} P(N > k)
    p = math.exp(-lam)
    cdf = p
    total = 0.0
    for k in range(qty):
        total += 1.0 - cdf
        p *= lam / (k + 1)
        cdf += p
        if 1.0 - cdf < 1e-12:
            break
    return total


def spearman(xs: list[float], ys: list[float]) -> float | None:
    """Rangkorrelation (Bindungen gemittelt): sortiert das Modell die Ziele richtig?"""
    if len(xs) < 5:
        return None

    def ranks(v: list[float]) -> list[float]:
        order = sorted(range(len(v)), key=lambda i: v[i])
        r = [0.0] * len(v)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and v[order[j + 1]] == v[order[i]]:
                j += 1
            for k in range(i, j + 1):
                r[order[k]] = (i + j) / 2
            i = j + 1
        return r

    rx, ry = ranks(xs), ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    vx = math.sqrt(sum((a - mx) ** 2 for a in rx))
    vy = math.sqrt(sum((b - my) ** 2 for b in ry))
    return round(cov / (vx * vy), 3) if vx and vy else None


def open_days(order_days: list[date], start: date, end: date, gap: int) -> int:
    """Tage in [start, end), an denen der Shop als geöffnet gilt: Lücken ≥ gap Tage ohne
    Bestellung gelten als geschlossen (Urlaubsmodus)."""
    span = (end - start).days
    if span <= 0:
        return 0
    days = sorted(d for d in order_days if start <= d < end)
    closed = 0
    prev = start
    for d in days + [end]:
        g = (d - prev).days
        if g >= gap:
            closed += g
        prev = d
    return max(1, span - closed)


# ── Daten ────────────────────────────────────────────────────────────────────


def load_fetched(ctx: Context, con: Any) -> int:
    """Temp-Tabelle `fetched`: Ziel → Tag des letzten Ledger-Abrufs. Danach liegende Verkäufe
    kennt der Ledger noch nicht; ein Fenster bis heute muss je Ziel dort enden (`_market`)."""
    rows = [(*k, v["fetched"]) for k, v in ctx.state.sales_cursors().items() if v.get("fetched")]
    return ctx.lake.temp_table(con, "fetched", {"item_type": "VARCHAR", "item_no": "VARCHAR", "color_id": "INTEGER", "cond": "VARCHAR", "day": "DATE"}, rows)


def _market(con: Any, country: str, start: str, end: str, per_fetch: bool = False) -> dict[Key, tuple[float, float, int]]:
    """Ziel → (Stück, Median-Stückpreis, Verkäufe) der Verkäufer aus `country` in [start, end).
    per_fetch: das Fenster endet je Ziel am Tag seines letzten Abrufs (Tabelle `fetched`), die
    Stück werden auf die volle Fensterlänge hochgerechnet — sonst sähe ein vor drei Wochen
    abgefragtes Teil um drei Wochen Verkäufe schwächer aus als ein gestern abgefragtes."""
    if not per_fetch:
        rows = con.execute(
            """
            SELECT item_type, item_no, color_id, cond, sum(quantity), median(unit_price), count(*)
            FROM sales WHERE seller_country = ? AND date_ordered >= CAST(? AS TIMESTAMP) AND date_ordered < CAST(? AS TIMESTAMP)
            GROUP BY ALL
            """,
            [country, start, end],
        ).fetchall()
        return {(t, n, int(c), cond): (float(u), float(p or 0), int(k)) for t, n, c, cond, u, p, k in rows}
    rows = con.execute(
        """
        WITH f AS (SELECT *, least(CAST(? AS DATE), day + 1) AS stop FROM fetched WHERE day + 1 > CAST(? AS DATE))
        SELECT s.item_type, s.item_no, s.color_id, s.cond, sum(s.quantity), median(s.unit_price), count(*),
               any_value(date_diff('day', CAST(? AS DATE), f.stop))
        FROM sales s JOIN f USING (item_type, item_no, color_id, cond)
        WHERE s.seller_country = ? AND s.date_ordered >= CAST(? AS TIMESTAMP) AND s.date_ordered < CAST(f.stop AS TIMESTAMP)
        GROUP BY ALL
        """,
        [end, start, start, country, start],
    ).fetchall()
    full = (date.fromisoformat(end) - date.fromisoformat(start)).days
    return {(t, n, int(c), cond): (float(u) * full / max(1, d), float(p or 0), int(k)) for t, n, c, cond, u, p, k, d in rows}


def _prices(con: Any, country: str, start: str, end: str) -> dict[Key, tuple[int, float, float, float, float, float]]:
    """Ziel → (Verkäufe, p25, p40, p50, p60, p75) der gezahlten Stückpreise in [start, end)."""
    rows = con.execute(
        """
        SELECT item_type, item_no, color_id, cond, count(*),
               quantile_cont(unit_price, [0.25, 0.4, 0.5, 0.6, 0.75])
        FROM sales WHERE seller_country = ? AND date_ordered >= CAST(? AS TIMESTAMP) AND date_ordered < CAST(? AS TIMESTAMP)
        GROUP BY ALL
        """,
        [country, start, end],
    ).fetchall()
    return {(t, n, int(c), cond): (int(k), *[float(x) for x in q]) for t, n, c, cond, k, q in rows}


def _covered(con: Any) -> set[Key]:
    """Ziele, die der Ledger schon abgefragt hat (auch ohne Verkauf im Fenster = Markt 0)."""
    return {(t, n, int(c), cond) for t, n, c, cond in con.execute("SELECT DISTINCT item_type, item_no, color_id, cond FROM sales").fetchall()}


def _own_sales(con: Any, have: dict[str, str]) -> list[tuple[str, Key, date, int]]:
    if "order_items" not in have or "orders" not in have:
        return []
    rows = con.execute(
        """
        SELECT oi.store, oi.item_type, oi.item_no, oi.color_id, oi.condition, o.order_date, sum(oi.qty)
        FROM order_items oi JOIN orders o ON o.store = oi.store AND o.order_id = oi.order_id
        WHERE lower(coalesce(o.status, '')) NOT LIKE 'cancel%' AND lower(coalesce(o.status, '')) <> 'purged'
          AND o.order_date IS NOT NULL
        GROUP BY ALL
        """
    ).fetchall()
    return [(s, (t, n, int(c or 0), (cond or "N")[:1]), d, int(q or 0)) for s, t, n, c, cond, d, q in rows]


def _share_model(
    market: dict[Key, tuple[float, float, int]],
    own_units: dict[Key, float],
    candidates: set[Key],
    open_frac: float,
) -> tuple[float, float, list[tuple[float, float]]]:
    """s0 und α aus allen Kandidaten mit Marktverkäufen. Eigene Stück werden auf geöffnete Tage
    hochgerechnet (open_frac = geöffnete/alle Tage)."""
    data = []
    for k in candidates:
        n = market.get(k, (0.0, 0.0, 0))[0]
        if n > 0:
            data.append((own_units.get(k, 0.0) / max(open_frac, 1e-6), n))
    tot_own = sum(y for y, _n in data)
    tot_mkt = sum(n for _y, n in data)
    s0 = tot_own / tot_mkt if tot_mkt else 0.0
    if s0 <= 0:
        return 0.0, 1.0, data
    # Für die Likelihood ganzzahlige Zähler: gerundet.
    alpha = fit_alpha([(round(y), n) for y, n in data], s0)
    return s0, alpha, data


def _rates(
    market: dict[Key, tuple[float, float, int]],
    own_units: dict[Key, float],
    keys: set[Key],
    window: int,
    open_frac: float,
    s0: float,
    alpha: float,
    calib: float,
) -> dict[Key, tuple[float, float]]:
    """Ziel → (Rate Stück/Tag, Anteil)."""
    out = {}
    beta = alpha / s0 if s0 > 0 else 0.0
    for k in keys:
        n = market.get(k, (0.0, 0.0, 0))[0]
        y = own_units.get(k, 0.0) / max(open_frac, 1e-6)
        share = (y + alpha) / (n + beta) if s0 > 0 else 0.0
        out[k] = (calib * (n / window) * share, share)
    return out


# ── Lauf ─────────────────────────────────────────────────────────────────────


def _store_model(
    con: Any, s: Any, day: str, store: str, own: list[tuple[str, Key, date, int]], covered: set[Key],
    lots: list[tuple], pg: dict[Key, tuple[float, float]], prices: dict[Key, tuple] | None = None,
) -> tuple[list[tuple], set[Key], dict[Key, float], dict[str, Any]]:
    """Backtest + Modell + Prognose je Lot für EINEN Shop (eigene Öffnungszeiten, eigener Anteil)."""
    today = date.fromisoformat(day)
    window, horizon, country = s.roi_window_days, s.roi_backtest_days, s.shop_country
    mine = [(k, d, q) for st, k, d, q in own if st == store]
    order_days = sorted({d for _k, d, _q in mine})

    def own_units(start: date, end: date) -> dict[Key, float]:
        acc: dict[Key, float] = {}
        for k, d, q in mine:
            if start <= d < end:
                acc[k] = acc.get(k, 0.0) + q
        return acc

    # Backtest: Modell mit Daten bis T0 = heute − horizon, gegen die echten Verkäufe danach.
    t0 = today - timedelta(days=horizon)
    mk_bt = _market(con, country, (t0 - timedelta(days=window)).isoformat(), t0.isoformat())
    own_bt = own_units(t0 - timedelta(days=window), t0)
    actual = own_units(t0, today)
    frac_bt = open_days(order_days, t0 - timedelta(days=window), t0, s.roi_closed_gap_days) / window
    frac_after = open_days(order_days, t0, today, s.roi_closed_gap_days) / horizon
    # Nur Ziele, die im ganzen Testzeitraum verkäuflich waren: Lot vor T0 eingestellt und heute noch
    # da. Sonst misst der Backtest Sortimentswechsel (ausverkauft / neu eingestellt), nicht das Modell.
    my_lots_all = [lot for lot in lots if lot[0] == store]
    stocked = {
        (t, n, int(c or 0), (cond or "N")[:1])
        for _st, _l, t, n, c, cond, _q, _p, _mc, added, _ls in my_lots_all
        if added is not None and added < t0
    }
    cand_bt = covered & stocked
    s0_bt, alpha_bt, _ = _share_model(mk_bt, own_bt, cand_bt, frac_bt)
    rates_bt = _rates(mk_bt, own_bt, cand_bt, window, frac_bt, s0_bt, alpha_bt, 1.0)
    pred = {k: rates_bt[k][0] * horizon * frac_after for k in cand_bt}
    pred_sum = sum(pred.values())
    act_sum = sum(actual.get(k, 0.0) for k in cand_bt)
    calib = min(4.0, max(0.25, act_sum / pred_sum)) if pred_sum > 0 and act_sum > 0 else 1.0
    abs_err = [abs(actual.get(k, 0.0) - pred[k]) for k in cand_bt]
    hits = sum(1 for k in cand_bt if abs(actual.get(k, 0.0) - pred[k]) <= max(1.0, 0.5 * actual.get(k, 0.0)))
    keys_bt = sorted(cand_bt)
    rank_corr = spearman([pred[k] for k in keys_bt], [actual.get(k, 0.0) for k in keys_bt])

    # Heute: jüngstes Fenster, kalibriert.
    start = today - timedelta(days=window)
    mk = _market(con, country, start.isoformat(), today.isoformat(), per_fetch=True)
    own_now = own_units(start, today)
    frac = open_days(order_days, start, today, s.roi_closed_gap_days) / window
    my_lots = [lot for lot in lots if lot[0] == store]
    lot_keys = {(t, n, int(c or 0), cond[:1]) for _st, _l, t, n, c, cond, *_ in my_lots}
    cand = covered & (set(own_now) | lot_keys)
    s0, alpha, _ = _share_model(mk, own_now, cand, frac)
    rates = _rates(mk, own_now, cand, window, frac, s0, alpha, calib)

    # Rückfall für Ziele ohne Ledger: Affiliate-Stand (6 Monate, weltweit) × Länderanteil.
    world = con.execute("SELECT sum(quantity) FROM sales WHERE date_ordered >= CAST(? AS TIMESTAMP)", [start.isoformat()]).fetchone()[0] or 0
    country_share = sum(v[0] for v in mk.values()) / world if world else 0.0

    fee = s.roi_sell_fee + s.roi_payment_fee
    rows = []
    for st, lot_id, t, n, c, cond, qty, price, my_cost, added, last_sold in my_lots:
        k = (t, n, int(c or 0), cond[:1])
        if k in rates:
            rate, share = rates[k]
            m_units = mk.get(k, (0.0, 0.0, 0))
            src, mkt_day, mkt_price = "ledger", m_units[0] / window, m_units[1] or None
        elif k in pg:
            units6, qty_avg = pg[k]
            mkt_day = units6 * country_share / 183.0
            share = s0
            rate = calib * mkt_day * share
            src, mkt_price = "aggregate", qty_avg or None
        else:
            src, mkt_day, mkt_price, share, rate = "none", 0.0, None, 0.0, 0.0
        rate_open = rate * frac  # Geschlossene Zeiten gehen auch künftig ab.
        q = int(qty or 0)
        u90 = expected_sold(rate_open, 90, q)
        u365 = expected_sold(rate_open, 365, q)
        p = float(price or 0)
        cost = float(my_cost or 0)
        capital = q * cost if cost > 0 else None
        profit = u365 * (p * (1 - fee) - cost) if cost > 0 else None
        days = round(q / rate_open, 1) if rate_open > 0 else None
        pq = (prices or {}).get(k)
        rows.append((
            st, lot_id, t, n, int(c or 0), k[3], q, p, cost or None, added, last_sold,
            src, round(mkt_day, 4), mkt_price, round(p / mkt_price, 3) if mkt_price else None,
            int(own_now.get(k, 0)), round(share, 5), round(rate_open, 5),
            days,
            round(u90, 2), round(u90 * p * (1 - fee), 2), round(u365, 2),
            round(profit, 2) if profit is not None else None,
            round(capital, 2) if capital else None,
            round(profit / capital, 3) if profit is not None and capital else None,
            pq[0] if pq else None, *([round(x, 4) for x in pq[1:]] if pq else [None] * 5),
        ))
    model = {
        "s0": round(s0, 6), "alpha": round(alpha, 4), "calibration": round(calib, 3),
        "open_fraction": round(frac, 3), "country_share_of_world": round(country_share, 4),
        "lots": len(rows),
        "lots_by_source": {src: sum(1 for r in rows if r[11] == src) for src in ("ledger", "aggregate", "none")},
        "backtest": {
            "from": t0.isoformat(), "days": horizon, "targets": len(cand_bt),
            "predicted_units": round(pred_sum, 1), "actual_units": round(act_sum, 1),
            "mae_units": round(sum(abs_err) / len(abs_err), 2) if abs_err else None,
            "hit_rate": round(hits / len(cand_bt), 3) if cand_bt else None,
            "rank_corr": rank_corr,
            "open_fraction_after": round(frac_after, 3), "alpha": round(alpha_bt, 4), "s0": round(s0_bt, 6),
        },
    }
    return rows, lot_keys, {k: v[0] * frac for k, v in rates.items()}, model


def run(ctx: Context, day: str) -> dict[str, Any]:
    from .reports import connect

    s = ctx.settings
    con, have = connect(ctx)
    try:
        if "sales" not in have or "inventory" not in have:
            return {"skipped": "noch kein Ledger oder kein Inventar"}
        covered = _covered(con)
        load_fetched(ctx, con)
        own = _own_sales(con, have)
        lots = con.execute(
            """
            SELECT store, lot_id, item_type, item_no, color_id, coalesce(condition, 'N'), qty, price, my_cost,
                   date_added, date_last_sold
            FROM inventory WHERE stockroom IS NULL AND qty > 0
            """
        ).fetchall()
        pg: dict[Key, tuple[float, float]] = {}
        if "pg" in have:
            for t, n, c, nu, uu, nq, uq in con.execute(
                "SELECT item_type, item_no, color_id, ord_new_units, ord_used_units, ord_new_qty_avg, ord_used_qty_avg FROM pg"
            ).fetchall():
                pg[(t, n, int(c), "N")] = (float(nu or 0), float(nq or 0))
                pg[(t, n, int(c), "U")] = (float(uu or 0), float(uq or 0))
        all_rows: list[tuple] = []
        preds: list[tuple] = []
        stores: dict[str, Any] = {}
        today = date.fromisoformat(day)
        prices = _prices(con, s.shop_country, (today - timedelta(days=s.market_days)).isoformat(), (today + timedelta(days=1)).isoformat())
        for store in sorted({lot[0] for lot in lots}):
            rows, lot_keys, rates, model = _store_model(con, s, day, store, own, covered, lots, pg, prices)
            all_rows.extend(rows)
            preds.extend((store, *k, round(r, 6), day) for k, r in rates.items() if k in lot_keys)
            stores[store] = model
        ctx.lake.write("roi/lots", day, LOTS, all_rows, part="lots")
        ctx.lake.write("roi/predictions", day, PREDICTIONS, preds, part="predictions")
        model = {
            "day": day, "window_days": s.roi_window_days, "country": s.shop_country,
            "ledger_targets": len(covered), "fees": {"sell": s.roi_sell_fee, "payment": s.roi_payment_fee},
            "stores": stores, "computed_at": int(time.time()),
        }
        ctx.state.set("roi:model", model)
        history = (ctx.state.get("roi:history") or [])[-364:]
        ctx.state.set("roi:history", history + [{"day": day, "stores": {
            st: {k: m[k] for k in ("s0", "alpha", "calibration")} | {"bt": m["backtest"]} for st, m in stores.items()
        }}])
        return {"stores": {st: {"lots": m["lots"], "calibration": m["calibration"], "hit_rate": m["backtest"]["hit_rate"],
                                "rank_corr": m["backtest"]["rank_corr"]} for st, m in stores.items()}}
    finally:
        con.close()

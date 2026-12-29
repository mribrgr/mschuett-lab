"""Werkzeuge: je Frage eine Tabelle aus den Live-Daten, mit verstellbaren Vorgaben.

Nichts ist hier fest verdrahtet, was die Daten selbst sagen können: Preisbänder sind die
Quartile tatsächlich gezahlter Preise, Bestseller sind die Teile, die den eingestellten Anteil
eures Umsatzes machen, Shops und Zustände kommen aus Einstellungen und Daten. Wo eine Schwelle
eine Geschäftsentscheidung ist (ab wann ist ein Lot langsam?), steht ihre Vorgabe in den
Einstellungen und ist auf der Seite verstellbar.

Jedes Werkzeug: `spec()` (Titel, Frage, Bedienelemente mit Vorgaben) für /api/tools und die
Seite; `run(ctx, name, params)` liefert {columns, rows, total, summary, note, basis}. Teure
Grundlagen (Ledger-Scans) sind 10 Minuten zwischengespeichert, Filter und Sortierung nicht.
"""

from __future__ import annotations

import html
import json
import math
import re
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from . import haendler, relations, roi, sellers, sets, snapshots
from .context import Context
from .reports import IMG, NOT_CANCELLED, _market_conditions, connect

CACHE_TTL = 600
_cache: dict[str, tuple[float, str, Any]] = {}
_lock = threading.Lock()


def _cached(key: list[Any], fn: Callable[[], Any], version: list[Any] | None = None) -> Any:
    """Ein Eintrag je `key`; ein anderer Datenstand (`version`) ersetzt ihn. Vor dem Rechnen fliegt raus,
    was nie mehr ausgeliefert wird — sonst hielte jeder Stand ~330 MB fest, bis zum OOM (2026-12-22)."""
    k, v = json.dumps(key, default=str), json.dumps(version, default=str)
    with _lock:
        hit = _cache.get(k)
        if hit and hit[1] == v and time.time() - hit[0] < CACHE_TTL:
            return hit[2]
        for old in [o for o, e in _cache.items() if o == k or time.time() - e[0] >= CACHE_TTL]:
            del _cache[old]
        hit = None  # hielte den alten Stand sonst während des Rechnens fest
    value = fn()
    with _lock:
        if len(_cache) > 64:
            _cache.clear()
        _cache[k] = (time.time(), v, value)
    return value


def _version(ctx: Context) -> list[Any]:
    """Was sich ändert, wenn neue Daten da sind (plus TTL für den 30-Minuten-Shop-Abgleich)."""
    return [ctx.settings.data_dir] + [
        ctx.state.get(k) for k in ("snapshot:shop", "snapshot:sales", "snapshot:priceguide", "snapshot:catalog", "sets:version")
    ] + [ctx.lake.latest("roi/lots"), (ctx.state.get("roi:model") or {}).get("computed_at")]


# ── Bausteine ────────────────────────────────────────────────────────────────


def _int(v: Any, default: int, lo: int = 1, hi: int = 3650) -> int:
    try:
        return max(lo, min(hi, int(float(v))))
    except (TypeError, ValueError):
        return default


def _float(v: Any, default: float, lo: float = 0.0, hi: float = 1.0) -> float:
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return default


def _money(ctx: Context, v: float) -> str:
    """Betrag im deutschen Format mit dem Währungszeichen der eingestellten Währung."""
    sym = {"EUR": "€", "USD": "$", "GBP": "£"}.get(ctx.settings.currency, ctx.settings.currency)
    return f"{v:,.2f}".replace(",", " ").replace(".", ",").replace(" ", ".") + f" {sym}"


def _count(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def quantile(values: list[float], q: float) -> float | None:
    """Empirisches Quantil (lineare Interpolation), None ohne Werte."""
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    pos = (len(v) - 1) * q
    lo = int(pos)
    return v[lo] + (v[min(lo + 1, len(v) - 1)] - v[lo]) * (pos - lo)


def _auto(p: dict[str, str], key: str, derived: float | None, fallback: float, auto: dict[str, Any],
          lo: float = 1, hi: float = 10**7, digits: int = 0) -> float:
    """Wert eines Schwellen-Feldes: von Hand gesetzt, sonst aus den Daten abgeleitet (in `auto`
    für die Seite vermerkt, die ihn als Platzhalter zeigt)."""
    if p.get(key) not in (None, ""):
        given = _number(p[key])
        return fallback if given is None else max(lo, min(hi, given))
    if derived is None:
        return fallback
    value = max(lo, round(derived, digits) if digits else round(derived))
    auto[key] = value
    return value


def round_price(v: float) -> float:
    """BrickLink-übliche Stellen: unter 1 auf 0,001, sonst auf 0,01."""
    return round(v, 3) if v < 1 else round(v, 2)


def _names(have: dict[str, str], alias: str) -> tuple[str, str, str]:
    """(Name-Ausdruck, Farb-Ausdruck, Joins) — Katalognamen, wenn vorhanden."""
    joins = ""
    name = "NULL"
    color = f"CAST({alias}.color_id AS VARCHAR)"
    if "items" in have:
        joins += f" LEFT JOIN items i ON i.item_type = {alias}.item_type AND i.item_no = {alias}.item_no"
        name = "i.name"
    if "colors" in have:
        joins += f" LEFT JOIN colors c ON c.color_id = {alias}.color_id"
        color = f"coalesce(c.name, CAST({alias}.color_id AS VARCHAR))"
    return name, color, joins


def _dicts(cur: Any) -> list[dict[str, Any]]:
    cols = [d[0] for d in cur.description]
    out = []
    for row in cur.fetchall():
        r = dict(zip(cols, row))
        if isinstance(r.get("name"), str):
            r["name"] = html.unescape(r["name"])  # BrickLink-Namen kommen teils mit Entities
        out.append(r)
    return out


def _market(ctx: Context, con: Any, days: int, name: str = "m") -> None:
    """Temp-Tabelle `name` je Ziel (Händler aus dem Shop-Land): Verkäufe, Stück/Tag, Umsatz/Tag,
    Preisquantile und Trend. Das Fenster endet je Ziel am Tag seines letzten Ledger-Abrufs — was
    danach verkauft wurde, kennt der Ledger noch nicht, und ein festes Fenster bis heute würde
    früh abgefragte Teile schwächer aussehen lassen. Trend = Stück/Tag im letzten Drittel des
    Fensters gegen die zwei Drittel davor."""
    roi.load_fetched(ctx, con)
    recent = max(1, days // 3)
    con.execute(
        f"""
        CREATE OR REPLACE TEMP TABLE {name} AS
        WITH l AS (
            SELECT s.item_type, s.item_no, s.color_id, s.cond, s.quantity, s.unit_price, s.date_ordered, f.day + 1 AS stop
            FROM sales s JOIN fetched f USING (item_type, item_no, color_id, cond)
            WHERE s.seller_country = ? AND s.date_ordered >= CAST(f.day + 1 - ? AS TIMESTAMP)
              AND s.date_ordered < CAST(f.day + 1 AS TIMESTAMP)),
        a AS (
            SELECT item_type, item_no, color_id, cond, count(*) AS sales, sum(quantity) AS units,
                   sum(quantity) / {days}.0 AS units_day, sum(quantity * unit_price) / {days}.0 AS revenue_day,
                   quantile_cont(unit_price, [0.25, 0.4, 0.5, 0.6, 0.75]) AS q,
                   coalesce(sum(quantity) FILTER (WHERE date_ordered >= CAST(stop - {recent} AS TIMESTAMP)), 0) AS units_recent
            FROM l GROUP BY ALL)
        -- Trend nur, wo beide Teile des Fensters Verkäufe haben; sonst ist das Verhältnis Rauschen.
        SELECT *, CASE WHEN units_recent > 0 AND units > units_recent
                       THEN round((units_recent / {recent}.0) / ((units - units_recent) / {days - recent}.0), 2) END AS trend
        FROM a
        """,
        [ctx.settings.shop_country, days],
    )


def coverage(ctx: Context) -> dict[str, Any]:
    """Wie viel des Marktes der Ledger schon kennt: Anteil am Verkaufswert (Price Guide, sechs
    Monate, beide Zustände), dessen Ziele mindestens einmal abgefragt sind."""

    def compute() -> dict[str, Any]:
        con, have = connect(ctx)
        try:
            if "pg" not in have:
                return {}
            roi.load_fetched(ctx, con)
            total, done, n_total, n_done = con.execute(
                """
                WITH v AS (
                    SELECT item_type, item_no, color_id, 'N' AS cond, coalesce(ord_new_units * ord_new_qty_avg, 0) AS value FROM pg
                    UNION ALL
                    SELECT item_type, item_no, color_id, 'U', coalesce(ord_used_units * ord_used_qty_avg, 0) FROM pg)
                SELECT sum(v.value), sum(v.value) FILTER (WHERE f.day IS NOT NULL),
                       count(*) FILTER (WHERE v.value > 0), count(*) FILTER (WHERE v.value > 0 AND f.day IS NOT NULL)
                FROM v LEFT JOIN fetched f USING (item_type, item_no, color_id, cond)
                """
            ).fetchone()
            oldest = con.execute("SELECT min(day), max(day) FROM fetched").fetchone()
        finally:
            con.close()
        return {
            "value_pct": round(100 * (done or 0) / total, 1) if total else None,
            "targets": n_total, "targets_done": n_done,
            "fetched_from": oldest[0].isoformat() if oldest[0] else None,
            "fetched_to": oldest[1].isoformat() if oldest[1] else None,
        }

    return _cached(["coverage"], compute, _version(ctx))


def _basis(ctx: Context, days: int) -> str:
    cov = coverage(ctx)
    pct = cov.get("value_pct")
    part = f"Ledger kennt {str(pct).replace('.', ',')} % des Marktumsatzes · " if pct is not None else ""
    return (f"{part}Händler aus {ctx.settings.shop_country}, je Teil die {days} Tage bis zu seinem letzten Abruf"
            + (f" ({cov['fetched_from']} bis {cov['fetched_to']})" if cov.get("fetched_from") else ""))


COND = [["", "neu und gebraucht"], ["N", "neu"], ["U", "gebraucht"]]


def _types(ctx: Context) -> list[list[str]]:
    """Item-Typen mit BrickLinks eigenen Namen aus dem Katalog (Stand des letzten Abrufs)."""

    def load() -> list[list[str]]:
        day = ctx.lake.latest("catalog/item_types")
        if not day:
            return []
        con = ctx.lake.con()
        try:
            return [[t, n] for t, n in con.execute(
                f"SELECT item_type, any_value(name) FROM read_parquet('{ctx.lake.glob('catalog/item_types', day)}') "
                "WHERE item_type <> 'U' GROUP BY 1 ORDER BY 1").fetchall()]
        finally:
            con.close()

    return [["", "alle Typen"]] + _cached(["types"], load, [ctx.settings.data_dir, ctx.lake.latest("catalog/item_types")])


def _days_control(ctx: Context, default: int | None = None) -> dict[str, Any]:
    return {"key": "days", "label": "Zeitraum (Tage)", "kind": "number", "default": default or ctx.settings.market_days, "min": 14, "max": 365}


def _col(key: str, label: str, kind: str = "num", sort: bool = True, filter: bool = True,  # noqa: A002
         facet: bool | None = None, options: list[str] | None = None) -> dict[str, Any]:
    """Eine Spalte einer Liste. Filter (Spaltenfilter) und Facetten (Schnellauswahl mit Anzahl) kommen
    automatisch mit: jede Text-Spalte mit wenigen, sich wiederholenden Werten wird zur Facette — keine
    Liste muss das selbst anmelden. `facet=False` schaltet ab, `options` legt Werte und Reihenfolge fest.
    Arten: num int money pct factor trend days | text status | item range | link shop."""
    col = {"key": key, "label": label, "kind": kind, "sort": sort, "filter": filter and kind != "range"}
    if facet is not None:
        col["facet"] = facet
    if options:
        col["options"] = options
    return col


# ── Lager & Preise ───────────────────────────────────────────────────────────


def _lager_spec(ctx: Context) -> dict[str, Any]:
    return {
        "title": "Lager & Preise",
        "question": "Welche Lots sollten einen anderen Preis bekommen, und was liegt nur herum?",
        "shop": True,
        "controls": [
            {"key": "view", "label": "Ansicht", "kind": "segments", "default": "runter",
             "options": [["runter", "Preis senken"], ["rauf", "Preis erhöhen"], ["hueter", "Ladenhüter"]]},
            {"key": "cond", "label": "Zustand", "kind": "select", "default": "", "options": COND},
            # Leer = aus euren Lots abgeleitet (Quartile der Verkaufschance), siehe _lager.
            {"key": "chance_slow", "label": "Verkaufschance 12 M unter (%)", "kind": "number", "default": None, "min": 0, "views": ["runter"]},
            {"key": "chance_fast", "label": "Verkaufschance 12 M ab (%)", "kind": "number", "default": None, "min": 0, "views": ["rauf"]},
            {"key": "chance_dead", "label": "Verkaufschance 12 M unter (%)", "kind": "number", "default": None, "min": 0, "views": ["hueter"]},
            {"key": "q", "label": "Suche", "kind": "search", "default": "", "placeholder": "Nr., Name oder Farbe"},
        ],
    }


def _lager_load(ctx: Context) -> dict[str, Any]:
    day = ctx.lake.latest("roi/lots")
    if not day:
        return {"rows": [], "day": None}
    con, have = connect(ctx)
    try:
        path = ctx.lake.glob("roi/lots", day)
        present = {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{path}')").fetchall()}
        want = ["store", "lot_id", "item_type", "item_no", "color_id", "cond", "qty", "price", "my_cost", "market_source",
                "rate_day", "units_90d", "units_365d", "mkt_sales", "mkt_p25", "mkt_p40", "mkt_p50", "mkt_p60", "mkt_p75"]
        cols = ", ".join(f"l.{c}" if c in present else f"NULL AS {c}" for c in want)
        name, color, joins = _names(have, "l")
        rows = _dicts(con.execute(
            f"SELECT {cols}, {name} AS name, {color} AS color, {IMG.format(t='l')} AS img "
            f"FROM read_parquet('{path}') l {joins}"
        ))
    finally:
        con.close()
    for r in rows:
        # Verkaufschance: Wahrscheinlichkeit, in 12 Monaten mindestens ein Stück zu verkaufen
        # (Poisson mit der Prognose-Rate). Lesbarer als „Tage bis leer“, das bei Langsamdrehern in die
        # Hunderttausende geht, und unabhängig von der Lotgröße.
        rate = r.get("rate_day")
        r["chance"] = round(100 * (1 - math.exp(-rate * 365)), 1) if rate is not None else None
    return {"rows": rows, "day": day}


def _lager(ctx: Context, p: dict[str, str]) -> dict[str, Any]:
    s = ctx.settings
    data = _cached(["lager"], lambda: _lager_load(ctx), _version(ctx))
    view = p.get("view") or "runter"
    labels = {st.slug: st.label for st in s.bl.stores}
    fee = s.roi_sell_fee + s.roi_payment_fee
    store = p.get("store") or ""
    rows = [r for r in data["rows"] if not store or r["store"] == store]
    # Schwellen relativ zum (gewählten) Lager, nach Verkaufschance in 12 Monaten der Lots mit
    # Marktdaten: Preis erhöhen nur im chancenreichsten Viertel, senken unterhalb der Hälfte,
    # Ladenhüter = chancenärmstes Viertel. Mit den Daten wandern die Grenzen mit.
    chances = [r["chance"] for r in rows if r.get("market_source") == "ledger" and r.get("chance") is not None]
    auto: dict[str, Any] = {}
    fast = _auto(p, "chance_fast", quantile(chances, 0.75), 100, auto, lo=0, hi=100, digits=1)
    slow = _auto(p, "chance_slow", quantile(chances, 0.5), 0, auto, lo=0, hi=100, digits=1)
    dead = _auto(p, "chance_dead", quantile(chances, 0.25), 0, auto, lo=0, hi=100, digits=1)
    any_chance = "chance_slow" not in auto and slow >= 100  # von Hand 100 % = ohne Grenze
    out = []
    for r in rows:
        price, c = r.get("price") or 0, r.get("chance")
        priced = (r.get("mkt_sales") or 0) >= s.price_min_sales and r.get("mkt_p50") is not None and price > 0
        row = {**r, "shop": labels.get(r["store"], r["store"]), "value": round((r.get("qty") or 0) * price, 2), "suggest": None, "impact": None}
        if view == "runter":
            # Über dem oberen Quartil dessen, was Käufer tatsächlich zahlen, und wenig Aussicht auf Verkauf.
            if priced and price > r["mkt_p75"] and (c is None or c < slow or any_chance):
                row["suggest"] = round_price(r["mkt_p60"])
                out.append(row)
        elif view == "rauf":
            # Unter dem unteren Quartil, und das Lot verkauft sich ohnehin gut.
            if priced and price < r["mkt_p25"] and c is not None and c >= fast:
                new = round_price(max(r["mkt_p40"], price))
                if new > price:
                    row["suggest"] = new
                    row["impact"] = round((new - price) * (r.get("units_90d") or 0) * (1 - fee), 2)
                    out.append(row)
        elif r.get("market_source") == "ledger" and (c is None or c < dead):
            out.append(row)
    pct = lambda v: f"{v:.1f}".replace(".", ",").replace(",0", "")  # noqa: E731
    chance_col = _col("chance", "Verkaufschance 12 M", "pct")
    expect_col = _col("units_365d", "erwartet verkauft 12 M", "num")
    if view == "rauf":
        columns = [_col("item", "Teil", "item", False), _col("qty", "Menge", "int"), _col("price", "Euer Preis", "money"),
                   _col("range", "Gezahlte Preise", "range", False), _col("suggest", "Vorschlag", "money"),
                   chance_col, _col("impact", "Mehrerlös 90 T", "money"), _col("mkt_sales", "Verkäufe Markt", "int")]
        summary = lambda rows: [{"label": "Lots mit Spielraum nach oben", "value": len(rows), "kind": "int",  # noqa: E731
                    "detail": f"unter dem unteren Quartil gezahlter Preise, Verkaufschance 12 M ab {pct(fast)} %"},
                   {"label": "Mehrerlös in 90 Tagen", "value": round(sum(r["impact"] for r in rows), 2), "kind": "money",
                    "detail": f"auf die erwarteten Verkäufe, nach {pct(100 * fee)} % Gebühren"}]
        sort = "impact"
    elif view == "runter":
        columns = [_col("item", "Teil", "item", False), _col("qty", "Menge", "int"), _col("price", "Euer Preis", "money"),
                   _col("value", "Lagerwert", "money"), _col("range", "Gezahlte Preise", "range", False),
                   _col("suggest", "Vorschlag", "money"), chance_col, _col("mkt_sales", "Verkäufe Markt", "int")]
        summary = lambda rows: [{"label": "Lots über dem Markt und langsam", "value": len(rows), "kind": "int",  # noqa: E731
                    "detail": f"über dem oberen Quartil gezahlter Preise, Verkaufschance 12 M unter {pct(slow)} %"},
                   {"label": "Lagerwert darin", "value": round(sum(r["value"] for r in rows), 2), "kind": "money"}]
        sort = "value"
    else:
        columns = [_col("item", "Teil", "item", False), _col("qty", "Menge", "int"), _col("price", "Euer Preis", "money"),
                   _col("value", "Lagerwert", "money"), _col("mkt_p50", "Markt-Median", "money"),
                   chance_col, expect_col, _col("mkt_sales", "Verkäufe Markt", "int")]
        summary = lambda rows: [{"label": "Ladenhüter", "value": len(rows), "kind": "int",  # noqa: E731
                    "detail": f"Verkaufschance in 12 Monaten unter {pct(dead)} % oder keine Nachfrage"},
                   {"label": "gebundener Lagerwert", "value": round(sum(r["value"] for r in rows), 2), "kind": "money"}]
        sort = "value"
    model = (ctx.state.get("roi:model") or {}).get("stores") or {}
    quality = " · ".join(
        f"{labels.get(st, st)}: Rangkorrelation {str((m.get('backtest') or {}).get('rank_corr')).replace('.', ',')}, "
        f"Kalibrierung {str(m.get('calibration')).replace('.', ',')}"
        for st, m in model.items() if not store or st == store
    )
    return {
        "rows": out, "columns": columns, "summary": summary, "sort": sort, "auto": auto,
        "note": ("Verkaufschance 12 M: Wahrscheinlichkeit, in den nächsten 12 Monaten mindestens ein Stück des Lots zu verkaufen "
                 "(Prognose aus Markt × eurem Anteil). Schwellen ohne Eingabe kommen aus eurem Lager: erhöhen ab dem "
                 "chancenreichsten Viertel, senken unterhalb der Hälfte, Ladenhüter = chancenärmstes Viertel. Gezahlte Preise: "
                 "Band = mittlere Hälfte (unteres bis oberes Quartil), Strich = Median, Punkt = euer Preis, Ring = Vorschlag "
                 f"(senken → 60. Perzentil, erhöhen → 40. Perzentil), ab {s.price_min_sales} Verkäufen im Fenster."
                 + (f" Backtest {quality}." if quality else "")),
        "basis": _basis(ctx, s.market_days) + f" · Prognose vom {data.get('day') or '–'}",
        "filters": {"cond": "cond"},
    }


# ── Nachkaufen ───────────────────────────────────────────────────────────────


def _nachkaufen_spec(ctx: Context) -> dict[str, Any]:
    s = ctx.settings
    return {
        "title": "Nachkaufen",
        "shop": True,
        "question": "Was verkaufen Händler aus eurem Land oft, das ihr nicht habt oder das euch bald ausgeht?",
        "controls": [
            {"key": "view", "label": "Ansicht", "kind": "segments", "default": "fehlt",
             "options": [["fehlt", "Nicht im Lager"], ["knapp", "Geht bald aus"], ["alle", "Ganzer Markt"]]},
            {"key": "type", "label": "Typ", "kind": "select", "default": "", "options": _types(ctx)},
            {"key": "cond", "label": "Zustand", "kind": "select", "default": "", "options": COND},
            _days_control(ctx),
            # Leer = Median der Verkäufe je Teil im Zeitraum (häufiger verkauft als die Hälfte des Marktes).
            {"key": "min_sales", "label": "mind. Verkäufe", "kind": "number", "default": None, "min": 1, "views": ["fehlt"]},
            {"key": "reorder_days", "label": "reicht kürzer als (Tage)", "kind": "number", "default": s.reorder_days, "min": 7, "max": 365, "views": ["knapp"]},
            {"key": "q", "label": "Suche", "kind": "search", "default": "", "placeholder": "Nr., Name oder Farbe"},
        ],
    }


def _nachkaufen_market(ctx: Context, days: int) -> list[dict[str, Any]]:
    """Marktzeilen, für alle Shops dieselben: einmal im Speicher (96 MB), nicht je Shop."""
    con, have = connect(ctx)
    try:
        if "sales" not in have:
            return []
        _market(ctx, con, days)
        name, color, joins = _names(have, "m")
        supply = ("CASE WHEN m.cond = 'N' THEN g.inv_new_lots ELSE g.inv_used_lots END" if "pg" in have else "NULL")
        pg = "LEFT JOIN pg g ON g.item_type = m.item_type AND g.item_no = m.item_no AND g.color_id = m.color_id" if "pg" in have else ""
        return _dicts(con.execute(
            f"""
            SELECT m.item_type, m.item_no, m.color_id, m.cond, {name} AS name, {color} AS color, {IMG.format(t='m')} AS img,
                   m.sales, round(m.units_day * 30, 1) AS units_month, round(m.revenue_day * 30, 2) AS revenue_month,
                   round(m.q[3], 4) AS price, m.trend, {supply} AS supply_lots
            FROM m {pg} {joins}
            """
        ))
    finally:
        con.close()


def _nachkaufen_own(ctx: Context, store: str) -> dict[tuple[Any, ...], tuple[int, float | None]]:
    """(Typ, Nr., Farbe, Zustand) → (Bestand, reicht noch Tage) des Shops, "" = alle zusammen."""
    con, have = connect(ctx)
    try:
        if "inventory" not in have:
            return {}
        mine = f"AND store = '{store}'" if store else ""  # store ist gegen die Einstellungen geprüft (run)
        day = ctx.lake.latest("roi/lots")
        # Rate je Shop und Ziel steht an jedem Lot des Ziels: erst je Shop eine, dann über die Shops summieren.
        rate = (f"SELECT item_type, item_no, color_id, cond, sum(r) AS own_rate FROM (SELECT store, item_type, item_no, color_id, cond, "
                f"max(rate_day) AS r FROM read_parquet('{ctx.lake.glob('roi/lots', day)}') WHERE true {mine} GROUP BY ALL) GROUP BY ALL"
                if day else "SELECT NULL::VARCHAR AS item_type, NULL::VARCHAR AS item_no, NULL::INTEGER AS color_id, NULL::VARCHAR AS cond, "
                "NULL::DOUBLE AS own_rate WHERE false")
        return {(t, no, c, cond): (qty, left) for t, no, c, cond, qty, left in con.execute(
            f"""
            WITH own AS (SELECT item_type, item_no, color_id, coalesce(condition, 'N') AS cond, sum(qty) AS own_qty FROM inventory
                         WHERE stockroom IS NULL AND qty > 0 {mine} GROUP BY ALL), rate AS ({rate})
            SELECT item_type, item_no, color_id, cond, own_qty, CASE WHEN own_rate > 0 THEN round(own_qty / own_rate) END
            FROM own LEFT JOIN rate USING (item_type, item_no, color_id, cond)
            """
        ).fetchall()}
    finally:
        con.close()


def _nachkaufen(ctx: Context, p: dict[str, str]) -> dict[str, Any]:
    s = ctx.settings
    days = _int(p.get("days"), s.market_days, 14, 365)
    store = p.get("store") or ""
    rows = _cached(["nachkaufen", days], lambda: _nachkaufen_market(ctx, days), _version(ctx))
    own = _cached(["nachkaufen-bestand", store], lambda: _nachkaufen_own(ctx, store), _version(ctx))

    def pick(keep: Callable[[dict[str, Any], int, float | None], bool]) -> list[dict[str, Any]]:
        out = []
        for r in rows:
            qty, left = own.get((r["item_type"], r["item_no"], r["color_id"], r["cond"]), (0, None))
            if keep(r, qty, left):
                out.append({**r, "own_qty": qty, "days_left": left})
        return out

    view = p.get("view") or "fehlt"
    auto: dict[str, Any] = {}
    if view == "knapp":
        horizon = _int(p.get("reorder_days"), s.reorder_days)
        out = pick(lambda _r, qty, left: qty > 0 and left is not None and left <= horizon)
        label = f"reicht kürzer als {horizon} Tage"
    elif view == "alle":
        out = pick(lambda _r, _qty, _left: True)
        label = "Teile mit Verkäufen im Zeitraum"
    else:
        need = int(_auto(p, "min_sales", quantile([r["sales"] for r in rows], 0.5), s.price_min_sales, auto))
        out = pick(lambda r, qty, _left: qty == 0 and r["sales"] >= need)
        label = f"nicht im Lager, mind. {need} Verkäufe" + (" (Median des Marktes)" if "min_sales" in auto else "")
    columns = [_col("item", "Teil", "item", False), _col("revenue_month", f"Umsatz {s.shop_country} / Monat", "money"),
               _col("units_month", "Stück / Monat", "num"), _col("price", "Median-Preis", "money"), _col("sales", "Verkäufe", "int"),
               _col("trend", "Trend", "trend"), _col("supply_lots", "Angebot (Lots weltweit)", "int")]
    if view == "knapp":
        columns[1:1] = [_col("own_qty", "Euer Bestand", "int"), _col("days_left", "reicht noch (Tage)", "days")]
    elif view == "alle":
        columns.append(_col("own_qty", "Euer Bestand", "int"))
    return {
        "rows": out, "columns": columns, "sort": "revenue_month", "auto": auto,
        "summary": lambda rows: [{"label": label, "value": len(rows), "kind": "int"},
                                 {"label": f"Umsatz der Händler aus {s.shop_country} damit / Monat",
                                  "value": round(sum(r["revenue_month"] or 0 for r in rows), 2), "kind": "money"}],
        "note": "Trend: Stück pro Tag im letzten Drittel des Zeitraums gegen die zwei Drittel davor (1 = gleich, 2 = doppelt so viel). "
                "Angebot: Lots im Verkauf weltweit laut Price Guide (heute). „Reicht noch“: euer Bestand ÷ erwartete Verkäufe pro Tag.",
        "basis": _basis(ctx, days),
        "filters": {"cond": "cond", "type": "item_type"},
    }


# ── Warenkorb-Ergänzungen ────────────────────────────────────────────────────


def _crossselling_spec(ctx: Context) -> dict[str, Any]:
    return {
        "title": "Cross-Selling",
        "shop": True,
        "question": "Was solltet ihr zukaufen, damit Käufer mehr ihrer Wanted List bei euch finden?",
        "controls": [
            {"key": "view", "label": "Ansicht", "kind": "segments", "default": "kaufen",
             "options": [["kaufen", "Kaufempfehlungen"], ["beziehungen", "Beziehungen eures Lagers"]]},
            {"key": "type", "label": "Typ", "kind": "select", "default": "", "options": _types(ctx)},
            {"key": "q", "label": "Suche", "kind": "search", "default": "", "placeholder": "Nr., Name oder Farbe"},
        ],
    }


def _rel_version(ctx: Context) -> list[Any]:
    return [ctx.settings.data_dir, ctx.state.get("relations:version"), ctx.state.get("snapshot:shop"), ctx.lake.latest("priceguide")]


def _pct_rank(values: list[float]) -> list[float]:
    """Perzentilrang 0…1 (gleiche Werte gleicher Rang) — macht unterschiedliche Größen vergleichbar."""
    order = sorted(values)
    n = len(order)
    if n < 2:
        return [1.0 for _ in values]
    import bisect
    return [bisect.bisect_left(order, v) / (n - 1) for v in values]


def _crossselling_load(ctx: Context, store: str) -> dict[str, Any]:
    day = ctx.lake.latest(relations.CANDIDATES)
    if not day:
        return {"rows": [], "day": None}
    con, have = connect(ctx)
    try:
        name, color, joins = _names(have, "x")
        pgj = ("LEFT JOIN pg ON pg.item_type = x.item_type AND pg.item_no = x.item_no AND pg.color_id = x.color_id" if "pg" in have else "")
        comp = "coalesce(pg.inv_new_lots, 0) + coalesce(pg.inv_used_lots, 0)" if "pg" in have else "NULL"
        price = "coalesce(pg.ord_used_qty_avg, pg.ord_new_qty_avg)" if "pg" in have else "NULL"
        rows = _dicts(con.execute(
            f"""SELECT x.item_type, x.item_no, x.color_id, {name} AS name, {color} AS color, {IMG.format(t='x')} AS img,
                       x.gain, x.near, x.ppr, x.baskets, x.orders_month, x.via, x.qty_order, {comp} AS competition, {price} AS price
                FROM read_parquet('{ctx.lake.glob(relations.CANDIDATES, day)}') x {joins} {pgj}
                WHERE x.store = ?""", [store]))
    finally:
        con.close()
    # Chance: Perzentile kombiniert — erschlossener Warenkorb zählt am meisten, dann Graph-Nähe und
    # Nachfrage, wenig Konkurrenz gibt einen Bonus. Transparent: jede Größe steht als eigene Spalte da.
    g, pr, d = (_pct_rank([r[k] or 0 for r in rows]) for k in ("gain", "ppr", "orders_month"))
    c = _pct_rank([-(r["competition"] or 0) for r in rows])
    pp = _pct_rank([r["ppr"] or 0 for r in rows])
    for i, r in enumerate(rows):
        r["score"] = round(100 * (0.4 * g[i] + 0.25 * pr[i] + 0.25 * d[i] + 0.1 * c[i]))
        r["graph"] = round(100 * pp[i])
        r["typ"] = TYPES.get(r["item_type"], r["item_type"])
        r["map"], r["map_url"] = "Map", f"/map?type={r['item_type']}&no={r['item_no']}&color={r['color_id']}"
        # Menge: genug für 3 typische Bestellungen (Median-Stückzahl je Bestellung × 3). Bewusst nicht die
        # Marktnachfrage — die verteilt sich auf alle Stores; es geht darum, Wanted Lists bedienen zu können.
        r["suggest_qty"] = max(1, math.ceil((r.get("qty_order") or 1) * 3))
    return {"rows": rows, "day": day}


def _beziehungen_load(ctx: Context, store: str) -> list[dict[str, Any]]:
    day = ctx.lake.latest(relations.EDGES)
    if not day:
        return []
    con, have = connect(ctx)
    try:
        if "inventory" not in have:
            return []
        where = "AND store = ?" if store else ""
        con.execute(f"""CREATE TEMP TABLE own AS SELECT DISTINCT item_type, item_no, color_id FROM inventory WHERE qty > 0 {where}""",
                    [store] if store else [])
        name, color, joins = _names(have, "x")
        dn = "di.name" if "items" in have else "NULL"
        dj = "LEFT JOIN items di ON di.item_type = x.dst_type AND di.item_no = x.dst_no" if "items" in have else ""
        dc = "coalesce(dc.name, CAST(x.dst_color AS VARCHAR))" if "colors" in have else "CAST(x.dst_color AS VARCHAR)"
        dcj = "LEFT JOIN colors dc ON dc.color_id = x.dst_color" if "colors" in have else ""
        return _dicts(con.execute(
            f"""SELECT x.item_type, x.item_no, x.color_id, {name} AS name, {color} AS color, {IMG.format(t='x')} AS img,
                       x.dst_type, x.dst_no, x.dst_color, {dn} AS dst_name, {dc} AS dst_colorname, x.n, x.lift, x.npmi,
                       CASE WHEN o.item_no IS NULL THEN 'nein' ELSE 'ja' END AS own
                FROM (SELECT e.src_type AS item_type, e.src_no AS item_no, e.src_color AS color_id, e.*
                      FROM read_parquet('{ctx.lake.glob(relations.EDGES, day)}') e
                      SEMI JOIN own ON own.item_type = e.src_type AND own.item_no = e.src_no AND own.color_id = e.src_color) x
                LEFT JOIN own o ON o.item_type = x.dst_type AND o.item_no = x.dst_no AND o.color_id = x.dst_color
                {joins} {dj} {dcj}"""))
    finally:
        con.close()


def _crossselling(ctx: Context, p: dict[str, str]) -> dict[str, Any]:
    store = p.get("store") or ""
    basis = "Beziehungsgraph aus dem Ledger (letzte {} Tage, täglich neu)".format(ctx.settings.relations_days)
    if (p.get("view") or "kaufen") == "beziehungen":
        rows = _cached(["beziehungen", store], lambda: _beziehungen_load(ctx, store), _rel_version(ctx))
        for r in rows:
            r["partner"] = (f"{r['dst_no']}" + (f" · {html.unescape(r['dst_name'])}" if r.get("dst_name") else "")
                            + (f" ({r['dst_colorname']})" if r["dst_color"] else ""))
            r["partner_url"] = f"/w/teil?type={r['dst_type']}&no={r['dst_no']}&color={r['dst_color']}"
            r["staerke"] = round(100 * (r["npmi"] or 0))
            r["gewicht"] = round((r["npmi"] or 0) * math.log(1 + (r["n"] or 0)), 2)  # stark UND belegt (wie im Graphen)
        return {
            "rows": rows, "sort": "gewicht",
            "columns": [_col("item", "Euer Teil", "item", False), _col("partner", "wird gekauft mit", "link", facet=False),
                        _col("gewicht", "Gewicht", "num"), _col("n", "gemeinsame Bestellungen", "int"), _col("lift", "Lift", "factor"),
                        _col("staerke", "Stärke (NPMI)", "pct"), _col("own", "habt ihr", "text")],
            "summary": lambda rs: [
                {"label": "Beziehungen eures Lagers", "value": len(rs), "kind": "int"},
                {"label": "davon nicht im Lager", "value": sum(1 for r in rs if r["own"] == "nein"), "kind": "int",
                 "detail": "Kandidaten — sie stehen bei den Kaufempfehlungen"},
            ],
            "note": "Je Teil eures Lagers seine stärksten Partner: in wie vielen Bestellungen beide stecken, Lift (wie viel häufiger "
                    "als zufällig), Stärke (NPMI, 0–100 %, unabhängig davon, wie populär die Teile sind) und Gewicht = Stärke × "
                    "ln(1 + gemeinsame Bestellungen) — stark UND oft belegt; danach ist sortiert. Ein Klick auf den Partner "
                    "führt zu seiner Teilseite — von dort weiter durch den Graphen.",
            "basis": basis, "filters": {"type": "item_type"},
        }
    data = _cached(["crossselling", store], lambda: _crossselling_load(ctx, store), _rel_version(ctx))
    return {
        "rows": data["rows"], "sort": "score",
        "columns": [_col("item", "Teil", "item", False), _col("typ", "Typ", "text"), _col("score", "Chance", "int"),
                    _col("gain", "Warenkorb +", "num"), _col("near", "fast komplette Bestellungen", "int"),
                    _col("graph", "Graph-Nähe", "pct"), _col("orders_month", "Bestellungen / Monat", "num"),
                    _col("competition", "Lots im Angebot", "int"), _col("price", "Ø Preis (Price Guide)", "money"),
                    _col("suggest_qty", "Menge (3 Bestellungen)", "int"), _col("via", "passt zu eurem", "text", False, facet=False),
                    _col("map", "", "link", False, False)],
        # Die gefilterte Liste direkt als BrickLink Wanted List (XML) — Upload auf BrickLink, dann über die Buy-Seite einkaufen.
        "export": {"label": "Als Wanted List (XML) exportieren", "href": "/api/export/wantedlist/crossselling"},
        "summary": lambda rs: [
            {"label": "Kaufempfehlungen", "value": len(rs), "kind": "int", "detail": "Teile, die ihr nicht führt"},
            {"label": "Warenkorb +, Top 50", "value": round(sum(sorted((r["gain"] or 0 for r in rs), reverse=True)[:50]), 1), "kind": "num",
             "detail": "zusätzlich abgedeckte Bestellungen (anteilig), wenn ihr die 50 stärksten führt"},
            {"label": "fast komplette Bestellungen, Top 50", "value": sum(sorted((r["near"] or 0 for r in rs), reverse=True)[:50]),
             "kind": "int", "detail": f"Bestellungen, die mit einem dieser Teile zu ≥ {round(relations.NEAR * 100)} % bei euch wären"},
        ],
        "note": "Käufer kaufen Wanted Lists; BrickLinks Buy-Seite sortiert Stores danach, wie viel einer Liste sie abdecken. "
                "Warenkorb + = für alle Bestellungen mit diesem Teil die Summe des Anteils, den ihr schon führt (wie viel Warenkorb "
                "der Kauf erschließt). Graph-Nähe = Personalized PageRank vom eigenen Lager aus, gegen Popularität korrigiert "
                "(0–100 %, Rang). Chance = 40 % Warenkorb + 25 % Graph-Nähe + 25 % Nachfrage + 10 % wenig Konkurrenz (je als Rang). "
                "Menge = genug für 3 typische Bestellungen (Median-Stückzahl je Bestellung × 3). Der Export nimmt genau die gefilterte Liste.",
        "basis": basis + (f", Stand {data['day']}" if data.get("day") else ""),
        "filters": {"type": "item_type"},
    }


# ── Partout ────────────────────────────────────────────────────────────


def _zerlegen_spec(ctx: Context) -> dict[str, Any]:
    return {
        "title": "Partout",
        "shop": False,
        "question": "Welche Sets bringen im Partout am meisten je eingesetztem Euro?",
        "controls": [
            {"key": "set_cond", "label": "Set kaufen", "kind": "select", "default": "N", "options": [["N", "neu"], ["U", "gebraucht"]]},
            {"key": "part_cond", "label": "Teile verkaufen als", "kind": "select", "default": "N", "options": [["N", "neu"], ["U", "gebraucht"]]},
            _days_control(ctx),
            {"key": "q", "label": "Set-Nr. oder Name", "kind": "search", "default": "", "placeholder": "z. B. 75192-1 (fehlende Sets werden geholt)"},
        ],
    }


def _zerlegen_load(ctx: Context, set_cond: str, part_cond: str, days: int) -> list[dict[str, Any]]:
    s = ctx.settings
    if not ctx.lake.days(sets.DATASET):
        return []
    con, have = connect(ctx)
    try:
        if "pg" not in have:
            return []
        con.execute(
            f"""
            CREATE TEMP TABLE inv AS
            WITH raw AS (SELECT *, max(date) OVER (PARTITION BY set_no) AS newest
                         FROM read_parquet('{ctx.lake.glob(sets.DATASET)}', hive_partitioning=true))
            SELECT set_no, item_type, item_no, color_id, sum(qty) AS qty FROM raw
            WHERE date = newest AND NOT alternate AND NOT counterpart AND qty > 0 GROUP BY ALL
            """
        )
        if "sales" in have:
            _market(ctx, con, days)
        else:
            con.execute("CREATE TEMP TABLE m (item_type VARCHAR, item_no VARCHAR, color_id INTEGER, cond VARCHAR, sales BIGINT, units DOUBLE, q DOUBLE[])")
        blk = "new" if part_cond == "N" else "used"
        sblk = "new" if set_cond == "N" else "used"
        name = "i.name" if "items" in have else "NULL"
        join = "LEFT JOIN items i ON i.item_type = 'S' AND i.item_no = v.set_no" if "items" in have else ""
        # Teilepreis: Median der gezahlten Preise im Shop-Land, wenn genug Verkäufe; sonst der
        # weltweite Sechs-Monats-Schnitt aus dem Price Guide. Liquide = das Land hat im Zeitraum
        # mindestens so viele Stück verkauft, wie im Set stecken.
        return _dicts(con.execute(
            f"""
            WITH e AS (
                SELECT inv.*, CASE WHEN m.sales >= ? THEN m.q[3] ELSE g.ord_{blk}_qty_avg END AS unit,
                       coalesce(m.units, 0) >= inv.qty AS liquid
                FROM inv
                LEFT JOIN m ON m.item_type = inv.item_type AND m.item_no = inv.item_no AND m.color_id = inv.color_id AND m.cond = ?
                LEFT JOIN pg g ON g.item_type = inv.item_type AND g.item_no = inv.item_no AND g.color_id = inv.color_id),
            v AS (
                SELECT set_no, count(*) AS lots, sum(qty) AS pieces, sum(qty * unit) AS value,
                       sum(qty * unit) FILTER (WHERE liquid) AS liquid_value,
                       sum(qty) FILTER (WHERE unit IS NOT NULL) / sum(qty) AS priced
                FROM e GROUP BY set_no)
            SELECT 'S' AS item_type, v.set_no AS item_no, 0 AS color_id, {name} AS name,
                   'https://img.bricklink.com/ItemImage/ST/0/' || v.set_no || '.t1.png' AS img,
                   v.lots, v.pieces, round(v.value, 2) AS value, round(v.value * (1 - ?), 2) AS value_net,
                   round(100 * coalesce(v.liquid_value, 0) / nullif(v.value, 0)) AS liquid_pct, round(100 * v.priced) AS priced_pct,
                   round(s.ord_{sblk}_qty_avg, 2) AS set_price, s.ord_{sblk}_units AS set_sales, s.inv_{sblk}_lots AS set_offers,
                   round(v.value * (1 - ?) - s.ord_{sblk}_qty_avg, 2) AS profit,
                   round(100 * (v.value * (1 - ?) / nullif(s.ord_{sblk}_qty_avg, 0) - 1)) AS rendite
            FROM v LEFT JOIN pg s ON s.item_type = 'S' AND s.item_no = v.set_no AND s.color_id = 0 {join}
            """,
            [s.price_min_sales, part_cond, s.roi_sell_fee + s.roi_payment_fee, s.roi_sell_fee + s.roi_payment_fee,
             s.roi_sell_fee + s.roi_payment_fee],
        ))
    finally:
        con.close()


SET_NO = re.compile(r"^[0-9A-Za-z]+(-[0-9]+)?$")


def _zerlegen(ctx: Context, p: dict[str, str]) -> dict[str, Any]:
    s = ctx.settings
    set_cond = "U" if p.get("set_cond") == "U" else "N"
    part_cond = "U" if p.get("part_cond") == "U" else "N"
    days = _int(p.get("days"), s.market_days, 14, 365)
    q = (p.get("q") or "").strip()
    fetched_now = None
    # Ein bestimmtes Set noch nicht geholt? Dann jetzt (ein Call im interaktiven Kontingent).
    if q and SET_NO.match(q) and any(ch.isdigit() for ch in q):
        no = q if "-" in q else f"{q}-1"
        if no not in sets.fetched(ctx):
            from bricklink_mcp.store import StoreApi

            from .api import _Interactive

            got = sets.fetch(ctx, [no], lambda: [StoreApi(s.bl, _Interactive(ctx), st) for st in s.bl.stores if st.usable],
                             date.today().isoformat())
            fetched_now = no if got.get("sets") else None
    rows = _cached(["zerlegen", set_cond, part_cond, days], lambda: _zerlegen_load(ctx, set_cond, part_cond, days), _version(ctx))
    if not q:
        rows = [r for r in rows if r["set_price"]]
    progress = ctx.state.get("sets:progress") or {}
    done = len(sets.fetched(ctx))
    # Bestes Set: höchste Rendite auf den Einkaufspreis unter den Sets, deren Teilepreise mindestens so
    # vollständig bekannt sind wie beim mittleren Set — sonst gewönne ein Set nur, weil Preise fehlen.
    known = quantile([r["priced_pct"] for r in rows if r["priced_pct"] is not None], 0.5) or 0
    best = max((r for r in rows if r["rendite"] is not None and (r["priced_pct"] or 0) >= known), key=lambda r: r["rendite"], default=None)
    return {
        "rows": rows, "sort": "rendite",
        "columns": [_col("item", "Set", "item", False), _col("set_price", "Set-Preis (Ø gezahlt)", "money"),
                    _col("value_net", "Teile zusammen (nach Gebühr)", "money"), _col("rendite", "Rendite auf den Kaufpreis", "pct"),
                    _col("profit", "Differenz", "money"), _col("liquid_pct", "davon gut verkäuflich", "pct"),
                    _col("priced_pct", "Preise bekannt", "pct"), _col("set_sales", "Set-Verkäufe 6 M", "int"),
                    _col("set_offers", "Angebote", "int")],
        "summary": [{"label": "Sets mit Inhalt", "value": done, "kind": "int",
                     "detail": (f"noch {_count(max(0, progress['open'] + progress['fetched_total'] - done))} mit Verkäufen offen, "
                                f"{s.sets_daily} je Tag" if progress else None)},
                    {"label": "bestes Set", "value": best["item_no"] if best else "–", "kind": "text",
                     "detail": (f"{best['rendite']:+.0f} % auf {_money(ctx, best['set_price'])} Kaufpreis "
                                f"({_money(ctx, best['profit'])} Differenz)" if best else None)}],
        "note": ("Rendite = (Teile nach Gebühr − Set-Preis) ÷ Set-Preis: was jeder eingesetzte Euro bringt, unabhängig davon, "
                 "wie teuer das Set ist. Set-Preis: Durchschnitt, den Käufer in sechs Monaten gezahlt haben (Price Guide). Teilepreise: Median gezahlter "
                 f"Preise im Shop-Land ab {s.price_min_sales} Verkäufen, sonst weltweiter Sechs-Monats-Schnitt. „Gut verkäuflich“: "
                 "Anteil des Teilewerts, von dem im Zeitraum mindestens so viele Stück verkauft wurden, wie im Set stecken. "
                 "Ohne Ersatz- und Alternativteile." + (f" {fetched_now} wurde eben geholt." if fetched_now else "")),
        "basis": _basis(ctx, days),
        "filters": {},
    }


# ── Umsatz ───────────────────────────────────────────────────────────────────


def _umsatz_spec(ctx: Context) -> dict[str, Any]:
    return {
        "title": "Umsatz",
        "shop": True,
        "question": "Was bringen die Shops, und was verkauft sich bei euch am besten?",
        "controls": [
            {"key": "view", "label": "Ansicht", "kind": "segments", "default": "monate", "options": [["monate", "Monate"], ["teile", "Meistverkauft"]]},
            {"key": "days", "label": "Zeitraum (Tage)", "kind": "number", "default": 365, "min": 30, "max": 3650},
            {"key": "q", "label": "Suche", "kind": "search", "default": "", "placeholder": "Nr., Name oder Farbe", "views": ["teile"]},
        ],
    }


def _umsatz_load(ctx: Context, days: int) -> dict[str, Any]:
    con, have = connect(ctx)
    try:
        if not {"orders", "order_items"} <= set(have):
            return {"months": [], "items": []}
        since = (date.today() - timedelta(days=days)).isoformat()
        months = _dicts(con.execute(
            f"""
            WITH cost AS (
                SELECT store, order_id, sum(qty * price) AS goods, sum(qty * my_cost) AS cogs,
                       sum(CASE WHEN my_cost > 0 THEN qty * price END) AS goods_with_cost
                FROM order_items GROUP BY store, order_id)
            SELECT o.store, strftime(o.order_date, '%Y-%m') AS month, count(*) AS orders, round(sum(o.subtotal), 2) AS goods,
                   round(sum(o.shipping), 2) AS shipping, round(sum(o.grand_total), 2) AS grand_total,
                   round(sum(c.cogs), 2) AS cogs, round(sum(c.goods_with_cost) - sum(c.cogs), 2) AS gross_profit,
                   round(100 * sum(c.goods_with_cost) / nullif(sum(c.goods), 0)) AS cost_pct
            FROM orders o LEFT JOIN cost c USING (store, order_id)
            WHERE o.order_date >= CAST(? AS DATE) AND {NOT_CANCELLED} AND lower(coalesce(o.status, '')) <> 'purged'
            GROUP BY ALL
            """,
            [since],
        ))
        name, color, joins = _names(have, "oi")
        items = _dicts(con.execute(
            f"""
            SELECT oi.store, oi.item_type, oi.item_no, oi.color_id, coalesce(oi.condition, 'N') AS cond,
                   any_value(coalesce({name}, oi.description)) AS name, any_value({color}) AS color,
                   any_value({IMG.format(t='oi')}) AS img,
                   sum(oi.qty) AS units, count(DISTINCT oi.order_id) AS orders, round(sum(oi.qty * oi.price), 2) AS revenue
            FROM order_items oi JOIN orders o USING (store, order_id) {joins}
            WHERE o.order_date >= CAST(? AS DATE) AND {NOT_CANCELLED}
            GROUP BY oi.store, oi.item_type, oi.item_no, oi.color_id, oi.condition
            """,
            [since],
        ))
    finally:
        con.close()
    return {"months": months, "items": items}


def _umsatz(ctx: Context, p: dict[str, str]) -> dict[str, Any]:
    days = _int(p.get("days"), 365, 30, 3650)
    data = _cached(["umsatz", days], lambda: _umsatz_load(ctx, days), _version(ctx))
    labels = {st.slug: st.label for st in ctx.settings.bl.stores}
    store = p.get("store") or ""
    months = [{**m, "shop": labels.get(m["store"], m["store"])} for m in data["months"] if not store or m["store"] == store]
    goods_all = sum(m["goods"] or 0 for m in months)
    covered = sum((m["goods"] or 0) * (m["cost_pct"] or 0) / 100 for m in months)
    # Rohertrag nur zeigen, wo Einstandspreise für den Großteil des Warenwerts gepflegt sind —
    # sonst wäre die Zahl ein Bruchteil des echten Ertrags und führte in die Irre.
    with_cost = bool(goods_all) and covered / goods_all >= 0.5

    def summary(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        goods = round(sum(m["goods"] or 0 for m in rows), 2)
        orders = sum(m["orders"] for m in rows)
        out = [{"label": f"Warenumsatz {days} Tage", "value": goods, "kind": "money"},
               {"label": "Bestellungen", "value": orders, "kind": "int", "detail": f"Ø {_money(ctx, goods / max(1, orders))} Warenwert"}]
        if with_cost:
            out.append({"label": "Rohertrag", "value": round(sum(m["gross_profit"] or 0 for m in rows), 2), "kind": "money",
                        "detail": f"Einstand für {round(100 * covered / goods_all)} % des Warenwerts gepflegt"})
        return out

    cost_note = ("" if with_cost or not goods_all else
                 f" Einstandspreise sind nur für {round(100 * covered / goods_all)} % des Warenwerts gepflegt — Rohertrag wird erst ab der Hälfte gezeigt.")
    if (p.get("view") or "monate") == "teile":
        return {
            "rows": [{**r, "shop": labels.get(r["store"], r["store"])} for r in data["items"]], "sort": "revenue",
            "summary": lambda rows: [{"label": "verkaufte Teile", "value": len(rows), "kind": "int"},
                                     {"label": "Umsatz damit", "value": round(sum(r["revenue"] or 0 for r in rows), 2), "kind": "money"},
                                     {"label": "Stück", "value": sum(r["units"] or 0 for r in rows), "kind": "int"}],
            "columns": [_col("item", "Teil", "item", False), _col("revenue", "Umsatz", "money"), _col("units", "Stück", "int"),
                        _col("orders", "Bestellungen", "int")],
            "note": "Ohne stornierte Bestellungen.", "basis": f"Eigene Bestellungen, letzte {days} Tage",
            "filters": {"store": "store"},
        }
    columns = [_col("month", "Monat", "text"), _col("shop", "Shop", "text"), _col("orders", "Bestellungen", "int"),
               _col("goods", "Warenwert", "money"), _col("shipping", "Versand", "money"), _col("grand_total", "Gesamt", "money")]
    if with_cost:
        columns += [_col("cogs", "Wareneinsatz", "money"), _col("gross_profit", "Rohertrag", "money"), _col("cost_pct", "Einstand gepflegt", "pct")]
    return {
        "rows": months, "sort": "month", "summary": summary, "columns": columns,
        "note": "Warenwert ohne Versand; Gesamt = was Käufer bezahlt haben." + cost_note,
        "basis": f"Eigene Bestellungen, letzte {days} Tage, ohne Stornos",
        "filters": {},
    }


# ── Händler: Bestellungen den Shops zuordnen ─────────────────────────────────

STATUS = haendler.STATUS


def _countries(ctx: Context) -> list[list[str]]:
    """Länder aus dem Shopverzeichnis (Händler-Sync), meiste Shops zuerst."""
    c = ctx.state.get("sellers:countries") or {}
    return [[k, f"{v['name']} ({_count(v['stores'])})"] for k, v in sorted(c.items(), key=lambda kv: -kv[1]["stores"])]


def _haendler_spec(ctx: Context) -> dict[str, Any]:
    countries = _countries(ctx) or [[ctx.settings.shop_country, ctx.settings.shop_country]]
    return {
        "title": "Händler",
        "question": "Welcher Shop hat welche Bestellung bekommen, und wer verkauft wie viel?",
        "shop": False,
        "controls": [
            {"key": "view", "label": "Ansicht", "kind": "segments", "default": "bestellungen",
             "options": [["bestellungen", "Bestellungen zuordnen"], ["shops", "Aktivste Shops"], ["vollstaendigkeit", "Vollständigkeit"]]},
            {"key": "country", "label": "Land", "kind": "select", "default": ctx.settings.shop_country, "options": countries},
            _days_control(ctx),
            {"key": "q", "label": "Suche", "kind": "search", "default": "", "placeholder": "Shop oder Käuferland"},
        ],
    }


_resolve = haendler.resolve  # Zuordnung je Fenster; gerechnet wird im Händler-Index (haendler.py)


def _order_links(rows: list[dict[str, Any]], country: str, days: int) -> list[dict[str, Any]]:
    """Ganze Zeile und „Positionen“ führen zur Bestellung."""
    for r in rows:
        url = f"/w/haendler?order={r['key']}&country={country}&days={days}"
        r.update(details="Positionen", details_url=url, row_url=url)
    return rows


def _built(idx: haendler.Index | None) -> str:
    at = (idx.info.get("at") if idx else None)
    return f" · Zuordnung gerechnet {datetime.fromtimestamp(at, timezone.utc):%d.%m. %H:%M} UTC" if at else ""


def _share(n: int, of: int) -> float | None:
    return round(100 * n / of, 1) if of else None


COVER_SERIES = (("full", "vollständig – eindeutig", "var(--q1)"), ("likely", "vollständig – mit wahrscheinlichen", "var(--q2)"),
                ("partial", "teilweise erklärt", "var(--q3)"))


def _haendler_cover(ctx: Context, idx: haendler.Index | None, country: str, since_t: int, note: str, basis: str) -> dict[str, Any]:
    """Wie vollständig die Abgänge eines Landes je Tag durch zugeordnete Bestellungen erklärt sind (haendler._cover)."""
    rows = []
    for d in haendler.coverage(idx, country, since_t) if idx else []:
        n = sum(d[c] for c in haendler.COVER)
        rows.append({**d, "drops": n, "full_pct": _share(d["full"], n), "sure_pct": _share(d["full"] + d["likely"], n),
                     "partial_pct": _share(d["partial"], n), "open_pct": _share(d["unsure"] + d["none_"], n),
                     "explained_pct": _share(d["explained"], d["units"])})
    # Säulen je Tag (Zeichnung im Browser, ui.TOOL_JS chart): die drei erklärten Klassen gestapelt, Rest bis 100 % im Tooltip.
    chart = {
        "title": "Anteil der Abgänge je Tag, die zugeordnete Bestellungen erklären — der Rest bis 100 % ist nicht zugeordnet",
        "kind": "pct", "days": [r["day"] for r in rows], "total": "erklärt zusammen",
        "series": [[label, color, [_share(r[k], r["drops"]) or 0 for r in rows]] for k, label, color in COVER_SERIES],
        "extra": [[["nicht zugeordnet", f"{r['open_pct'] or 0:.1f} %".replace(".", ","), None], ["Abgänge", _count(r["drops"]), None]]
                  for r in rows],
    } if rows else None

    def summary(rs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        n = sum(r["drops"] for r in rs)
        tot = {k: sum(r[k] for r in rs) for k in haendler.COVER}
        return [
            {"label": "Abgänge", "value": n, "kind": "int", "detail": f"Bestandsrückgänge je Shop und Abruf-Fenster, Händler aus {country}"},
            {"label": "vollständig – eindeutig", "value": _share(tot["full"], n), "kind": "pct",
             "detail": f"{_count(tot['full'])} Abgänge ganz durch eindeutig zugeordnete Bestellungen erklärt"},
            {"label": "vollständig – mit wahrscheinlichen", "value": _share(tot["full"] + tot["likely"], n), "kind": "pct",
             "detail": f"{_count(tot['full'] + tot['likely'])} Abgänge"},
            {"label": "teilweise erklärt", "value": _share(tot["partial"], n), "kind": "pct",
             "detail": f"{_count(tot['partial'])} Abgänge, zugeordnete Bestellungen decken nur einen Teil"},
            {"label": "nicht zugeordnet", "value": _share(tot["unsure"] + tot["none_"], n), "kind": "pct",
             "detail": f"{_count(tot['none_'])} ohne passende Bestellung, {_count(tot['unsure'])} nur Kandidat einer unsicheren"},
        ]

    prog = ctx.state.get("sales:progress") or {}
    ledger = (f" · Ledger: {_count(prog['fetched_total'])} von {_count(prog['targets'])} Teil-Farben je Zustand mindestens einmal abgefragt"
              + (f", Erstdurchlauf noch etwa {prog['days_left']:.0f} Tage" if prog.get("days_left") else "")) if prog.get("targets") else ""
    return {
        "rows": rows, "sort": "day", "chart": chart,
        "columns": [_col("day", "Tag (UTC)", "text", facet=False), _col("drops", "Abgänge", "int"),
                    _col("full_pct", "vollständig – eindeutig", "pct"), _col("sure_pct", "vollständig – mit wahrscheinl.", "pct"),
                    _col("partial_pct", "teilweise", "pct"), _col("open_pct", "nicht zugeordnet", "pct"),
                    _col("units", "Stück", "int"), _col("explained_pct", "Stück erklärt", "pct")],
        "summary": summary,
        "note": note + "Ein Abgang ist der Rückgang der Stückzahl eines Shops zwischen zwei Abrufen seiner Länderseite. Vollständig = die "
                "dem Shop zugeordneten Bestellungen dieses Fensters ergeben zusammen den ganzen Abgang (eindeutig: nur eindeutig "
                "zugeordnete; mit wahrscheinlichen: auch die, bei denen genau ein Shop genau passt). Teilweise = sie decken nur einen "
                "Teil, die übrigen Bestellungen fehlen dem Ledger noch. Ein Tag wird nachträglich vollständiger, sobald der Ledger die "
                "verkauften Teile erneut abgefragt hat — die jüngsten Tage sind deshalb immer am lückenhaftesten. Abgänge sind "
                "Nettowerte und enthalten auch Inventarkorrekturen; 100 % sind nicht erreichbar. Stück erklärt: Anteil der "
                "abgegangenen Stück, den zugeordnete Bestellungen abdecken (große Abgänge wiegen schwer).",
        "basis": basis + ledger, "filters": {},
    }


BUILDING = "Die Zuordnung wird gerade neu gerechnet (dauert beim ersten Mal etwa eine Minute) — gleich noch einmal laden."


def _haendler_order(ctx: Context, idx: haendler.Index | None, country: str, key: str) -> dict[str, Any]:
    """Eine Bestellung aufrufen: ihre Positionen und alle Shop-Kandidaten ihres Fensters (beides aus dem Index)."""
    row = haendler.order(idx, country, key) if idx else None
    if row is None:
        return {"rows": [], "columns": [], "summary": [], "note": "Unbekannte Bestellung." if idx else BUILDING,
                "basis": "", "filters": {}}
    t, buyer = haendler.dt(row["t_us"]).strftime("%Y-%m-%d %H:%M:%S.%f")[:23], row["buyer"]
    lines = haendler.lines(ctx, idx, country, buyer, row["t_us"])
    cands = row["cands"]
    extra = {
        "title": "Shops, die im Fenster mindestens so viele Teile verloren haben",
        "columns": [_col("shop", "Shop", "shop"), _col("drop", "Abgang (Stück)", "int"), _col("fit", "passt", "text"),
                    _col("window", "Fenster (UTC)", "text")],
        "rows": [{"shop": c["n"] or c["u"], "shop_user": c["u"], "drop": c["drop"],
                  "fit": "ausgeschlossen: Abgang schon durch eindeutige Bestellung(en) im Fenster erklärt" if c["excluded"]
                  else ("genau" + (f", teilt sich die Zahl mit {c['share'] - 1} weiteren Bestellung(en)" if c["share"] > 1 else ""))
                  if c["exact"] else f"{_count(c['rest'] - row['units'])} Stück mehr",
                  "window": f"{c['t0']} → {c['t1']}"} for c in cands],
    }
    status = row["status"]
    return {
        # Kopf: was für eine Bestellung — Bildstreifen der wertvollsten Positionen und eine Kurzbeschreibung.
        "entity": _order_head(lines, t, buyer, country, row) if lines else None,
        "rows": lines, "sort": "value",
        "columns": [_col("item", "Teil", "item", False), _col("qty", "Menge", "int"), _col("price", "Stückpreis", "money"),
                    _col("value", "Wert", "money")],
        "summary": lambda rows: [
            {"label": "Lots", "value": len(rows), "kind": "int"},
            {"label": "Teile", "value": sum(r["qty"] or 0 for r in rows), "kind": "int"},
            {"label": "Wert", "value": round(sum(r["value"] or 0 for r in rows), 2), "kind": "money"},
            {"label": "Ø je Teil", "value": (sum(r["value"] or 0 for r in rows) / max(1, sum(r["qty"] or 0 for r in rows))), "kind": "money"},
            {"label": "Zuordnung", "value": status, "kind": "text",
             "detail": row.get("shop") or (row.get("candidates") or "kein Shop im Fenster")},
        ],
        "extra": extra,
        "note": "Positionen = Ledger-Zeilen mit demselben Zeitstempel (ms) und Länderpaar. Fehlt ein Teil im Ledger noch, ist die "
                "Bestellung hier kleiner als in Wirklichkeit — dann passt kein Shop „genau“. Shopseiten öffnet ihr selbst im Browser.",
        "basis": "", "detail": "order", "filters": {},
    }


def _order_head(lines: list[dict[str, Any]], t: str, buyer: str, country: str, row: dict[str, Any] | None) -> dict[str, Any]:
    """Wiedererkennbar machen: Bildstreifen + „überwiegend Plates (60 %), Bricks (25 %) · Farben …“."""
    qty = sum(r["qty"] or 0 for r in lines) or 1
    by = lambda key: sorted(((v, sum(r["qty"] or 0 for r in lines if (r.get(key) or "") == v)) for v in  # noqa: E731
                             {r.get(key) or "" for r in lines} if v), key=lambda kv: -kv[1])
    cats = ", ".join(f"{html.unescape(c)} ({round(100 * n / qty)} %)" for c, n in by("category")[:3])
    cols = ", ".join(c for c, _n in by("color")[:3] if c != "(Not Applicable)")
    kinds = {TYPES.get(r["item_type"], r["item_type"]) for r in lines}
    when = datetime.strptime(t[:19], "%Y-%m-%d %H:%M:%S")
    top = sorted(lines, key=lambda r: -(r["value"] or 0))[:10]
    return {
        "name": f"Bestellung vom {when:%d.%m.%Y %H:%M} UTC", "country": buyer, "user": "",
        "meta": f"Käufer aus {buyer} · Händler aus {country} · " + (", ".join(sorted(kinds)) if kinds else ""),
        "stamp": " · ".join(x for x in (f"überwiegend {cats}" if cats else "", f"Farben: {cols}" if cols else "") if x)
                 or "Positionen aus dem Verkaufs-Ledger",
        "gallery": [{"img": r["img"], "title": f"{r['item_no']}" + (f" · {html.unescape(r['name'])}" if r.get("name") else "")
                     + f" · {r['color']} ×{r['qty']}"} for r in top],
    }


# ── Shopseite ────────────────────────────────────────────────────────────────

SURE = haendler.SURE


def _shop_spec(ctx: Context) -> dict[str, Any]:
    return {
        "title": "Shop",
        "question": "Was wissen wir über diesen Shop, und welche Bestellungen könnten seine sein?",
        "shop": False, "hidden": True,
        "controls": [
            {"key": "u", "label": "Shop", "kind": "hidden", "default": ""},
            _days_control(ctx),
            {"key": "q", "label": "Suche", "kind": "search", "default": "", "placeholder": "Käuferland oder Zeit"},
        ],
    }


def _shop(ctx: Context, p: dict[str, str]) -> dict[str, Any]:
    u = (p.get("u") or "").strip()
    found = ctx.state.seller_find(u) if u else None
    empty = {"rows": [], "columns": [], "summary": [], "basis": "", "filters": {}}
    if not found:
        return {**empty, "note": "Diesen Shop kennt der Händler-Sync nicht (noch nie im Shopverzeichnis gesehen)."}
    country, name, qty, at = found
    days = _int(p.get("days"), ctx.settings.market_days, 1, 365)
    since = haendler.since_us(days)
    idx = haendler.current(ctx)
    orders = _order_links(haendler.shop_orders(idx, country, u, since), country, days) if idx else []
    me = next(iter(haendler.shops(idx, country, since, user=u)), {}) if idx else {}
    snaps = snapshots.history(ctx, u, 50)
    last = snaps[0] if snaps else {}
    hist = haendler.history(idx, u, since) if idx else []
    ext = f"https://store.bricklink.com/{u}"
    return {
        "entity": {
            "name": name or u, "user": u, "country": country, "external": ext,
            "list": f"/w/haendler?view=shops&country={country}&days={days}", "stale": time.time() - at > 3600, "list_label": "Händler",
            "meta": " · ".join(x for x in (f"Händler aus {country}", f"BrickLink-Name {u}",
                                           "gerade nicht im Shopverzeichnis (geschlossen oder Urlaub)" if qty is None else None) if x),
            "stamp": f"Shopverzeichnis: {datetime.fromtimestamp(at, timezone.utc):%d.%m. %H:%M} UTC"
                     + (f" · Shopseite: {last['at']}" if last else ""),
            "snapshot": {"u": u, "last": last.get("at_ts")},
        },
        "spark": {"label": f"Teile im Shop, letzte {days} Tage", "points": hist + ([[int(at * 1000), qty]] if qty is not None else [])},
        "rows": orders, "sort": "t",
        "columns": [_col("t", "Zeit", "text", facet=False), _col("thumbs", "Teile", "thumbs", False, False),
                    _col("buyer", "Käuferland", "text"), _col("lots", "Lots", "int"),
                    _col("units", "Stück", "int"), _col("value", "Wert", "money"),
                    _col("status", "Zuordnung", "status", options=list(SURE)),
                    _col("n_cands", "Kandidaten", "int"), _col("details", "", "link", False, False)],
        # Kennzahlen der BrickLink-Shopseite nur, wenn es einen Datenstand gibt (POST /api/shops/snapshot;
        # die Erfassung im Browser ist bewusst noch nicht ausgerollt — erst wenn deklarativ und OSS möglich).
        "summary": lambda rows: [
            {"label": "Teile jetzt", "value": qty, "kind": "int", "detail": "Verzeichnis"},
            *([{"label": "Lots", "value": last.get("lots"), "kind": "int", "detail": "Shopseite"},
               {"label": "Aufrufe", "value": last.get("views"), "kind": "int"},
               {"label": "Fans", "value": last.get("fans"), "kind": "int"},
               {"label": "Bewertungen", "value": last.get("feedback"), "kind": "int",
                "detail": f"{last['feedback_pct']:.1f} % positiv".replace(".", ",") if last.get("feedback_pct") is not None else None}]
              if last else []),
            {"label": f"Abgänge {days} T", "value": me.get("sold"), "kind": "int", "detail": f"{_count(me.get('drops') or 0)} Abgänge"},
            {"label": "Bestellungen", "value": len(rows), "kind": "int",
             "detail": " · ".join(f"{n} {s}" for s in SURE if (n := sum(1 for r in rows if r["status"] == s)))},
        ],
        "extra": [] if not snaps else [{
            "title": "Datenstände der Shopseite",
            "columns": [_col("at", "Zeitpunkt", "text"), _col("items", "Teile", "int"), _col("lots", "Lots", "int"),
                        _col("views", "Aufrufe", "int"), _col("fans", "Fans", "int"), _col("feedback", "Bewertungen", "int"),
                        _col("feedback_pct", "positiv", "pct")],
            "rows": snaps,
        }],
        "note": ("" if idx else BUILDING + " ") + "Bestellungen = Ledger-Bestellungen aus dem Land des Shops, für die er "
                "mindestens „unsicher“ in Frage kommt: zugeordnet, oder er fiel im Fenster genau um ihre Stückzahl.",
        "basis": f"Händler-Sync {country} · " + _basis(ctx, days) + _built(idx), "filters": {}, "enrich": haendler.thumbs,
    }


# ── Teilseite ────────────────────────────────────────────────────────────────
# Wie BrickStores Info-/Price Guide-Ansicht, aber aus unserem Lake: Angebot und Verkäufe (Price Guide),
# dazu jeder einzelne Verkauf aus dem Ledger (Zeit, Zustand, Länder) und euer Lager.

TYPES = {"P": "Teil", "S": "Set", "M": "Minifigur", "B": "Buch", "G": "Gear", "C": "Katalog", "I": "Anleitung",
         "O": "Originalkarton", "U": "Custom"}


def _teil_spec(ctx: Context) -> dict[str, Any]:
    return {
        "title": "Teil", "question": "Was kostet es, wer kauft es, und was habt ihr davon?", "shop": False, "hidden": True,
        "controls": [
            {"key": "type", "label": "Typ", "kind": "hidden", "default": "P"},
            {"key": "no", "label": "Nummer", "kind": "hidden", "default": ""},
            {"key": "color", "label": "Farbe", "kind": "hidden", "default": "0"},
            _days_control(ctx),
            {"key": "q", "label": "Suche", "kind": "search", "default": "", "placeholder": "Land"},
        ],
    }


def _teil(ctx: Context, p: dict[str, str]) -> dict[str, Any]:
    t, no = (p.get("type") or "P").upper()[:1], (p.get("no") or "").strip()[:40]
    color = _int(p.get("color"), 0, 0, 100_000)
    days = _int(p.get("days"), ctx.settings.market_days, 1, 3650)
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    key = [t, no, color]
    con, have = connect(ctx)
    try:
        name = cname = cat = None
        if "items" in have:
            r = con.execute("SELECT i.name" + (", k.name" if "categories" in have else ", NULL") + " FROM items i"
                            + (" LEFT JOIN categories k ON k.category_id = i.category_id" if "categories" in have else "")
                            + " WHERE i.item_type = ? AND i.item_no = ? LIMIT 1", key[:2]).fetchone()
            name, cat = (r or (None, None))
        if "colors" in have:
            r = con.execute("SELECT name FROM colors WHERE color_id = ?", [color]).fetchone()
            cname = r[0] if r else None
        pg = []
        if "pg" in have:
            cur = con.execute("SELECT * FROM pg WHERE item_type = ? AND item_no = ? AND color_id = ?", key)
            row = cur.fetchone()
            if row:
                pg = _market_conditions(dict(zip([d[0] for d in cur.description], row)))
        lines = _dicts(con.execute(
            "SELECT date_ordered, cond, quantity, unit_price, buyer_country, seller_country FROM sales "
            "WHERE item_type = ? AND item_no = ? AND color_id = ? AND date_ordered >= CAST(? AS TIMESTAMP) ORDER BY date_ordered",
            [*key, since])) if "sales" in have else []
        lots = []
        day = ctx.lake.latest("roi/lots")
        if day:
            path = ctx.lake.glob("roi/lots", day)
            present = {r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{path}')").fetchall()}
            cols = ", ".join(c if c in present else f"NULL AS {c}" for c in ("store", "cond", "qty", "price", "mkt_p50"))
            lots = _dicts(con.execute(f"SELECT {cols} FROM read_parquet('{path}') WHERE item_type = ? AND item_no = ? AND color_id = ?", key))
        # Nachbarn im Beziehungsgraphen (relations.py): was mit diesem Teil zusammen gekauft wird.
        nb: list[dict[str, Any]] = []
        eday = ctx.lake.latest(relations.EDGES)
        if eday:
            dn = "di.name" if "items" in have else "NULL"
            dj = "LEFT JOIN items di ON di.item_type = e.dst_type AND di.item_no = e.dst_no" if "items" in have else ""
            dc = "coalesce(dc.name, CAST(e.dst_color AS VARCHAR))" if "colors" in have else "CAST(e.dst_color AS VARCHAR)"
            dcj = "LEFT JOIN colors dc ON dc.color_id = e.dst_color" if "colors" in have else ""
            own = ("LEFT JOIN (SELECT DISTINCT item_type, item_no, color_id FROM inventory WHERE qty > 0) o "
                   "ON o.item_type = e.dst_type AND o.item_no = e.dst_no AND o.color_id = e.dst_color") if "inventory" in have else ""
            nb = _dicts(con.execute(
                f"""SELECT e.dst_type AS t, e.dst_no AS no, e.dst_color AS c, {dn} AS name, {dc} AS colorname, e.n, e.lift, e.npmi,
                           {"o.item_no IS NOT NULL" if own else "false"} AS own
                    FROM read_parquet('{ctx.lake.glob(relations.EDGES, eday)}') e {dj} {dcj} {own}
                    WHERE e.src_type = ? AND e.src_no = ? AND e.src_color = ? ORDER BY e.npmi * ln(1 + e.n) DESC LIMIT 30""", key))
        # Wie BrickStores „Appears in“ / „Consists of“, aus euren Set-Inhalten (jüngster Stand je Set).
        rel: list[dict[str, Any]] = []
        if ctx.lake.days(sets.DATASET):
            con.execute(f"""CREATE TEMP TABLE inv AS SELECT set_no, item_type, item_no, color_id, sum(qty) AS qty FROM (
                SELECT *, max(date) OVER (PARTITION BY set_no) AS newest FROM read_parquet('{ctx.lake.glob(sets.DATASET)}', hive_partitioning=true))
                WHERE date = newest AND NOT alternate AND NOT counterpart AND qty > 0 GROUP BY ALL""")
            nm, cl, jn = _names(have, "v")
            if t == "S":
                rel = _dicts(con.execute(f"SELECT v.item_type, v.item_no, v.color_id, v.qty, {nm} AS name, {cl} AS color FROM inv v {jn} "
                                         "WHERE v.set_no = ? ORDER BY v.qty DESC, v.item_no", [no]))
            else:
                sj = " LEFT JOIN items i ON i.item_type = 'S' AND i.item_no = v.set_no" if "items" in have else ""
                rel = _dicts(con.execute(f"SELECT 'S' AS item_type, v.set_no AS item_no, 0 AS color_id, v.qty, "
                                         f"{'i.name' if 'items' in have else 'NULL'} AS name, NULL AS color FROM inv v {sj} "
                                         "WHERE v.item_type = ? AND v.item_no = ? AND v.color_id = ? ORDER BY v.qty DESC, v.set_no", key))
    finally:
        con.close()
    if not (name or pg or lines or lots):
        return {"rows": [], "columns": [], "summary": [], "basis": "", "filters": {},
                "note": f"Zu {t} {no} in Farbe {color} gibt es in euren Daten nichts (Katalog, Price Guide, Ledger, Lager)."}
    rows = [{"t": r["date_ordered"].strftime("%Y-%m-%d %H:%M"), "cond": "neu" if r["cond"] == "N" else "gebraucht",
             "qty": r["quantity"], "price": r["unit_price"], "value": round((r["quantity"] or 0) * (r["unit_price"] or 0), 2),
             "buyer": r["buyer_country"], "seller": r["seller_country"]} for r in lines]
    week: dict[int, int] = {}
    for r in lines:
        ts = int(r["date_ordered"].replace(tzinfo=timezone.utc).timestamp() // (7 * 86400) * (7 * 86400) * 1000)
        week[ts] = week.get(ts, 0) + (r["quantity"] or 0)
    img = (f"https://img.bricklink.com/ItemImage/{t}T/{color if t == 'P' else 0}/{no}.t1.png")
    ext = f"https://www.bricklink.com/v2/catalog/catalogitem.page?{t}={no}" + (f"&C={color}" if t == "P" else "") + "#T=P"
    by_cond = {c["cond"]: c for c in pg}
    sold6 = sum(c.get("sold_qty") or 0 for c in pg)
    stock = sum(c.get("stock_qty") or 0 for c in pg)
    for r in nb:
        r["partner"] = f"{r['no']}" + (f" · {html.unescape(r['name'])}" if r.get("name") else "") + (f" ({r['colorname']})" if r["c"] else "")
        r["partner_url"] = f"/w/teil?type={r['t']}&no={r['no']}&color={r['c']}"
        r["staerke"] = round(100 * (r["npmi"] or 0))
        r["habt"] = "ja" if r["own"] else "nein"
    for r in rel:
        r["part"] = f"{r['item_no']}" + (f" · {r['name']}" if r.get("name") else "") + (f" ({r['color']})" if r.get("color") else "")
        r["part_url"] = f"/w/teil?type={r['item_type']}&no={r['item_no']}&color={r['color_id']}"
    return {
        "entity": {"name": f"{no} · {html.unescape(name)}" if name else no, "user": no, "country": t, "external": ext, "img": img,
                   "ext_label": "Katalog auf BrickLink ↗",
                   "meta": " · ".join(x for x in (TYPES.get(t, t), None if color == 0 or cname == "(Not Applicable)" else (cname or f"Farbe {color}"),
                                                  html.unescape(cat) if cat else None) if x),
                   "stamp": f"Price Guide und Ledger, letzte {days} Tage" + ("" if pg else " · kein Price Guide-Stand"),
                   "list": "/", "list_label": "Übersicht"},
        "spark": {"label": f"verkaufte Stück je Woche, {days} Tage", "points": sorted([k, v] for k, v in week.items())},
        # Ausschnitt des Beziehungsgraphen: die 12 stärksten Nachbarn, anklickbar → durch den Graphen navigieren.
        "graph": {"center": no, "nodes": [{"label": r["no"], "sub": r["colorname"] if r["c"] else "", "url": r["partner_url"], "w": r["npmi"],
                                            "n": r["n"], "own": bool(r["own"])} for r in nb[:12]]} if nb else None,
        "rows": rows, "sort": "t",
        "columns": [_col("t", "Zeit", "text", facet=False), _col("cond", "Zustand", "text"), _col("qty", "Menge", "int"),
                    _col("price", "Stückpreis", "money"), _col("value", "Wert", "money"),
                    _col("buyer", "Käuferland", "text"), _col("seller", "Händlerland", "text")],
        "summary": lambda rs: [
            {"label": "Verkäufe", "value": len(rs), "kind": "int", "detail": f"{_count(sum(r['qty'] or 0 for r in rs))} Stück"},
            {"label": "Median neu", "value": quantile(sorted(r["price"] for r in rs if r["cond"] == "neu" and r["price"] is not None), 0.5), "kind": "money"},
            {"label": "Median gebraucht", "value": quantile(sorted(r["price"] for r in rs if r["cond"] == "gebraucht" and r["price"] is not None), 0.5), "kind": "money"},
            {"label": "Angebot neu", "value": (by_cond.get("N") or {}).get("stock_qty"), "kind": "int",
             "detail": f"{_count((by_cond.get('N') or {}).get('stock_lots') or 0)} Lots" if by_cond.get("N") else None},
            {"label": "Angebot gebraucht", "value": (by_cond.get("U") or {}).get("stock_qty"), "kind": "int",
             "detail": f"{_count((by_cond.get('U') or {}).get('stock_lots') or 0)} Lots" if by_cond.get("U") else None},
            # Wie lange das heutige Angebot beim Tempo der letzten 6 Monate reicht (BrickStore-Idee „Nachfrage“).
            {"label": "Angebot reicht", "value": round(stock / (sold6 / 6), 1) if sold6 else None, "kind": "num",
             "detail": "Monate, beim Tempo der letzten 6 M" if sold6 else "keine Verkäufe im Price Guide"},
            {"label": "Euer Lager", "value": sum(lt["qty"] or 0 for lt in lots), "kind": "int", "detail": f"{len(lots)} Lots"},
        ],
        "extra": [
            {"title": "Price Guide (BrickLink, 6 Monate verkauft / aktuell im Angebot)",
             "columns": [_col("cond", "Zustand", "text"), _col("sold_times", "Verkäufe", "int"), _col("sold_qty", "Stück verkauft", "int"),
                         _col("sold_qty_avg_price", "Ø je Stück", "money"), _col("sold_min", "min", "money"), _col("sold_max", "max", "money"),
                         _col("stock_lots", "Lots im Angebot", "int"), _col("stock_qty", "Stück im Angebot", "int"),
                         _col("stock_qty_avg_price", "Ø Angebot", "money"), _col("stock_min", "ab", "money")],
             "rows": [{**c, "cond": "neu" if c["cond"] == "N" else "gebraucht"} for c in pg]},
            {"title": "Oft zusammen gekauft (Beziehungsgraph)",
             "columns": [_col("partner", "Teil", "link"), _col("n", "gemeinsame Bestellungen", "int"), _col("lift", "Lift", "factor"),
                         _col("staerke", "Stärke (NPMI)", "pct"), _col("habt", "habt ihr", "text")],
             "rows": nb},
            {"title": "Inhalt (aus euren Set-Inhalten)" if t == "S" else "Kommt vor in (Sets aus euren Set-Inhalten)",
             "columns": [_col("part", "Teil" if t == "S" else "Set", "link"), _col("qty", "Menge", "int")],
             "rows": rel},
            {"title": "Euer Lager",
             "columns": [_col("store", "Shop", "text"), _col("cond", "Zustand", "text"), _col("qty", "Menge", "int"),
                         _col("price", "euer Preis", "money"), _col("mkt_p50", "Markt-Median", "money")],
             "rows": [{**lt, "cond": "neu" if lt["cond"] == "N" else "gebraucht"} for lt in lots]},
        ],
        "note": "Verkäufe = Einzelverkäufe aus dem Ledger (alle Händlerländer); Price Guide = BrickLinks Zusammenfassung "
                "(6 Monate verkauft, aktuelles Angebot).",
        "basis": f"Ledger: Verkäufe der letzten {days} Tage bis zum letzten Abruf dieses Teils", "filters": {},
    }


def _haendler(ctx: Context, p: dict[str, str]) -> dict[str, Any]:
    s = ctx.settings
    countries = {c for c, _l in _countries(ctx)} or {s.shop_country}
    country = p.get("country") if p.get("country") in countries else s.shop_country
    days = _int(p.get("days"), s.market_days, 1, 365)
    idx = haendler.current(ctx)
    if p.get("order"):
        return _haendler_order(ctx, idx, country, p["order"])
    since_t = haendler.since_us(days)
    first, _last, windows = haendler.span(idx, country, since_t) if idx else (None, None, 0)
    st = _cached(["sellers-status"], lambda: sellers.status(ctx), [int(time.time() // 60)])  # 42 state.db-Lesungen: einmal je Minute
    since = f"{haendler.dt(first):%d.%m. %H:%M}" if first else "–"
    home_s = (st.get("plan") or {}).get("home_s")
    every = (f"{round(home_s)} s" if home_s < 120 else f"{home_s / 60:.0f} min") if home_s else f"{s.sellers_interval_minutes} min"
    basis = (f"Händler-Sync seit {since} UTC, {_count(windows)} Fenster (eigenes Land etwa alle {every}, "
             f"übrige mindestens alle {s.sellers_rest_minutes} min) · "
             f"{_count(st['stores'])} Shops in {st['countries']} Ländern · "
             + _cached(["basis", days], lambda: _basis(ctx, days), [int(time.time() // 60)]) + _built(idx))
    note = "" if idx else BUILDING + " "
    if p.get("view") == "vollstaendigkeit":
        return _haendler_cover(ctx, idx, country, since_t, note, basis)
    if (p.get("view") or "bestellungen") == "shops":
        now_qty = ctx.state.seller_qty(country)
        shop_rows = [{**r, "shop": r["name"] or r["username"], "shop_user": r["username"], "qty": (now_qty.get(r["username"]) or (None, None))[1]}
                     for r in (haendler.shops(idx, country, since_t) if idx else [])]
        return {
            "rows": shop_rows, "sort": "sold",
            "columns": [_col("shop", "Shop", "shop"), _col("sold", "Abgänge (Stück)", "int"), _col("drops", "Abgänge (Anzahl)", "int"),
                        _col("added", "Zugänge (Stück)", "int"), _col("qty", "Bestand jetzt", "int"),
                        _col("orders_matched", "Bestellungen eindeutig", "int"), _col("value_matched", "Wert eindeutig", "money")],
            "summary": lambda rows: [
                {"label": "Shops mit Bewegung", "value": len(rows), "kind": "int"},
                {"label": "Abgänge zusammen", "value": sum(r["sold"] for r in rows), "kind": "int",
                 "detail": "Stück, um die die Bestände fielen — Verkäufe, aber auch Umbuchungen und Löschungen"},
            ],
            "note": note + "Abgänge und Zugänge sind Änderungen der angezeigten Stückzahl zwischen zwei Abrufen. Ein Abgang ist meist eine "
                    "Bestellung, kann aber auch eine Inventarkorrektur sein; Zugänge sind Neueinstellungen.",
            "basis": basis, "filters": {},
        }
    columns = [_col("t", "Zeit", "text", facet=False), _col("thumbs", "Teile", "thumbs", False, False),
               _col("buyer", "Käuferland", "text"), _col("lots", "Lots", "int"), _col("units", "Stück", "int"),
               _col("value", "Wert", "money"), _col("status", "Zuordnung", "status", options=list(STATUS.values())),
               _col("shop", "Shop", "shop"),
               _col("candidates", "Kandidaten (Abgang)", "text", False, facet=False), _col("details", "", "link", False, False)]
    if idx is not None and first is not None:
        with idx.db() as db:
            page = _sql_list(db, "orders", "country = ? AND t > ? AND t <= ?", [country, first, _last], columns, p,
                             select=haendler.ORDER_COLS, rows=lambda cur: _order_links(haendler.page_rows(cur, idx), country, days),
                             search="q", default_sort="t", expr={"t": "ts"}, order={"t": "t"},
                             tie="t, buyer", count="status", notnull=("t",))
    else:
        page = {"rows": [], "total": 0, "facets": [], "filters_applied": [], "counts": {}, "sort": "t", "dir": "desc"}
    n = page.pop("counts")
    return {
        **page, "paged": True, "enrich": haendler.thumbs, "columns": columns,
        "summary": [
            {"label": "Bestellungen im Ledger", "value": page["total"], "kind": "int",
             "detail": f"Händler aus {country}, seit Beginn des Händler-Syncs"},
            {"label": "eindeutig zugeordnet", "value": n.get("eindeutig", 0), "kind": "int",
             "detail": "nur ein Shop im Fenster kommt in Frage"},
            {"label": "wahrscheinlich", "value": n.get("wahrscheinlich", 0), "kind": "int",
             "detail": "genau ein Shop verlor genau so viele Teile, andere verloren mehr"},
            {"label": "unsicher", "value": n.get("unsicher", 0), "kind": "int",
             "detail": "mehrere Shops verloren gleich viele Teile im selben Fenster"},
            {"label": "möglich / kein Treffer", "value": n.get("möglich", 0) + n.get("kein Treffer", 0), "kind": "int",
             "detail": "Bestellung im Ledger unvollständig oder Shop nicht bewegt"},
        ],
        "note": note + "Kandidat = Shop, der im Fenster der Bestellung (Zeit zwischen zwei Abrufen seiner Länderseite) um mindestens ihre "
                "Stückzahl fiel. eindeutig = nur ein Kandidat; wahrscheinlich = genau einer fiel um genau ihre Stückzahl, andere um "
                "mehr; unsicher = mehrere passen genau; möglich = nur Kandidaten, die mehr verloren. Shops, deren Abgang schon durch "
                "eindeutige Bestellungen im selben Fenster erklärt ist, fallen als Kandidat weg. Bestellungen erscheinen, sobald der "
                "Ledger ihre Teile nach der Bestellung erneut abgefragt hat.",
        "basis": basis, "filters": {},
    }


# ── Register und Ausführung ──────────────────────────────────────────────────

TOOLS: dict[str, tuple[Callable[[Context], dict[str, Any]], Callable[[Context, dict[str, str]], dict[str, Any]]]] = {
    "lager": (_lager_spec, _lager),
    "nachkaufen": (_nachkaufen_spec, _nachkaufen),
    "crossselling": (_crossselling_spec, _crossselling),
    "partout": (_zerlegen_spec, _zerlegen),
    "haendler": (_haendler_spec, _haendler),
    "shop": (_shop_spec, _shop),
    "teil": (_teil_spec, _teil),
    "umsatz": (_umsatz_spec, _umsatz),
}


def _lower(v: Any) -> str | None:
    return None if v is None else str(v).lower()


def _sql_filter(col: dict[str, Any], expr: str, op: str, raw: str) -> tuple[str, list[Any]] | None:
    """Ein Spaltenfilter (f.<spalte>.<op>=<wert>) als SQL — dieselbe Bedeutung wie `_matches`."""
    if col["kind"] in NUMERIC:
        v = f"coalesce({expr}, 1e308)" if col["kind"] == "days" else expr
        if op == "empty":
            return f"{expr} IS NULL", []
        if op == "notempty":
            return f"{expr} IS NOT NULL", []
        if op == "between":
            lo, _, hi = raw.partition("..")
            a, b = _number(lo), _number(hi)
            return f"{v} IS NOT NULL AND ({v} >= ? OR ? IS NULL) AND ({v} <= ? OR ? IS NULL)", [a, a, b, b]
        x = _number(raw)
        sym = {"gt": ">", "ge": ">=", "lt": "<", "le": "<=", "eq": "=", "ne": "!="}.get(op)
        return (f"{v} {sym} ?", [x]) if x is not None and sym else None
    if col["kind"] not in FACET_KINDS | {"shop", "link"}:
        return None  # Teil-/Bereichs-Spalten gibt es in SQL-Listen nicht
    needle = raw.strip().lower()
    # ASCII-Suchtext: SQLites eingebautes lower() reicht (C statt Python je Zeile, Index bleibt deckend). Abweichen
    # könnte es nur bei „İ“ und dem Kelvin-Zeichen, deren Python-Kleinschreibung ASCII enthält.
    text = f"{'lower' if needle.isascii() else 'pylower'}(coalesce({expr}, ''))"
    return {"empty": (f"trim(coalesce({expr}, '')) = ''", []), "notempty": (f"trim(coalesce({expr}, '')) != ''", []),
            "eq": (f"{text} = ?", [needle]), "ne": (f"{text} != ?", [needle]),
            "starts": (f"substr({text}, 1, length(?)) = ?", [needle, needle]),
            "notcontains": (f"instr({text}, ?) = 0", [needle])}.get(op, (f"instr({text}, ?) > 0", [needle]))


def _sql_list(db: Any, source: str, base: str, args: list[Any], columns: list[dict[str, Any]], p: dict[str, str],
              select: str, rows: Callable[[Any], list[dict[str, Any]]], search: tuple[str, ...] | str, default_sort: str,
              expr: dict[str, str] | None = None, order: dict[str, str] | None = None, tie: str = "",
              count: str | None = None, notnull: tuple[str, ...] = ()) -> dict[str, Any]:
    """Wie run(), aber in SQLite: Suche, Spaltenfilter, Facetten, Zählung, Sortierung und Limit über eine indizierte
    Abfrage; nur die gezeigten Zeilen gehen nach Python. Für Listen mit Zehntausenden Zeilen (Händler), die run()
    je Aufruf in Python filtern müsste. `expr`: Spalte → SQL-Ausdruck für Filter, `order`: für Sortierung,
    `count`: Spalte, deren Werte für die Kennzahlen gezählt werden (Ergebnis in `counts`). `search` als Text: eine Spalte,
    die den Suchtext schon in Kleinbuchstaben enthält. `notnull`: Sortierspalten ohne NULL — ohne den NULL-Vorsatz im
    ORDER BY läuft die Sortierung über den Index und bricht nach `limit` Zeilen ab."""
    expr, order = expr or {}, order or {}
    db.create_function("pylower", 1, _lower, deterministic=True)  # Unicode-genau wie Pythons lower()
    conds: list[tuple[str | None, str, list[Any]]] = [(None, base, list(args))]
    q = (p.get("q") or "").strip().lower()
    if q:
        text = search if isinstance(search, str) else "pylower(" + " || ' ' || ".join(f"coalesce({f}, '')" for f in search) + ")"
        conds.append((None, f"instr({text}, ?) > 0", [q]))
    by_key = {c["key"]: c for c in columns if c.get("filter", True)}
    applied = []
    for k, raw in p.items():
        if not k.startswith("f.") or k.count(".") < 2:
            continue
        _, key, op = k.split(".", 2)
        col = by_key.get(key)
        if col is None:
            continue
        sql = _sql_filter(col, expr.get(key, key), op, raw)
        if sql:
            conds.append((key, *sql))
        applied.append({"key": key, "op": op, "value": raw})

    def where(skip: str | None = None) -> tuple[str, list[Any]]:
        use = [c for c in conds if c[0] is None or c[0] != skip]
        return " AND ".join(f"({c[1]})" for c in use), [a for c in use for a in c[2]]

    w, wa = where()
    counts: dict[Any, int] = {}
    if count:
        counts = dict(db.execute(f"SELECT {expr.get(count, count)}, count(*) FROM {source} WHERE {w} GROUP BY 1", wa).fetchall())
        total = sum(counts.values())
    else:
        total = db.execute(f"SELECT count(*) FROM {source} WHERE {w}", wa).fetchone()[0]
    facets = []
    for col in columns:
        key = col["key"]
        if col.get("facet") is False or not col.get("filter", True) or (col["kind"] not in FACET_KINDS and not col.get("options")):
            continue
        e = expr.get(key, key)
        if key == count and not any(c[0] == key for c in conds):
            got = counts
        else:
            fw, fa = where(skip=key)
            got = dict(db.execute(f"SELECT {e}, count(*) FROM {source} WHERE {fw} GROUP BY 1", fa).fetchall())
        sub = sum(got.values())
        values = {str(v): n for v, n in got.items() if v not in (None, "")}
        if col.get("options"):
            vals = [[v, values.get(v, 0)] for v in col["options"]]
        elif 2 <= len(values) <= FACET_MAX and (col.get("facet") or len(values) * 2 <= sub):
            vals = [[v, n] for v, n in sorted(values.items(), key=lambda kv: (-kv[1], kv[0]))]
        else:
            continue
        facets.append({"key": key, "label": col["label"], "values": vals, "total": sub, "selected": p.get(f"f.{key}.eq", "")})
    keys = {c["key"]: c for c in columns if c.get("sort")}
    sort = p.get("sort") if p.get("sort") in keys else default_sort
    desc = p.get("dir", "desc") != "asc"
    col = keys.get(sort) or {"kind": "num"}
    se = order.get(sort) or (expr.get(sort, sort) if col["kind"] in NUMERIC else f"pylower({expr.get(sort, sort)})")
    limit = _int(p.get("limit"), 200, 1, 2000)
    nulls = "" if sort in notnull else f"({se}) IS NULL, "
    cur = db.execute(f"SELECT {select} FROM {source} WHERE {w} ORDER BY {nulls}{se} {'DESC' if desc else 'ASC'}"
                     + (f", {tie}" if tie else "") + " LIMIT ?", [*wa, limit])
    return {"rows": rows(cur), "total": total, "facets": facets, "filters_applied": applied, "counts": counts,
            "sort": sort, "dir": "desc" if desc else "asc"}


def wanted_list_xml(rows: list[dict[str, Any]]) -> bytes:
    """BrickLink-Wanted-List-XML (Upload: My Wanted Lists → Upload): je Zeile Typ, Nr., Farbe, Menge; Zustand egal."""
    def x(v: Any) -> str:
        return html.escape(str(v), quote=False)
    items = "".join(
        f"<ITEM><ITEMTYPE>{x(r['item_type'])}</ITEMTYPE><ITEMID>{x(r['item_no'])}</ITEMID><COLOR>{int(r.get('color_id') or 0)}</COLOR>"
        f"<MINQTY>{int(r.get('suggest_qty') or 1)}</MINQTY><CONDITION>X</CONDITION><NOTIFY>N</NOTIFY></ITEM>"
        for r in rows if r.get("item_type") and r.get("item_no"))
    return f"<INVENTORY>{items}</INVENTORY>\n".encode()


def spec(ctx: Context, name: str) -> dict[str, Any]:
    return {"name": name, **TOOLS[name][0](ctx)}


def specs(ctx: Context) -> list[dict[str, Any]]:
    return [spec(ctx, n) for n in TOOLS]


# Spaltenfilter (für jede Spalte jedes Werkzeugs): Parameter f.<spalte>.<op>=<wert>, mehrere
# kombiniert mit UND. Zahlen: gt ge lt le eq ne between (a..b) empty notempty; Text und Teil: contains
# notcontains eq ne starts empty notempty. „Tage bis leer" ohne Wert (keine Nachfrage) zählt als unendlich.
NUMERIC = {"money", "int", "num", "pct", "factor", "trend", "days"}
TEXT_FIELDS = ("item_no", "name", "color")


def _number(text: str) -> float | None:
    """Zahl aus der Eingabe, deutsch oder englisch: „1.234,5“, „1234.5“, „3“."""
    t = str(text).strip().replace(" ", "").replace("€", "").replace("%", "").replace("×", "").replace("x", "")
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    try:
        return float(t)
    except ValueError:
        return None


def _matches(row: dict[str, Any], col: dict[str, Any], op: str, raw: str) -> bool:
    kind, key = col["kind"], col["key"]
    if kind in NUMERIC:
        v = row.get(key)
        if op == "empty":
            return v is None
        if op == "notempty":
            return v is not None
        if v is None:
            if kind != "days":
                return False
            v = float("inf")
        if op == "between":
            lo, _, hi = raw.partition("..")
            a, b = _number(lo), _number(hi)
            return (a is None or v >= a) and (b is None or v <= b)
        x = _number(raw)
        if x is None:
            return True  # unlesbare Eingabe filtert nichts weg
        return {"gt": v > x, "ge": v >= x, "lt": v < x, "le": v <= x, "eq": v == x, "ne": v != x}.get(op, True)
    text = (" ".join(str(row.get(k) or "") for k in TEXT_FIELDS) if kind == "item" else str(row.get(key) or "")).lower()
    needle = raw.strip().lower()
    if op == "empty":
        return not text.strip()
    if op == "notempty":
        return bool(text.strip())
    if op == "eq":
        return (str(row.get("item_no") or "").lower() if kind == "item" else text) == needle
    if op == "ne":
        return (str(row.get("item_no") or "").lower() if kind == "item" else text) != needle
    if op == "starts":
        return (str(row.get("item_no") or "").lower() if kind == "item" else text).startswith(needle)
    if op == "notcontains":
        return needle not in text
    return needle in text


def _column_filters(rows: list[dict[str, Any]], columns: list[dict[str, Any]], p: dict[str, str]) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    by_key = {c["key"]: c for c in columns if c.get("filter", True)}
    applied = []
    for k, raw in p.items():
        if not k.startswith("f.") or k.count(".") < 2:
            continue
        _, key, op = k.split(".", 2)
        col = by_key.get(key)
        if col is None:
            continue  # Spalte gibt es in dieser Ansicht nicht
        rows = [r for r in rows if _matches(r, col, op, raw)]
        applied.append({"key": key, "op": op, "value": raw})
    return rows, applied


FACET_MAX = 40  # mehr verschiedene Werte → kein Schnellfilter (dann über „+ Filter“)
FACET_KINDS = {"text", "status"}  # Shop-Namen: dafür gibt es die Shopseite


def _facets(rows: list[dict[str, Any]], columns: list[dict[str, Any]], p: dict[str, str]) -> list[dict[str, Any]]:
    """Schnellfilter je Spalte mit Anzahl. Gezählt wird über die Zeilen, die alle ANDEREN Filter
    durchlassen (übliche Facetten-Logik); gewählt wird über denselben Spaltenfilter f.<spalte>.eq."""
    out = []
    for col in columns:
        key = col["key"]
        if col.get("facet") is False or not col.get("filter", True) or (col["kind"] not in FACET_KINDS and not col.get("options")):
            continue
        sub, _ = _column_filters(rows, columns, {k: v for k, v in p.items() if not k.startswith(f"f.{key}.")})
        counts = Counter(str(r[key]) for r in sub if r.get(key) not in (None, ""))
        if col.get("options"):
            values = [[v, counts.get(v, 0)] for v in col["options"]]
        elif 2 <= len(counts) <= FACET_MAX and (col.get("facet") or len(counts) * 2 <= len(sub)):
            values = [[v, n] for v, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        else:
            continue
        out.append({"key": key, "label": col["label"], "values": values, "total": len(sub), "selected": p.get(f"f.{key}.eq", "")})
    return out


def _sort_key(v: Any) -> tuple:
    return (v is None, v if not isinstance(v, str) else v.lower())


def run(ctx: Context, name: str, params: dict[str, str] | None = None) -> dict[str, Any]:
    """Werkzeug ausführen: Ergebnis filtern (Suche, Shop, Zustand), sortieren, kürzen."""
    p = {k: v for k, v in (params or {}).items() if v not in (None, "")}
    if p.get("store") not in {st.slug for st in ctx.settings.bl.stores}:
        p.pop("store", None)  # unbekannter Shop = alle (und nie ungeprüft in SQL)
    sp = spec(ctx, name)
    for c in sp["controls"]:
        if c["default"] is not None:
            p.setdefault(c["key"], c["default"])
    res = TOOLS[name][1](ctx, p)
    if res.pop("paged", False):
        # Suche, Spaltenfilter, Facetten, Zählung, Sortierung und Limit hat das Werkzeug schon in SQL erledigt (_sql_list).
        enrich = res.pop("enrich", None)
        res.pop("filters", None)
        if enrich:
            enrich(res["rows"])
        return {"name": name, "title": sp["title"], **res, "params": p, "currency": ctx.settings.currency}
    rows = res.pop("rows")
    # Katalognamen kommen von BrickLink HTML-kodiert („&#40;“) — einmal zentral lesbar machen.
    for r in rows:
        n = r.get("name")
        if isinstance(n, str) and "&" in n:
            r["name"] = html.unescape(n)
    for key, field in (res.pop("filters", None) or {}).items():
        if p.get(key):
            rows = [r for r in rows if r.get(field) == p[key]]
    q = (p.get("q") or "").strip().lower()
    if q:
        rows = [r for r in rows if q in " ".join(str(r.get(k) or "") for k in ("item_no", "name", "color", "shop", "month", "buyer", "candidates")).lower()]
    res["facets"] = _facets(rows, res["columns"], p)
    rows, applied = _column_filters(rows, res["columns"], p)
    res["filters_applied"] = applied
    if callable(res.get("summary")):
        res["summary"] = res["summary"](rows)
    keys = {c["key"] for c in res["columns"] if c.get("sort")}
    sort = p.get("sort") if p.get("sort") in keys else res.get("sort")
    desc = p.get("dir", "desc") != "asc"
    if sort:
        present = [r for r in rows if r.get(sort) is not None]
        rows = sorted(present, key=lambda r: _sort_key(r.get(sort)), reverse=desc) + [r for r in rows if r.get(sort) is None]
    limit = _int(p.get("limit"), 200, 1, 2000)
    shown = rows[:limit]
    enrich = res.pop("enrich", None)
    if enrich:
        enrich(shown)
    return {"name": name, "title": sp["title"], **res, "sort": sort, "dir": "desc" if desc else "asc",
            "total": len(rows), "rows": shown, "params": p, "currency": ctx.settings.currency}

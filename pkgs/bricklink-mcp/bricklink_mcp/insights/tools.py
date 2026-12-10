"""MCP-Tools über die Insights-DB („was verkauft sich, was nachkaufen, was liegt").

Registriert sich auf dem FastMCP-Objekt aus server.py (`register(...)`), damit
server.py nur ein paar Zeilen für Start und Anbindung braucht. Alle Tools lesen aus
der lokalen DB und kosten KEIN API-Kontingent — außer `item_insights` mit
`fetch_market=True`, wenn Marktdaten fehlen (2 Requests je Farbe/Zustand).
"""

from __future__ import annotations

import os
import time
from datetime import date, timedelta
from typing import Any, Callable

from fastmcp.exceptions import ToolError

from . import db as idb
from . import query
from .score import components, load_anchors, market_score, recompute

SIGNALS = tuple(query.FLAG_TEXT)


def register(
    mcp,
    *,
    db_path: str,
    collector,
    resolve: Callable[..., Any],
    stamp: Callable[[Any, dict], dict],
    catalog,
    wrap: Callable[..., Any],
) -> dict[str, Callable[..., Any]]:
    """Tools registrieren; gibt sie zusätzlich als dict zurück (für Tests)."""
    def _open():
        if not os.path.exists(db_path):
            raise ToolError("Die Insights-Datenbank wird gerade zum ersten Mal aufgebaut — in ein paar Minuten nochmal.")
        return idb.connect(db_path)

    def _type(item_type: str | None) -> str | None:
        if not item_type:
            return None
        t = item_type.strip().upper()
        t = idb.API_TO_TYPE.get(t, t[:1])
        if t not in idb.TYPE_TO_API:
            raise ToolError(f"Unbekannter Item-Typ {item_type!r} (P=Teil, S=Set, M=Minifig, …)")
        return t

    def _color(color: str | int | None) -> int | None:
        if color is None or color == "":
            return None
        if isinstance(color, int) or str(color).strip().isdigit():
            return int(color)
        hits = catalog.colors(str(color))
        exact = [c for c in hits if c["name"].lower() == str(color).strip().lower()]
        pick = exact or hits
        if not pick:
            raise ToolError(f"Farbe {color!r} nicht gefunden (catalog_colors zeigt die Liste)")
        return int(pick[0]["id"])

    @mcp.tool
    def sales_top(
        store: str | None = None,
        metric: str = "qty",
        days: int = 365,
        item_type: str | None = None,
        color: str | None = None,
        limit: int = 10,
        in_stock: bool | None = None,
    ) -> dict[str, Any]:
        """Rangliste der Teile eines Shops — DIE Antwort auf „was verkauft sich am besten".

        metric:
          qty      verkaufte Stück im Zeitraum `days` (Standard)
          orders   in wie vielen Bestellungen (robuster als Stück: eine Großbestellung zählt einmal)
          revenue  Umsatz im Zeitraum (Menge × Positionspreis, ohne Versand)
          score    Gesamt-Score 0–100 (eigener Absatz + Marktnachfrage + Sell-Through + Umsatz/Verkauf)
          velocity zeitgewichteter eigener Absatz (Halbwertszeit 180 Tage)
          market_demand  BrickLink-weit am häufigsten verkauft (6 Monate), nur Teile mit Marktdaten
          sell_through   BrickLink-weit am schnellsten abverkauft (verkauft ÷ verkauft+angeboten)
        item_type: P/S/M… oder PART/SET/MINIFIG; color: Name oder ID; in_stock: nur (nicht) vorrätige.
        Kostet kein API-Kontingent.
        """
        api = resolve(store)
        db = _open()
        try:
            res = query.ranking(
                db, api.store.slug, metric=metric, days=days, item_type=_type(item_type),
                color_id=_color(color), limit=limit, in_stock=in_stock,
            )
        finally:
            db.close()
        return stamp(api, res)

    @mcp.tool
    def item_insights(
        item_no: str,
        item_type: str = "P",
        color: str | None = None,
        store: str | None = None,
        fetch_market: bool = True,
    ) -> dict[str, Any]:
        """Alles zu EINEM Teil: Score, eigene Verkäufe (30/90/365 Tage, gesamt, letzter
        Verkauf), Lager und Reichweite, Markt (6 Monate: Verkäufe, Stück, Ø-Preis,
        Angebot, Sell-Through, Monate Vorrat, Trend), Preisposition und Signale —
        pro Farbe und Zustand. Fehlen Marktdaten oder sind sie älter als 24 h, werden sie
        bei fetch_market=True geholt (2 API-Requests je Farbe/Zustand, max. 4 Kombinationen).
        """
        api = resolve(store)
        t = _type(item_type) or "P"
        cid = _color(color)
        fetched = []
        if fetch_market and collector is not None:
            db = _open()
            try:
                if t != "P":
                    combos = [(0, "N"), (0, "U")]
                elif cid is not None:
                    combos = [(cid, "N"), (cid, "U")]
                else:
                    combos = [
                        (r[0], r[1])
                        for r in db.execute(
                            """SELECT color_id, cond FROM item_stats WHERE store=? AND item_type=? AND item_no=?
                               AND (qty_all > 0 OR stock_qty > 0) ORDER BY velocity DESC, stock_qty DESC LIMIT 2""",
                            (api.store.slug, t, item_no),
                        )
                    ]
                cutoff = time.time() - 24 * 3600
                todo = [
                    (c, cond) for c, cond in combos
                    if not (row := db.execute(
                        "SELECT fetched_at FROM market WHERE item_type=? AND item_no=? AND color_id=? AND cond=?",
                        (t, item_no, c, cond)).fetchone()) or row[0] < cutoff
                ]
            finally:
                db.close()
            for c, cond in todo[:4]:
                try:
                    wrap(collector.fetch_market, t, item_no, c, cond)
                    fetched.append({"color_id": c, "cond": cond})
                except ToolError as exc:
                    fetched.append({"color_id": c, "cond": cond, "error": str(exc)})
            if any("error" not in f for f in fetched):
                db = _open()
                try:
                    recompute(db, api.store.slug)
                finally:
                    db.close()
        db = _open()
        try:
            detail = query.item_detail(db, api.store.slug, t, item_no)
        finally:
            db.close()
        if detail["name"] is None:
            hit = catalog.search(query=item_no, limit=1) if hasattr(catalog, "search") else []
            if hit and hit[0].get("item_no") == item_no:
                detail["name"] = hit[0].get("name")
        if cid is not None:
            detail["variants"] = [v for v in detail["variants"] if v["color_id"] == cid] or detail["variants"]
        detail["market_fetched_now"] = fetched
        detail["hint"] = (
            "Score 0–100: ≥65 läuft gut, 40–64 mittel, <40 schwach. score_basis zeigt, worauf er "
            "beruht (both/own/market). sell_through = verkauft ÷ (verkauft + angeboten), 6 Monate."
        )
        return stamp(api, detail)

    @mcp.tool
    def insights_signals(
        signal: str = "nachkaufen",
        store: str | None = None,
        limit: int = 20,
        order: str = "score",
    ) -> dict[str, Any]:
        """Teile mit einem Handlungs-Signal:
          nachkaufen   verkauft sich (≥3 Bestellungen/Jahr), Lager reicht < 45 Tage
          ausverkauft  verkauft sich (≥2 Bestellungen/Jahr), Lager 0
          ladenhueter  im Lager, > 1 Jahr kein Verkauf (order="value": nach gebundenem Warenwert)
          marktrenner  BrickLink-weit stark gefragt und schnell abverkauft, aber nicht im Lager
          teuer        eigener Preis ≥ 140 % des Markt-Ø (verkauft, 6 Monate)
          guenstig     eigener Preis ≤ 70 % des Markt-Ø
        order: score | velocity | value | age. Kostet kein API-Kontingent.
        """
        if signal not in SIGNALS:
            raise ToolError(f"Unbekanntes Signal {signal!r}. Möglich: {', '.join(SIGNALS)}")
        api = resolve(store)
        db = _open()
        try:
            res = query.flagged(db, api.store.slug, signal, limit=limit, order=order)
        finally:
            db.close()
        return stamp(api, res)

    @mcp.tool
    def sales_trends(store: str | None = None, limit: int = 15) -> dict[str, Any]:
        """Eigene Aufsteiger und Absteiger: Bestellungen der letzten 90 Tage gegen die
        275 Tage davor (Tagesrate, nur Teile mit ≥3 Bestellungen im Jahr)."""
        api = resolve(store)
        db = _open()
        try:
            res = query.own_trends(db, api.store.slug, limit=limit)
        finally:
            db.close()
        return stamp(api, res)

    @mcp.tool
    def sales_overview(store: str | None = None, months: int = 12) -> dict[str, Any]:
        """Kennzahlen des Shops: Bestellungen, Umsatz und Ø-Warenkorb pro Monat, Aufteilung
        nach Item-Typ, Top-Farben, Lagerwert, Anzahl Signale (nachkaufen/ladenhueter/…)
        und wie aktuell die Daten sind."""
        api = resolve(store)
        db = _open()
        try:
            res = query.overview(db, api.store.slug, months=months)
        finally:
            db.close()
        return stamp(api, res)

    @mcp.tool
    def partout_check(set_no: str, store: str | None = None, condition: str = "U") -> dict[str, Any]:
        """Lohnt sich ein Set zum Ausschlachten — gemessen an DEINEN Verkäufen?

        Holt die Teileliste (1 API-Request, 30 Tage gecacht) und bewertet jede Position
        mit den eigenen Verkäufen und, falls vorhanden, Marktdaten: wie viele Teile
        verkaufen sich bei dir, geschätzter Wert (eigener Ø-Preis, sonst Markt-Ø) und die
        Teile mit dem besten Score. Fehlende Marktdaten werden NICHT nachgeladen.
        """
        api = resolve(store, for_catalog=True)
        if "-" not in set_no:
            set_no = f"{set_no}-1"
        entries = wrap(api.subsets, "SET", set_no, False, False)
        cond = (condition or "U")[:1].upper()
        db = _open()
        try:
            colors = {r[0]: r[1] for r in db.execute("SELECT id, name FROM colors")} if \
                db.execute("SELECT name FROM sqlite_master WHERE name='colors'").fetchone() else {}
            rows = []
            anchors = None
            for group in entries or []:
                for e in group.get("entries", []):
                    item = e.get("item") or {}
                    t = idb.API_TO_TYPE.get((item.get("type") or "").upper(), "P")
                    no, cid, qty = str(item.get("no")), int(e.get("color_id") or 0), int(e.get("quantity") or 0)
                    s = db.execute(
                        "SELECT * FROM item_stats WHERE store=? AND item_type=? AND item_no=? AND color_id=? AND cond=?",
                        (api.store.slug, t, no, cid, cond),
                    ).fetchone()
                    m = db.execute(
                        "SELECT * FROM market WHERE item_type=? AND item_no=? AND color_id=? AND cond=?",
                        (t, no, cid, cond),
                    ).fetchone()
                    market_unit = (m["sold_avg"] if m["sold_avg"] is not None else m["sold_qty_avg"]) if m else None
                    unit = (s["avg_price_365"] if s and s["avg_price_365"] else None) or market_unit
                    if s is not None:
                        sc = s["score"]
                    elif m is not None:
                        anchors = anchors or load_anchors(db)
                        sc = round(market_score(components(m, anchors)), 1)
                    else:
                        sc = None
                    rows.append({
                        "item_type": t, "item_no": no, "name": item.get("name"), "color": colors.get(cid),
                        "qty": qty, "score": sc,
                        "own_orders_365": s["orders_365"] if s else 0, "own_qty_365": s["qty_365"] if s else 0,
                        "stock_qty": s["stock_qty"] if s else 0,
                        "unit_value": round(unit, 4) if unit else None,
                        "value": round(unit * qty, 2) if unit else None,
                    })
        finally:
            db.close()
        lots = len(rows)
        selling = [r for r in rows if r["own_orders_365"]]
        valued = [r for r in rows if r["value"] is not None]
        res = {
            "set": set_no,
            "condition": cond,
            "lots": lots,
            "pieces": sum(r["qty"] for r in rows),
            "lots_sold_by_you_365d": len(selling),
            "share_lots_selling": round(len(selling) / lots, 2) if lots else None,
            "estimated_value": round(sum(r["value"] for r in valued), 2),
            "lots_valued": len(valued),
            "lots_with_score": sum(1 for r in rows if r["score"] is not None),
            "already_in_stock_lots": sum(1 for r in rows if r["stock_qty"]),
            "best_parts": sorted(rows, key=lambda r: (r["score"] or 0, r["own_orders_365"]), reverse=True)[:15],
            "hint": "Faustregel Part-Out: Wert ≥ 2,5–3 × Einkaufspreis. Wert = eigener Ø-Preis (365 Tage), sonst Markt-Ø pro Verkauf (6 Monate).",
        }
        return stamp(api, res)

    @mcp.tool
    def insights_status(store: str | None = None) -> dict[str, Any]:
        """Wie aktuell ist die Insights-Datenbank? Sync-Alter von Bestellungen/Inventar,
        Anzahl Teile mit Marktdaten, offene Abrufe, letzte Fehler."""
        api = resolve(store)
        db = _open()
        try:
            res = query.freshness(db, api.store.slug)
            res["recent_errors"] = [
                dict(r) for r in db.execute(
                    "SELECT ts, kind, detail FROM sync_log WHERE ok=0 AND store=? ORDER BY ts DESC LIMIT 5",
                    (api.store.slug,),
                )
            ]
            res["queue_failed"] = db.execute(
                "SELECT COUNT(*) FROM fetch_queue WHERE attempts >= 3"
            ).fetchone()[0]
        finally:
            db.close()
        return stamp(api, res)

    return {
        "sales_top": sales_top,
        "item_insights": item_insights,
        "insights_signals": insights_signals,
        "sales_trends": sales_trends,
        "sales_overview": sales_overview,
        "partout_check": partout_check,
        "insights_status": insights_status,
    }

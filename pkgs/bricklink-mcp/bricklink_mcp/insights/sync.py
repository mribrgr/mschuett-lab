"""Sammler: hält die Insights-Datenbank aktuell. Läuft als Thread im MCP-Prozess.

Warum im MCP-Prozess: nur der hat die Store-Credentials und führt das Tageskontingent
(state.db). Die Insights-API für die Browser-Erweiterung bekommt KEINE Credentials —
sie liest die Datenbank und legt Wünsche in `fetch_queue` ab, abgearbeitet wird hier.

Quellen und Kosten:
  * Bestellungen: Store API. `GET /orders` (2 Requests: offen + abgelegt) liefert alle
    Kopfzeilen, Positionen nur für Bestellungen, die neu sind oder sich geändert haben
    (1 Request je Bestellung). Danach kostet ein Durchlauf ~2–5 Requests.
    Der Web-Export wäre kostenlos, hängt aber am 30-Tage-Web-Token — der Sync soll
    weiterlaufen, wenn das wieder abläuft (am 2026-11-28 war es seit zwei Monaten tot).
  * Inventar: `GET /inventories` — 1 Request für alle ~12.700 Lots. Der Web-Export
    ergänzt `DATELASTSOLD`, wenn ein Web-Token da ist (optional).
  * Markt: Preis-Guide `sold` + `stock` je Item/Farbe/Zustand = 2 Requests. Das ist der
    teure Teil, deshalb mit eigenem Tagesbudget und Prioritäten. Den MASSEN-Abruf über
    Lager und Verkäufe macht bricklink-data (eigenes Budget aus modules/_bricklink.nix,
    gleiche Consumer-Keys); hier nur On-Demand und ein kleiner Fallback-Crawl:
      100  Erweiterung/Chat fragt gerade danach (Detailseite offen)
       60  eigene Verkäufe der letzten 365 Tage, Daten älter als 7 Tage
       40  im Lager, Daten älter als 30 Tage
    ⚠️ NICHT über StoreApi.price_guide: der cached die Rohantwort in state.db, und die
    ist bei gängigen Teilen 3 MB groß (3023 schwarz: 19.000 Einzelverkäufe).
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

from . import db as idb
from .query import ensure_names
from .score import compute_anchors, recompute, store_anchors

log = logging.getLogger("bricklink-mcp.insights")

EU = {
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE",
    "IT", "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE",
}
SOLD_WINDOW_DAYS = 183


# Nichts löschen (Vorgabe 2026-11-29): ein Neuabruf ergänzt die Monatsreihe. Ein Monat wird
# nur ersetzt, wenn der neue Wert nicht kleiner ist — Verkäufe eines Monats wachsen nur; kleiner
# wird er bloß, wenn das 6-Monats-Fenster ihn anschneidet (dann gilt der ältere, vollere Wert).
MONTHLY_KEEP_MAX = (
    "ON CONFLICT(item_type, item_no, color_id, cond, month) DO UPDATE SET "
    "times=excluded.times, qty=excluded.qty, revenue=excluded.revenue "
    "WHERE excluded.times >= market_monthly.times"
)


def _iso_day(value: str | None) -> str | None:
    """Datum (YYYY-MM-DD) aus BrickLinks Zeitangaben. Reine Daten und Zeiten ohne Zone gelten
    als UTC — sonst schöbe die lokale Zone (CET) Mitternacht auf den Vortag."""
    if not value:
        return None
    if len(value) == 10:
        return value
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value[:10]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).date().isoformat()


def _http_json(url: str) -> dict[str, Any]:
    import json
    import urllib.request

    with urllib.request.urlopen(url, timeout=60) as resp:
        return json.loads(resp.read())


def _f(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class Collector:
    """Ein Sammler für alle Shops. `apis`/`webs` sind die Instanzen aus server.py."""

    def __init__(
        self,
        path: str,
        apis: dict[str, Any],
        webs: dict[str, Any] | None = None,
        market_store: str | None = None,
        crawl_budget: int = 150,
        ondemand_budget: int = 500,
        quota_reserve: int = 300,
        usage: Callable[[str], dict[str, Any]] | None = None,
        catalog_path: str | None = None,
        feed_url: str | None = None,
        data_url: str | None = None,
    ) -> None:
        self.path = path
        self.catalog_path = catalog_path
        self.feed_url = (feed_url or "").rstrip("/") or None
        # bricklink-data als EINZIGE BrickLink-Quelle fürs Lesen (ein Kontingent für beide Dienste):
        # Bestellungen, Inventar und On-Demand-Marktdaten kommen dann von dort.
        self.data_url = (data_url or "").rstrip("/") or None
        self.apis = apis
        self.webs = webs or {}
        self.market_store = market_store or next(
            (slug for slug, api in apis.items() if api.store.usable), None
        )
        self.crawl_budget = crawl_budget
        self.ondemand_budget = ondemand_budget
        # So viele Requests bleiben im Tagesbudget IMMER für den Chat übrig.
        self.quota_reserve = quota_reserve
        self._usage = usage
        self._wake = threading.Event()

    # ── Hilfen ────────────────────────────────────────────────────────────
    def _db(self):
        return idb.connect(self.path)

    def wake(self) -> None:
        """Von außen (MCP-Tool) aufwecken, z.B. nach einer On-Demand-Anforderung."""
        self._wake.set()

    # Tagesverbrauch in der DB, nicht im Speicher: sonst gäbe jeder Pod-Neustart das
    # Tagesbudget neu frei (am 2026-11-29 nach zwei Deploys 300 statt 150 Crawl-Requests).
    def _spent_get(self, kind: str) -> int:
        db = self._db()
        try:
            return int(idb.meta_get(db, f"spent:{date.today().isoformat()}:{kind}", "0") or 0)
        finally:
            db.close()

    def _spend(self, kind: str, n: int) -> None:
        key = f"spent:{date.today().isoformat()}:{kind}"
        db = self._db()
        try:
            with idb.tx(db):
                idb.meta_set(db, key, str(int(idb.meta_get(db, key, "0") or 0) + n))
        finally:
            db.close()

    def _budget_left(self, kind: str) -> int:
        limit = self.ondemand_budget if kind == "ondemand" else self.crawl_budget
        left = limit - self._spent_get(kind)
        if self._usage and self.market_store and not self.data_url:
            u = self._usage(self.market_store)
            left = min(left, u["remaining"] - self.quota_reserve)
        return left

    # ── Bestellungen ──────────────────────────────────────────────────────
    def sync_orders(self, store: str) -> dict[str, Any]:
        if self.data_url:
            return self._sync_orders_central(store)
        api = self.apis[store]
        if not api.store.usable:
            return {"store": store, "skipped": "keine API-Credentials"}
        heads: list[dict] = []
        for filed in (False, True):
            heads.extend(api.orders(direction="in", filed=filed))
        db = self._db()
        known = {
            r["order_id"]: (r["status"], r["items_state"])
            for r in db.execute("SELECT order_id, status, items_state FROM orders WHERE store=?", (store,))
        }
        fetched = 0
        now = int(time.time())
        for h in heads:
            oid = str(h.get("order_id"))
            status = (h.get("status") or "").upper()
            prev = known.get(oid)
            if prev and prev[0] == status and prev[1] in ("ok", "purged"):
                continue
            cost = h.get("cost") or {}
            row = (
                store, oid, _iso_day(h.get("date_ordered")) or "", status,
                h.get("unique_count"), h.get("total_count"),
                _f(cost.get("subtotal")), cost.get("currency_code"), "api",
            )
            items: list[tuple] = []
            items_state = "missing"
            if status == "PURGED":
                items_state = "purged"
            elif prev is None or prev[1] != "ok":
                try:
                    batches = api.order_items(int(oid))
                    fetched += 1
                    line = 0
                    for batch in batches or []:
                        for it in batch:
                            item = it.get("item") or {}
                            items.append(
                                (
                                    store, oid, line,
                                    idb.API_TO_TYPE.get((item.get("type") or "").upper(), (item.get("type") or "?")[:1]),
                                    str(item.get("no")),
                                    int(it.get("color_id") or 0),
                                    (it.get("new_or_used") or "U")[:1].upper(),
                                    int(it.get("quantity") or 0),
                                    _f(it.get("unit_price_final")) or _f(it.get("unit_price")) or 0.0,
                                )
                            )
                            line += 1
                    items_state = "ok"
                except Exception as exc:  # noqa: BLE001 - eine kaputte Bestellung stoppt den Rest nicht
                    log.warning("Positionen für Bestellung %s nicht ladbar: %s", oid, exc)
            else:
                items_state = prev[1]
            with idb.tx(db):
                db.execute(
                    """INSERT INTO orders(store, order_id, order_date, status, lots, items, subtotal,
                                          currency, source, items_state, updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(store, order_id) DO UPDATE SET
                         status=excluded.status, order_date=excluded.order_date,
                         lots=excluded.lots, items=excluded.items, subtotal=excluded.subtotal,
                         currency=excluded.currency,
                         items_state=CASE WHEN orders.items_state='ok' THEN 'ok' ELSE excluded.items_state END,
                         updated_at=excluded.updated_at""",
                    (*row, items_state, now),
                )
                if items:
                    db.execute("DELETE FROM order_items WHERE store=? AND order_id=?", (store, oid))
                    db.executemany("INSERT INTO order_items VALUES(?,?,?,?,?,?,?,?,?)", items)
        result = {"store": store, "orders": len(heads), "items_fetched": fetched}
        with idb.tx(db):
            idb.log_sync(db, store, "orders", True, str(result))
            idb.meta_set(db, f"orders_synced:{store}", str(int(time.time())))
        db.close()
        return result

    def import_orders_export(self, store: str, orders: list[dict[str, Any]]) -> int:
        """Bestellungen aus dem Web-Export (parse_orders) übernehmen — nur solche, deren
        Positionen über die API NICHT zu bekommen waren (missing/purged/unbekannt)."""
        db = self._db()
        have_ok = {
            r[0] for r in db.execute("SELECT order_id FROM orders WHERE store=? AND items_state='ok'", (store,))
        }
        n = 0
        now = int(time.time())
        with idb.tx(db):
            for o in orders:
                oid = str(o.get("orderid") or "")
                if not oid or oid in have_ok:
                    continue
                items = o.get("items") or []
                if not items:
                    continue
                status = (o.get("orderstatus") or "COMPLETED").upper()
                db.execute(
                    """INSERT INTO orders(store, order_id, order_date, status, lots, items, subtotal,
                                          currency, source, items_state, updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(store, order_id) DO UPDATE SET items_state='ok', source='export',
                         updated_at=excluded.updated_at""",
                    (
                        store, oid, o.get("order_date") or "", status if status != "PURGED" else "COMPLETED",
                        len(items), o.get("items_total"), _f(o.get("ordertotal")),
                        o.get("basecurrencycode"), "export", "ok", now,
                    ),
                )
                db.execute("DELETE FROM order_items WHERE store=? AND order_id=?", (store, oid))
                for line, it in enumerate(items):
                    db.execute(
                        "INSERT INTO order_items VALUES(?,?,?,?,?,?,?,?,?)",
                        (
                            store, oid, line, (it.get("itemtype") or "P")[:1].upper(),
                            str(it.get("itemid")), int(_f(it.get("color")) or 0),
                            (it.get("condition") or "U")[:1].upper(),
                            int(_f(it.get("qty")) or 0), _f(it.get("price")) or 0.0,
                        ),
                    )
                n += 1
        db.close()
        return n

    # ── Inventar ──────────────────────────────────────────────────────────
    def sync_inventory(self, store: str, export_lots: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        if self.data_url:
            return self._sync_inventory_central(store)
        api = self.apis[store]
        if not api.store.usable:
            return {"store": store, "skipped": "keine API-Credentials"}
        lots = api.inventories()
        last_sold = {}
        for lot in export_lots or []:
            if lot.get("lotid") and lot.get("date_last_sold"):
                last_sold[str(lot["lotid"])] = lot["date_last_sold"]
        rows = []
        for lot in lots:
            item = lot.get("item") or {}
            lid = str(lot.get("inventory_id"))
            stockroom = ""
            if lot.get("is_stock_room"):
                stockroom = str(lot.get("stock_room_id") or "A")
            rows.append(
                (
                    store, lid,
                    idb.API_TO_TYPE.get((item.get("type") or "").upper(), (item.get("type") or "?")[:1]),
                    str(item.get("no")), int(lot.get("color_id") or 0),
                    (lot.get("new_or_used") or "U")[:1].upper(), int(lot.get("quantity") or 0),
                    _f(lot.get("unit_price")), _iso_day(lot.get("date_created")),
                    last_sold.get(lid), stockroom, (lot.get("remarks") or "")[:200],
                )
            )
        today = date.today().isoformat()
        daily: dict[tuple, list[int]] = defaultdict(lambda: [0, 0])
        for r in rows:
            d = daily[(r[2], r[3], r[4], r[5])]
            d[0] += r[6]
            d[1] += 1
        db = self._db()
        with idb.tx(db):
            db.execute("DELETE FROM inventory WHERE store=?", (store,))
            db.executemany("INSERT INTO inventory VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            db.execute("DELETE FROM inventory_daily WHERE store=? AND day=?", (store, today))
            db.executemany(
                "INSERT INTO inventory_daily VALUES(?,?,?,?,?,?,?,?)",
                [(store, today, *k, v[0], v[1]) for k, v in daily.items()],
            )
            idb.log_sync(db, store, "inventory", True, f"{len(rows)} Lots, last_sold aus Export: {len(last_sold)}")
            idb.meta_set(db, f"inventory_synced:{store}", str(int(time.time())))
        db.close()
        return {"store": store, "lots": len(rows), "items": len(daily), "with_last_sold": len(last_sold)}

    # ── Markt ─────────────────────────────────────────────────────────────
    def fetch_market(self, item_type: str, item_no: str, color_id: int, cond: str) -> dict[str, Any]:
        """Preis-Guide sold + stock für EIN Item/Farbe/Zustand holen und speichern (2 Requests)."""
        if self.data_url:
            return self._fetch_market_central(item_type, item_no, color_id, cond)
        api = self.apis[self.market_store]
        api_type = idb.TYPE_TO_API.get(item_type, item_type)
        path = f"/items/{api_type}/{urllib.parse.quote(item_no)}/price"
        base = {"new_or_used": cond, "currency_code": "EUR", "vat": "N"}
        # Sets/Minifigs/…: kein color_id (0 = „Not Applicable"), sonst würde BrickLink
        # ggf. nach einer Farbe filtern, die es nicht gibt.
        if item_type == "P" or color_id:
            base["color_id"] = color_id
        sold = api._call("GET", path, params={**base, "guide_type": "sold"}) or {}
        stock = api._call("GET", path, params={**base, "guide_type": "stock"}) or {}

        cutoff = (date.today() - timedelta(days=SOLD_WINDOW_DAYS)).isoformat()
        monthly: dict[str, list[float]] = defaultdict(lambda: [0, 0, 0.0])
        times = qty = eu = de = 0
        price_sum = 0.0  # Σ Stückpreise → Ø pro Verkauf (BrickLinks „Avg Price")
        for d in sold.get("price_detail") or []:
            day = (d.get("date_ordered") or "")[:10]
            if not day or day < cutoff:
                continue  # Nachzügler: alte Bestellungen, die erst jetzt abgeschlossen wurden
            q = int(d.get("quantity") or 0)
            p = _f(d.get("unit_price")) or 0.0
            m = monthly[day[:7]]
            m[0] += 1
            m[1] += q
            m[2] += q * p
            times += 1
            qty += q
            price_sum += p
            if (d.get("buyer_country_code") or "") in EU:
                eu += 1
            if (d.get("seller_country_code") or "") == "DE":
                de += 1
        revenue = sum(m[2] for m in monthly.values())
        # Angezeigt wird BrickLinks EIGENE Zusammenfassung (Times Sold, Total Qty, Avg, Qty Avg) —
        # genau das, was Max auf der Preis-Guide-Seite sieht. Die gefilterten Monate (ohne
        # Nachzügler) dienen nur dem Trend; nur wenn BL keine Zusammenfassung liefert, zählen sie.
        row = {
            "item_type": item_type, "item_no": item_no, "color_id": int(color_id), "cond": cond,
            "fetched_at": int(time.time()),
            "sold_times": int(sold["unit_quantity"]) if sold.get("unit_quantity") is not None else times,
            "sold_qty": int(sold["total_quantity"]) if sold.get("total_quantity") is not None else qty,
            "sold_qty_avg": _f(sold.get("qty_avg_price")) if sold.get("qty_avg_price") is not None
            else ((revenue / qty) if qty else None),
            "sold_avg": _f(sold.get("avg_price")) if sold.get("avg_price") is not None
            else ((price_sum / times) if times else None),
            "sold_min": _f(sold.get("min_price")), "sold_max": _f(sold.get("max_price")),
            "sold_eu_times": eu, "sold_de_times": de,
            "stock_lots": int(stock.get("unit_quantity") or 0), "stock_qty": int(stock.get("total_quantity") or 0),
            "stock_qty_avg": _f(stock.get("qty_avg_price")), "stock_min": _f(stock.get("min_price")),
            "source": "ondemand",
            "sold_fx": "per_sale",
        }
        db = self._db()
        with idb.tx(db):
            idb.upsert_market(db, row)
            db.executemany(
                "INSERT INTO market_monthly VALUES(?,?,?,?,?,?,?,?) " + MONTHLY_KEEP_MAX,
                [
                    (item_type, item_no, int(color_id), cond, month, int(v[0]), int(v[1]), round(v[2], 4))
                    for month, v in monthly.items()
                ],
            )
            db.execute(
                "DELETE FROM fetch_queue WHERE item_type=? AND item_no=? AND color_id=? AND cond=?",
                (item_type, item_no, int(color_id), cond),
            )
        db.close()
        return {"sold_times": row["sold_times"], "sold_qty": row["sold_qty"], "stock_lots": row["stock_lots"], "stock_qty": row["stock_qty"]}

    # ── Lesen über bricklink-data ─────────────────────────────────────────
    def _data_json(self, path: str) -> dict[str, Any]:
        with urllib.request.urlopen(self.data_url + path, timeout=120) as resp:
            return json.loads(resp.read())

    def _sync_orders_central(self, store: str) -> dict[str, Any]:
        db = self._db()
        since = idb.meta_get(db, f"orders_since:{store}")
        data = self._data_json(f"/api/shop/orders?store={urllib.parse.quote(store)}" + (f"&since={since}" if since else ""))
        now = int(time.time())
        n_items = 0
        with idb.tx(db):
            for o in data.get("orders") or []:
                oid = str(o["order_id"])
                status = (o.get("status") or "").upper()
                items = o.get("items") or []
                state = "ok" if items else ("purged" if status == "PURGED" else "missing")
                db.execute(
                    """INSERT INTO orders(store, order_id, order_date, status, lots, items, subtotal,
                                          currency, source, items_state, updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(store, order_id) DO UPDATE SET
                         status=excluded.status, order_date=excluded.order_date, lots=excluded.lots,
                         items=COALESCE(excluded.items, orders.items), subtotal=excluded.subtotal,
                         currency=excluded.currency,
                         items_state=CASE WHEN orders.items_state='ok' THEN 'ok' ELSE excluded.items_state END,
                         updated_at=excluded.updated_at""",
                    (store, oid, _iso_day(o.get("order_date")) or "", status, o.get("lots"),
                     sum(int(i.get("qty") or 0) for i in items) or None, _f(o.get("subtotal")),
                     o.get("currency"), "data", state, now),
                )
                if items:
                    db.execute("DELETE FROM order_items WHERE store=? AND order_id=?", (store, oid))
                    db.executemany(
                        "INSERT INTO order_items VALUES(?,?,?,?,?,?,?,?,?)",
                        [(store, oid, line, (i.get("item_type") or "P")[:1].upper(), str(i.get("item_no")),
                          int(i.get("color_id") or 0), (i.get("condition") or "U")[:1].upper(),
                          int(i.get("qty") or 0), _f(i.get("price")) or 0.0) for line, i in enumerate(items)],
                    )
                    n_items += len(items)
            if data.get("now"):
                idb.meta_set(db, f"orders_since:{store}", str(int(float(data["now"]))))
            idb.meta_set(db, f"orders_synced:{store}", str(now))
            idb.log_sync(db, store, "orders", True, f"zentral: {len(data.get('orders') or [])} Bestellungen, {n_items} Positionen")
        db.close()
        return {"store": store, "orders": len(data.get("orders") or []), "items": n_items, "via": "bricklink-data"}

    def _sync_inventory_central(self, store: str) -> dict[str, Any]:
        data = self._data_json(f"/api/shop/inventory?store={urllib.parse.quote(store)}")
        lots = data.get("lots") or []
        rows = [
            (store, str(l["lot_id"]), (l.get("item_type") or "P")[:1].upper(), str(l.get("item_no")),
             int(l.get("color_id") or 0), (l.get("condition") or "U")[:1].upper(), int(l.get("qty") or 0),
             _f(l.get("price")), l.get("date_added"), l.get("date_last_sold"), l.get("stockroom") or "",
             (l.get("remarks") or "")[:200])
            for l in lots
        ]
        today = date.today().isoformat()
        daily: dict[tuple, list[int]] = defaultdict(lambda: [0, 0])
        for r in rows:
            d = daily[(r[2], r[3], r[4], r[5])]
            d[0] += r[6]
            d[1] += 1
        db = self._db()
        with idb.tx(db):
            db.execute("DELETE FROM inventory WHERE store=?", (store,))
            db.executemany("INSERT INTO inventory VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            db.execute("DELETE FROM inventory_daily WHERE store=? AND day=?", (store, today))
            db.executemany("INSERT INTO inventory_daily VALUES(?,?,?,?,?,?,?,?)",
                           [(store, today, *k, v[0], v[1]) for k, v in daily.items()])
            idb.meta_set(db, f"inventory_synced:{store}", str(int(time.time())))
            idb.log_sync(db, store, "inventory", True, f"zentral: {len(rows)} Lots")
        db.close()
        return {"store": store, "lots": len(rows), "with_last_sold": sum(1 for r in rows if r[9]), "via": "bricklink-data"}

    def _fetch_market_central(self, item_type: str, item_no: str, color_id: int, cond: str) -> dict[str, Any]:
        """/api/market/item?fresh=1 — bricklink-data holt bei fehlend/>24 h sofort (aus der
        interaktiven Reserve des zentralen Kontingents) und liefert BEIDE Zustände."""
        # fx=per_sale: Verkaufspreise je Verkauf zum Tageskurs (wie Store API/BL-Seite), notfalls frisch
        # geholt (2 Calls aus der interaktiven Reserve) — On-Demand heißt hier immer: Max schaut hin.
        url = (f"/api/market/item?type={urllib.parse.quote(item_type)}&no={urllib.parse.quote(item_no)}"
               f"&color={int(color_id)}&fresh=1&fx=per_sale")
        try:
            data = self._data_json(url)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise RuntimeError(f"{item_type} {item_no}/{color_id} ist bei BrickLink nicht bepreisbar") from exc
            raise
        now = int(time.time())
        age = data.get("sold_age_seconds", data.get("age_seconds")) or 0
        fetched_at = now if data.get("fetched_now") else now - int(age)
        cutoff_month = (date.today() - timedelta(days=SOLD_WINDOW_DAYS)).strftime("%Y-%m")
        db = self._db()
        out = {}
        with idb.tx(db):
            for c in data.get("conditions") or []:
                r = dict(c, item_type=item_type, item_no=item_no, color_id=int(color_id), fetched_at=fetched_at)
                r.setdefault("source", "store_api" if c.get("sold_fx") == "per_sale" else "affiliate")
                self._apply_market_row(db, r, cutoff_month)
                out[c["cond"]] = {"sold_times": c.get("sold_times"), "sold_fx": c.get("sold_fx")}
            db.execute("DELETE FROM fetch_queue WHERE item_type=? AND item_no=? AND color_id=?",
                       (item_type, item_no, int(color_id)))
        db.close()
        return out

    def _apply_market_row(self, db, r: dict, cutoff_month: str) -> bool:
        """EINE Marktzeile (Feed oder /api/market/item) übernehmen. True = geschrieben."""
        key = (r["item_type"], str(r["item_no"]), int(r.get("color_id") or 0), r["cond"])
        old = db.execute(
            "SELECT * FROM market WHERE item_type=? AND item_no=? AND color_id=? AND cond=?", key
        ).fetchone()
        if old is not None and old["fetched_at"] >= int(r["fetched_at"]):
            return False
        src = r.get("source")  # store_api | affiliate (ältere Snapshots: fehlt)
        fx_mode = r.get("sold_fx") or ("spot" if src == "affiliate" else "per_sale")
        # Affiliate rechnet die 6-Monats-Verkaufssumme zum HEUTIGEN Kurs um (bei
        # gefallenem Euro +4…+10 %), Webseite/Store API je Verkauf zum Tageskurs.
        # Eine genauere per_sale-Zeile (jünger als 14 Tage) behält daher ihre
        # Verkaufspreise; von der Spot-Zeile kommt nur das (identische) Angebot.
        if fx_mode == "spot" and old is not None and old["fetched_at"] > time.time() - 14 * 86400 \
                and (old["sold_fx"] == "per_sale" or (old["sold_fx"] is None and old["source"] != "feed:affiliate"
                     and db.execute("SELECT 1 FROM market_monthly WHERE item_type=? AND item_no=? AND color_id=? AND cond=? LIMIT 1",
                                    key).fetchone())):
            if r.get("stock_qty") is not None:
                db.execute(
                    "UPDATE market SET stock_lots=?, stock_qty=?, stock_qty_avg=?, stock_min=? "
                    "WHERE item_type=? AND item_no=? AND color_id=? AND cond=?",
                    (r.get("stock_lots"), r.get("stock_qty"), _f(r.get("stock_qty_avg_price")),
                     _f(r.get("stock_min")), *key),
                )
            return False
        fx = self._fx_to_eur(r.get("currency") or "EUR")
        if fx is None:
            return False  # Währung nicht umrechenbar → lieber keine Zeile als falsche Preise
        months = [m for m in (r.get("monthly") or []) if m.get("month", "") >= cutoff_month]
        if fx != 1.0:
            for k in ("sold_qty_avg_price", "sold_avg_price", "sold_min", "sold_max",
                      "stock_qty_avg_price", "stock_min"):
                if r.get(k) is not None:
                    r[k] = float(r[k]) * fx
            months = [dict(m, revenue=float(m["revenue"]) * fx,
                           **({"unit_price_sum": float(m["unit_price_sum"]) * fx} if "unit_price_sum" in m else {}))
                      for m in months]
        # Anzeige = BrickLinks Zusammenfassung (wie auf der Preis-Guide-Seite);
        # die Monate (ohne Nachzügler) nur für den Trend bzw. als Rückfall.
        mt = sum(int(m["times"]) for m in months)
        mq = sum(int(m["qty"]) for m in months)
        times = int(r["sold_times"]) if r.get("sold_times") is not None else mt
        qty = int(r["sold_qty"]) if r.get("sold_qty") is not None else mq
        avg = _f(r.get("sold_qty_avg_price"))
        if avg is None and mq:
            avg = sum(float(m["revenue"]) for m in months) / mq
        per_sale = _f(r.get("sold_avg_price"))
        if per_sale is None and months and mt and all("unit_price_sum" in m for m in months):
            per_sale = sum(float(m["unit_price_sum"]) for m in months) / mt
        stock_known = r.get("stock_qty") is not None
        keep = old is not None and not stock_known
        idb.upsert_market(db, {
            "item_type": key[0], "item_no": key[1], "color_id": key[2], "cond": key[3],
            "fetched_at": int(r["fetched_at"]), "sold_times": times, "sold_qty": qty,
            "sold_qty_avg": avg, "sold_avg": per_sale,
            "sold_min": _f(r.get("sold_min")), "sold_max": _f(r.get("sold_max")),
            "sold_eu_times": None, "sold_de_times": None,
            "stock_lots": old["stock_lots"] if keep else r.get("stock_lots"),
            "stock_qty": old["stock_qty"] if keep else r.get("stock_qty"),
            "stock_qty_avg": old["stock_qty_avg"] if keep else _f(r.get("stock_qty_avg_price")),
            "stock_min": old["stock_min"] if keep else _f(r.get("stock_min")),
            "source": f"feed:{src}" if src else "feed",
            "sold_fx": fx_mode,
        })
        if months:
            db.executemany(
                "INSERT INTO market_monthly VALUES(?,?,?,?,?,?,?,?) " + MONTHLY_KEEP_MAX,
                [(*key, m["month"], int(m["times"]), int(m["qty"]), round(float(m["revenue"]), 4))
                 for m in months],
            )
        return True

    def ingest_feed(self, fetch_json: Callable[[str], dict] | None = None, max_pages: int = 50) -> dict[str, Any]:
        """Marktzeilen von bricklink-data übernehmen (GET …/api/market/rows?since=…).

        bricklink-data crawlt den Preis-Guide mit eigenem Budget (eigenes Sortiment alle
        14 Tage, Rest des Katalogs rollierend). Hier wird nur upgesertet:
          * eine Zeile ersetzt die vorhandene nur, wenn sie NEUER ist (On-Demand-Abrufe
            der Erweiterung können frischer sein);
          * `stock_* = null` heißt „nicht abgerufen" — dann bleibt ein vorhandener
            Angebotswert stehen, sonst NULL (nie 0, das wäre ein erfundener Sell-Through);
          * Nachzügler älter als 183 Tage fliegen raus, Summen werden aus den Monaten neu
            gebildet (BrickLinks unit_quantity zählt sie mit).
        """
        if not self.feed_url:
            return {"skipped": "kein Feed konfiguriert"}
        fetch_json = fetch_json or _http_json
        db = self._db()
        since = int(idb.meta_get(db, "feed_since", "0") or 0)
        cutoff_month = (date.today() - timedelta(days=SOLD_WINDOW_DAYS)).strftime("%Y-%m")
        n = pages = 0
        try:
            while pages < max_pages:
                data = fetch_json(f"{self.feed_url}?since={since}&limit=20000")
                rows = data.get("rows") or []
                pages += 1
                with idb.tx(db):
                    for r in rows:
                        if self._apply_market_row(db, r, cutoff_month):
                            n += 1
                    since = int(data.get("next_since") or since)
                    idb.meta_set(db, "feed_since", str(since))
                    if rows:
                        idb.meta_set(db, "feed_last_rows", str(int(time.time())))
                if not data.get("more"):
                    break
            with idb.tx(db):
                idb.log_sync(db, "*", "feed", True, f"{n} Zeilen, since={since}")
        except Exception as exc:  # noqa: BLE001
            with idb.tx(db):
                idb.log_sync(db, "*", "feed", False, str(exc))
            raise
        finally:
            db.close()
        return {"rows": n, "pages": pages, "since": since}

    def _fx_to_eur(self, currency: str) -> float | None:
        """Faktor Fremdwährung → EUR (EZB-Referenzkurs, einmal am Tag gecacht)."""
        currency = (currency or "EUR").upper()
        if currency == "EUR":
            return 1.0
        today = date.today().isoformat()
        cache = getattr(self, "_fx_cache", {})
        if cache.get("day") != today:
            try:
                import re as _re
                import urllib.request as _ur

                with _ur.urlopen("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml", timeout=20) as resp:
                    xml = resp.read().decode()
                rates = {c: float(v) for c, v in _re.findall(r"currency='([A-Z]{3})' rate='([\d.]+)'", xml)}
                cache = {"day": today, "rates": rates}
                self._fx_cache = cache
            except Exception as exc:  # noqa: BLE001
                log.warning("EZB-Kurse nicht ladbar: %s", exc)
                return None
        rate = cache.get("rates", {}).get(currency)
        return (1.0 / rate) if rate else None

    def feed_alive(self) -> bool:
        """Hat der Feed in den letzten 48 h geliefert? Dann bleibt der eigene Fallback-Crawl aus."""
        if not self.feed_url:
            return False
        db = self._db()
        try:
            last = int(idb.meta_get(db, "feed_last_rows", "0") or 0)
        finally:
            db.close()
        return time.time() - last < 48 * 3600

    def plan_crawl(self) -> int:
        if self.data_url:
            return 0  # bricklink-data crawlt alles selbst
        """Veraltete Markt-Zeilen für eigene Verkäufe/Lager in die Queue legen (Fallback,
        solange kein Markt-Feed von bricklink-data kommt — das Budget dafür ist klein)."""
        db = self._db()
        now = int(time.time())
        week, month = now - 7 * 86400, now - 30 * 86400
        year_ago = (date.today() - timedelta(days=365)).isoformat()
        with idb.tx(db):
            sold = db.execute(
                """
                SELECT DISTINCT i.item_type, i.item_no, i.color_id, i.cond
                FROM order_items i JOIN orders o ON o.store=i.store AND o.order_id=i.order_id
                LEFT JOIN market m ON m.item_type=i.item_type AND m.item_no=i.item_no
                     AND m.color_id=i.color_id AND m.cond=i.cond
                WHERE o.order_date >= ? AND (m.fetched_at IS NULL OR m.fetched_at < ?)
                """,
                (year_ago, week),
            ).fetchall()
            for r in sold:
                idb.enqueue(db, r[0], r[1], r[2], r[3], 60, "eigener Verkauf")
            stocked = db.execute(
                """
                SELECT DISTINCT v.item_type, v.item_no, v.color_id, v.cond
                FROM inventory v LEFT JOIN market m ON m.item_type=v.item_type AND m.item_no=v.item_no
                     AND m.color_id=v.color_id AND m.cond=v.cond
                WHERE m.fetched_at IS NULL OR m.fetched_at < ?
                """,
                (month,),
            ).fetchall()
            for r in stocked:
                idb.enqueue(db, r[0], r[1], r[2], r[3], 40, "im Lager")
        db.close()
        return len(sold) + len(stocked)

    def work_queue(self, max_items: int = 50) -> dict[str, int]:
        """Queue nach Priorität abarbeiten, im Rahmen der Budgets."""
        if not self.market_store:
            return {"done": 0, "failed": 0}
        # Zentral crawlt bricklink-data; ein Abruf von hier (fresh=1) ginge aus der interaktiven
        # Reserve. Also nur On-Demand (Max schaut hin), Crawl-Reste von früher fliegen raus.
        min_prio = 100 if self.data_url else 0
        if self.data_url:
            db = self._db()
            with idb.tx(db):
                db.execute("DELETE FROM fetch_queue WHERE priority < 100")
            db.close()
        done = failed = 0
        for _ in range(max_items):
            db = self._db()
            row = db.execute(
                """SELECT * FROM fetch_queue WHERE attempts < 3 AND priority >= ?
                   ORDER BY priority DESC, requested_at ASC LIMIT 1""",
                (min_prio,),
            ).fetchone()
            db.close()
            if not row:
                break
            kind = "ondemand" if row["priority"] >= 100 else "crawl"
            if self._budget_left(kind) < 2:
                if kind == "crawl" or self.data_url:
                    break
                # On-Demand erschöpft: Rest wie normaler Crawl behandeln
                if self._budget_left("crawl") < 2:
                    break
                kind = "crawl"
            try:
                self.fetch_market(row["item_type"], row["item_no"], row["color_id"], row["cond"])
                self._spend(kind, 2)
                done += 1
            except Exception as exc:  # noqa: BLE001
                self._spend(kind, 2)
                failed += 1
                msg = str(exc)
                db = self._db()
                with idb.tx(db):
                    db.execute(
                        """UPDATE fetch_queue SET attempts=attempts+1, last_error=?
                           WHERE item_type=? AND item_no=? AND color_id=? AND cond=?""",
                        (msg[:300], row["item_type"], row["item_no"], row["color_id"], row["cond"]),
                    )
                db.close()
                log.warning("Marktabruf %s %s/%s/%s: %s", row["item_type"], row["item_no"], row["color_id"], row["cond"], msg)
                if "Tagesbudget" in msg or "TOKEN" in msg:
                    break
        return {"done": done, "failed": failed}

    def copy_names(self, db) -> None:
        """Farben und Item-Namen aus catalog.db kopieren — die API sieht catalog.db nicht.

        ⚠️ Nur die FEHLENDEN Nummern, und per Primärschlüssel nachschlagen: die frühere
        Fassung (`… IN (SELECT … UNION SELECT … FROM market) AND … NOT IN (…)`) ließ SQLite 3.51
        im Pod die Katalogtabelle pro Zeile durchsuchen — am 2026-11-29 mit 560.000
        Marktzeilen 16 Minuten Volllast und 248 GB gelesen, auf einem ohnehin knappen Knoten.
        """
        if not self.catalog_path or not os.path.exists(self.catalog_path):
            return
        ensure_names(db)
        try:
            db.execute("ATTACH DATABASE ? AS cat", (self.catalog_path,))
        except sqlite3.OperationalError as exc:
            log.info("Katalogindex nicht anhängbar: %s", exc)
            return
        try:
            with idb.tx(db):
                db.execute("DELETE FROM colors")
                db.execute("INSERT INTO colors(id, name, rgb) SELECT id, name, rgb FROM cat.colors")
                db.execute("DROP TABLE IF EXISTS temp.want_names")
                db.execute(
                    """CREATE TEMP TABLE want_names AS
                       SELECT DISTINCT w.item_type, w.item_no FROM (
                           SELECT item_type, item_no FROM item_stats
                           UNION SELECT item_type, item_no FROM market) w
                       LEFT JOIN names n ON n.item_type = w.item_type AND n.item_no = w.item_no
                       WHERE n.item_no IS NULL"""
                )
                db.execute(
                    """INSERT OR REPLACE INTO names(item_type, item_no, name, category)
                       SELECT i.item_type, i.item_no, i.name, c.name
                       FROM temp.want_names w
                       JOIN cat.items i ON i.item_type = w.item_type AND i.item_no = w.item_no
                       LEFT JOIN cat.categories c ON c.id = i.category_id"""
                )
                db.execute("DROP TABLE temp.want_names")
        except sqlite3.OperationalError as exc:
            log.info("Namen nicht kopiert (Katalogindex fehlt?): %s", exc)
        finally:
            db.execute("DETACH DATABASE cat")

    def recompute_all(self, refresh_anchors: bool = False) -> list[dict[str, Any]]:
        db = self._db()
        anchors = None
        if refresh_anchors or not idb.meta_get(db, "market_anchors"):
            anchors = compute_anchors(db)
            store_anchors(db, anchors)
        out = [recompute(db, slug, anchors=anchors) for slug, api in self.apis.items() if api.store.usable]
        # Namen nur nach Feed-Läufen (neue Marktzeilen) bzw. beim ersten Mal — nicht nach jedem
        # einzelnen On-Demand-Abruf.
        if refresh_anchors or not idb.meta_get(db, "names_copied"):
            self.copy_names(db)
            with idb.tx(db):
                idb.meta_set(db, "names_copied", str(int(time.time())))
        with idb.tx(db):
            idb.meta_set(db, "stats_computed", str(int(time.time())))
        db.close()
        return out

    # ── Hauptschleife ─────────────────────────────────────────────────────
    def run_forever(self, export_hook: Callable[[str], tuple[list, list] | None] | None = None) -> None:
        """Bestellungen stündlich, Inventar alle 6 h, Markt laufend, Scores nach Änderungen.

        `export_hook(store)` liefert optional (orders, lots) aus den Web-Exporten; ist kein
        Web-Token da, gibt er None und der Sync läuft nur über die API.
        """
        last_orders: dict[str, float] = {}
        last_inv: dict[str, float] = {}
        last_plan = 0.0
        dirty = True
        anchors_due = True  # Anker (T95, Median-STR, Preisquantile) nach jedem Feed-Lauf neu
        while True:
            try:
                now = time.time()
                for slug, api in self.apis.items():
                    if not api.store.usable:
                        continue
                    exp = None
                    # Über bricklink-data kosten Abgleiche kein BrickLink-Kontingent → öfter.
                    inv_every = 3600 if self.data_url else 6 * 3600
                    orders_every = 900 if self.data_url else 3600
                    if now - last_inv.get(slug, 0) > inv_every or now - last_orders.get(slug, 0) > 1800:
                        if export_hook and now - last_inv.get(slug, 0) > inv_every:
                            try:
                                exp = export_hook(slug)
                            except Exception as exc:  # noqa: BLE001
                                log.info("Web-Export %s nicht verfügbar: %s", slug, exc)
                    if now - last_orders.get(slug, 0) > orders_every:
                        log.info("Insights: Bestellungen %s → %s", slug, self.sync_orders(slug))
                        if exp and exp[0]:
                            n = self.import_orders_export(slug, exp[0])
                            if n:
                                log.info("Insights: %d Bestellungen aus Web-Export ergänzt (%s)", n, slug)
                        last_orders[slug] = now
                        dirty = True
                    if now - last_inv.get(slug, 0) > inv_every:
                        log.info("Insights: Inventar %s → %s", slug, self.sync_inventory(slug, exp[1] if exp else None))
                        last_inv[slug] = now
                        dirty = True
                if now - last_plan > 3600:
                    if self.feed_url:
                        try:
                            res_feed = self.ingest_feed()
                            log.info("Insights: Markt-Feed → %s", res_feed)
                            if res_feed.get("rows"):
                                dirty = True
                                anchors_due = True
                        except Exception as exc:  # noqa: BLE001
                            log.warning("Insights: Markt-Feed nicht erreichbar: %s", exc)
                    if not self.feed_alive():
                        log.info("Insights: %d Markt-Abrufe eingeplant (Fallback ohne Feed)", self.plan_crawl())
                    last_plan = now
                res = self.work_queue(max_items=40)
                if res["done"]:
                    dirty = True
                if dirty:
                    log.info("Insights: Scores → %s", self.recompute_all(refresh_anchors=anchors_due))
                    dirty = anchors_due = False
            except Exception as exc:  # noqa: BLE001 - Thread darf nie sterben
                log.warning("Insights-Sammler: %s", exc)
            # Bis zu 60 s schlafen, aber alle 3 s nachsehen, ob die Erweiterung etwas
            # angefordert hat (die API läuft in einem anderen Container, `wake` erreicht
            # sie nicht — die Queue in der DB ist der Kanal).
            for _ in range(20):
                if self._wake.wait(timeout=3) or self._queue_hot():
                    break
            self._wake.clear()

    def _queue_hot(self) -> bool:
        try:
            db = self._db()
            row = db.execute("SELECT COUNT(*) FROM fetch_queue WHERE priority >= 100 AND attempts < 3").fetchone()
            db.close()
            return bool(row[0])
        except Exception:  # noqa: BLE001
            return False

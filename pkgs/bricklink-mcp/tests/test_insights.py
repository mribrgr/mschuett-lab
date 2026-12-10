"""Tests für BrickLink Insights (Sammler, Score, Abfragen, Erweiterungs-API, MCP-Tools).

Ohne Netz: Fake-BrickLink als Python-Objekt, Fake-OpenWebUI als HTTP-Server auf
127.0.0.1. Läuft im nix-`checkPhase` und lokal:

    BRICKLINK_DATA_DIR=$(mktemp -d) PYTHONPATH=. python tests/test_insights.py
"""

import json
import os
import tempfile
import threading
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

os.environ.setdefault("BRICKLINK_DATA_DIR", tempfile.mkdtemp())
os.environ["BRICKLINK_STORES"] = "steinaberfein:SteinAberFein,dinoland:Dinoland"
for slug, user in (("STEINABERFEIN", "SteinAberFein"), ("DINOLAND", "Dinoland")):
    os.environ[f"BRICKLINK_STORE_{slug}_USERNAME"] = user
    for part in ("CONSUMER_KEY", "CONSUMER_SECRET", "TOKEN_VALUE", "TOKEN_SECRET"):
        os.environ[f"BRICKLINK_STORE_{slug}_{part}"] = f"{slug.lower()}-{part.lower()}"
os.environ["BRICKLINK_USER_DEFAULTS"] = "max@example.org=steinaberfein"

from bricklink_mcp.config import Store  # noqa: E402
from bricklink_mcp.insights import db as idb  # noqa: E402
from bricklink_mcp.insights import query  # noqa: E402
from bricklink_mcp.insights.score import recompute  # noqa: E402
from bricklink_mcp.insights.sync import Collector  # noqa: E402

TODAY = date.today()


def d(days_ago: int) -> str:
    return (TODAY - timedelta(days=days_ago)).isoformat() + "T10:00:00.000Z"


class FakeApi:
    """Gerade so viel Store API, wie der Sammler benutzt."""

    def __init__(self, slug="steinaberfein"):
        self.store = Store(slug, "SteinAberFein", "SteinAberFein", "k", "s", "t", "ts")
        self.calls = []
        self.heads = [
            {"order_id": 1, "date_ordered": d(10), "status": "COMPLETED", "unique_count": 2, "total_count": 13,
             "cost": {"subtotal": "5.00", "currency_code": "EUR"}},
            {"order_id": 2, "date_ordered": d(40), "status": "PAID", "unique_count": 1, "total_count": 4,
             "cost": {"subtotal": "2.00", "currency_code": "EUR"}},
            {"order_id": 3, "date_ordered": d(70), "status": "SHIPPED", "unique_count": 1, "total_count": 2,
             "cost": {"subtotal": "1.00", "currency_code": "EUR"}},
            {"order_id": 4, "date_ordered": d(80), "status": "CANCELLED", "unique_count": 1, "total_count": 100,
             "cost": {"subtotal": "50.00", "currency_code": "EUR"}},
            {"order_id": 5, "date_ordered": d(900), "status": "PURGED", "unique_count": 1, "total_count": 1,
             "cost": {"subtotal": "1.00", "currency_code": "EUR"}},
        ]
        self.items = {
            1: [[
                {"item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 10, "new_or_used": "U",
                 "unit_price": "0.10", "unit_price_final": "0.10"},
                {"item": {"no": "sw0001a", "type": "MINIFIG"}, "color_id": 0, "quantity": 3, "new_or_used": "U",
                 "unit_price": "1.00", "unit_price_final": "1.00"},
            ]],
            2: [[{"item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 4, "new_or_used": "U",
                  "unit_price": "0.12", "unit_price_final": "0.12"}]],
            3: [[{"item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 2, "new_or_used": "U",
                  "unit_price": "0.11", "unit_price_final": "0.11"}]],
            4: [[{"item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 100, "new_or_used": "U",
                  "unit_price": "0.10", "unit_price_final": "0.10"}]],
        }

    def orders(self, direction="in", status=None, filed=None):
        self.calls.append(("orders", filed))
        return self.heads if filed is False else []

    def order_items(self, oid):
        self.calls.append(("items", oid))
        if oid == 5:
            raise RuntimeError("purged")
        return self.items[oid]

    def inventories(self, *a, **kw):
        self.calls.append(("inventories",))
        return [
            {"inventory_id": 100, "item": {"no": "3001", "type": "PART"}, "color_id": 11, "quantity": 1,
             "new_or_used": "U", "unit_price": "0.20", "date_created": d(500), "remarks": "A1"},
            {"inventory_id": 101, "item": {"no": "3666", "type": "PART"}, "color_id": 5, "quantity": 50,
             "new_or_used": "U", "unit_price": "0.30", "date_created": d(800), "remarks": "B2",
             "is_stock_room": True, "stock_room_id": "A"},
        ]

    def _call(self, method, path, params=None, json_body=None):
        self.calls.append(("price", path, params.get("guide_type"), params.get("color_id")))
        if params["guide_type"] == "sold":
            det = [
                {"quantity": 5, "unit_price": "0.10", "seller_country_code": "DE", "buyer_country_code": "FR",
                 "date_ordered": d(5)},
                {"quantity": 1, "unit_price": "0.20", "seller_country_code": "US", "buyer_country_code": "US",
                 "date_ordered": d(40)},
                {"quantity": 4, "unit_price": "0.10", "seller_country_code": "DE", "buyer_country_code": "DE",
                 "date_ordered": d(100)},
                # Nachzügler, älter als 6 Monate: darf NICHT mitzählen
                {"quantity": 999, "unit_price": "9.00", "seller_country_code": "DE", "buyer_country_code": "DE",
                 "date_ordered": d(2000)},
            ]
            return {"min_price": "0.1", "max_price": "9", "qty_avg_price": "0.11", "avg_price": "0.13",
                    "unit_quantity": 4, "total_quantity": 1009, "price_detail": det}
        return {"min_price": "0.05", "qty_avg_price": "0.12", "unit_quantity": 7, "total_quantity": 30,
                "price_detail": []}


def test_collector_and_score(path):
    api = FakeApi()
    col = Collector(path, {"steinaberfein": api}, crawl_budget=100, ondemand_budget=100, quota_reserve=0)
    res = col.sync_orders("steinaberfein")
    assert res["orders"] == 5, res
    db = idb.connect(path)
    states = {r["order_id"]: r["items_state"] for r in db.execute("SELECT * FROM orders")}
    assert states == {"1": "ok", "2": "ok", "3": "ok", "4": "ok", "5": "purged"}, states
    assert db.execute("SELECT COUNT(*) FROM order_items").fetchone()[0] == 5

    # Zweiter Lauf: unveränderte Bestellungen kosten KEINEN Positions-Request
    n_before = sum(1 for c in api.calls if c[0] == "items")
    col.sync_orders("steinaberfein")
    assert sum(1 for c in api.calls if c[0] == "items") == n_before, api.calls

    # Statuswechsel wird übernommen, Positionen werden nicht neu geholt
    api.heads[1]["status"] = "SHIPPED"
    col.sync_orders("steinaberfein")
    assert db.execute("SELECT status FROM orders WHERE order_id='2'").fetchone()[0] == "SHIPPED"
    assert sum(1 for c in api.calls if c[0] == "items") == n_before

    # Keine Käuferdaten in der DB
    cols = [r[1] for r in db.execute("PRAGMA table_info(orders)")]
    assert not any("buyer" in c or "address" in c or "email" in c for c in cols), cols

    inv = col.sync_inventory("steinaberfein", export_lots=[{"lotid": "101", "date_last_sold": None}])
    assert inv["lots"] == 2, inv
    assert db.execute("SELECT stockroom FROM inventory WHERE lot_id='101'").fetchone()[0] == "A"

    m = col.fetch_market("P", "3001", 11, "U")
    # BrickLinks Zusammenfassung (inkl. Nachzügler), genau wie auf der Preis-Guide-Seite
    assert m == {"sold_times": 4, "sold_qty": 1009, "stock_lots": 7, "stock_qty": 30}, m
    price_calls = [c for c in api.calls if c[0] == "price"]
    assert price_calls[-2][1] == "/items/PART/3001/price" and price_calls[-2][3] == 11, price_calls
    row = db.execute("SELECT * FROM market").fetchone()
    assert row["sold_eu_times"] == 2 and row["sold_de_times"] == 2, dict(row)
    assert abs(row["sold_qty_avg"] - 0.11) < 1e-9, row["sold_qty_avg"]
    assert abs(row["sold_avg"] - 0.13) < 1e-9, row["sold_avg"]  # BrickLinks „Avg Price"
    months = db.execute("SELECT SUM(times) FROM market_monthly").fetchone()[0]
    assert months == 3, months  # Trend-Monate OHNE Nachzügler
    # Minifig: OHNE color_id abgefragt
    col.fetch_market("M", "sw0001a", 0, "U")
    assert [c for c in api.calls if c[0] == "price"][-1][1] == "/items/MINIFIG/sw0001a/price"
    assert [c for c in api.calls if c[0] == "price"][-1][3] is None

    r = recompute(db, "steinaberfein")
    assert r["rows"] >= 3, r
    s = db.execute(
        "SELECT * FROM item_stats WHERE item_no='3001' AND color_id=11 AND cond='U'"
    ).fetchone()
    # CANCELLED (100 Stück) zählt nicht, PURGED hat keine Positionen
    assert s["qty_365"] == 16 and s["orders_365"] == 3 and s["qty_30"] == 10, dict(s)
    assert s["stock_qty"] == 1 and s["score_basis"] == "both" and 0 < s["score"] <= 100, dict(s)
    assert "nachkaufen" in s["flags"], s["flags"]
    slow = db.execute("SELECT flags, score FROM item_stats WHERE item_no='3666'").fetchone()
    assert "ladenhueter" in slow["flags"] and slow["score"] is None, dict(slow)
    fig = db.execute("SELECT * FROM item_stats WHERE item_no='sw0001a'").fetchone()
    assert fig["score_basis"] == "both" and fig["qty_365"] == 3, dict(fig)

    # Markt-only: Teil ohne eigene Historie — KEINE item_stats-Zeile (sonst Hunderttausende),
    # Score kommt beim Abruf aus den Ankern
    col.fetch_market("P", "3023", 11, "U")
    from bricklink_mcp.insights.score import compute_anchors, store_anchors

    store_anchors(db, compute_anchors(db))
    recompute(db, "steinaberfein")
    assert db.execute("SELECT COUNT(*) FROM item_stats WHERE item_no='3023'").fetchone()[0] == 0
    bm = query.batch(db, "steinaberfein", [("P", "3023", 11)])["P:3023:11"]
    assert bm["score_basis"] == "market" and bm["score"] is not None and bm["qty_365"] == 0, bm
    dm = query.item_detail(db, "steinaberfein", "P", "3023")
    assert dm["variants"][0]["score_basis"] == "market" and dm["variants"][0]["score"] == bm["score"], dm["variants"]
    an = json.loads(idb.meta_get(db, "market_anchors"))
    assert an["t95"] >= 10 and an["rps_q"] == sorted(an["rps_q"]) and an["rows"] == 3, an
    db.close()
    print("collector + score: ok")
    return col


def test_queries(path):
    db = idb.connect(path)
    query.ensure_names(db)
    db.execute("INSERT OR REPLACE INTO colors VALUES (11, 'Black', '212121')")
    db.execute("INSERT OR REPLACE INTO names VALUES ('P', '3001', 'Brick 2 x 4', 'Brick')")
    db.commit()
    det = query.item_detail(db, "steinaberfein", "P", "3001")
    assert det["name"] == "Brick 2 x 4" and det["totals"]["qty_365"] == 16, det["totals"]
    v = det["variants"][0]
    assert v["color"] == "Black" and v["market"]["sold_times_6m"] == 4, v
    assert v["market"]["sell_through"] == round(1009 / 1039, 3), v["market"]
    assert v["market"]["sold_avg_price"] == 0.13 and v["market"]["sold_avg_basis"] == "Verkauf", v["market"]
    assert v["market"]["sold_qty_avg_price"] == 0.11, v["market"]
    assert v["price_position"] == round(0.2 / 0.13, 2), v.get("price_position")
    assert det["totals"]["orders_365"] == 3, det["totals"]

    b = query.batch(db, "steinaberfein", [("P", "3001", None), ("P", "3001", 11), ("P", "9999", None)])
    assert b["P:3001"]["qty_365"] == 16 and b["P:3001"]["best_color"] == "Black", b
    assert b["P:3001:11"]["market_sold_times"] == 4, b
    assert b["P:9999"] is None

    top = query.ranking(db, "steinaberfein", metric="qty", days=365, limit=5)
    assert top["rows"][0]["item_no"] == "3001" and top["rows"][0]["qty"] == 16, top
    top_o = query.ranking(db, "steinaberfein", metric="orders", days=20)
    assert top_o["rows"][0]["orders"] == 1, top_o
    sc = query.ranking(db, "steinaberfein", metric="score", limit=10)
    assert sc["rows"] and all(r["score"] is not None for r in sc["rows"]), sc
    md = query.ranking(db, "steinaberfein", metric="market_demand")
    assert md["rows"], md
    fl = query.flagged(db, "steinaberfein", "ladenhueter", order="value")
    assert fl["total"] == 1 and fl["stock_value_total"] == 15.0, fl
    ov = query.overview(db, "steinaberfein")
    assert ov["orders"] == 3 and ov["inventory"]["lots"] == 2, ov
    tr = query.own_trends(db, "steinaberfein", min_orders=1)
    assert "rising" in tr and "falling" in tr
    fr = query.freshness(db, "steinaberfein")
    assert fr["orders_known"] == 5 and fr["market_items"] == 3, fr
    db.close()
    print("queries: ok")


# ── Erweiterungs-API ────────────────────────────────────────────────────────

USERS = {
    "tok-max-123456789012345": {"email": "max@example.org", "name": "Max", "role": "user"},
    "tok-other-12345678901234": {"email": "other@example.org", "name": "X", "role": "user"},
    "tok-pending-123456789012": {"email": "max2@example.org", "name": "P", "role": "pending"},
}


class FakeOwui(BaseHTTPRequestHandler):
    hits = 0

    def do_GET(self):  # noqa: N802
        FakeOwui.hits += 1
        tok = (self.headers.get("Authorization") or "")[7:]
        user = USERS.get(tok)
        if self.path != "/api/v1/auths/" or not user:
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"detail":"Not authenticated"}')
            return
        body = json.dumps(user).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def test_api(path):
    srv = HTTPServer(("127.0.0.1", 0), FakeOwui)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ["INSIGHTS_DB"] = path
    os.environ["INSIGHTS_OPENWEBUI_URL"] = f"http://127.0.0.1:{srv.server_port}"
    os.environ["INSIGHTS_USERS"] = "max@example.org=steinaberfein,max2@example.org=steinaberfein"
    os.environ["INSIGHTS_ONDEMAND_PER_USER_DAY"] = "3"
    import importlib

    from bricklink_mcp.insights import api as api_mod

    api_mod = importlib.reload(api_mod)
    from starlette.testclient import TestClient

    c = TestClient(api_mod.app)
    base = "/bricklink-insights/api/v1"
    assert c.get("/bricklink-insights/healthz").text == "ok\n"
    assert c.get(f"{base}/me").status_code == 401
    assert c.get(f"{base}/me", headers={"Authorization": "Bearer falsch-falsch-falsch-falsch"}).status_code == 401
    H = {"Authorization": "Bearer tok-max-123456789012345"}
    me = c.get(f"{base}/me", headers=H)
    assert me.status_code == 200 and me.json()["stores"] == ["steinaberfein"], me.text
    assert me.headers["cache-control"] == "no-store"
    hits = FakeOwui.hits
    c.get(f"{base}/me", headers=H)
    assert FakeOwui.hits == hits, "Auth muss gecacht werden"
    assert c.get(f"{base}/me", headers={"Authorization": "Bearer tok-other-12345678901234"}).status_code == 403
    assert c.get(f"{base}/me", headers={"Authorization": "Bearer tok-pending-123456789012"}).status_code == 403
    assert c.get(f"{base}/top?store=dinoland", headers=H).status_code == 403

    lk = c.post(f"{base}/lookup", headers=H, json={"items": [{"t": "P", "no": "3001"}, {"t": "P", "no": "3001", "c": 11}]})
    assert lk.status_code == 200 and lk.json()["items"]["P:3001"]["qty_365"] == 16, lk.text
    assert c.post(f"{base}/lookup", headers=H, json={"items": [{"t": "Z", "no": "x"}]}).status_code == 400
    assert c.post(f"{base}/lookup", headers=H, json={"items": [{"t": "P", "no": "../etc"}]}).status_code == 400

    # Detailseite: Marktdaten für 3001/11 sind frisch -> keine Anforderung;
    # 3001 in Farbe 5 fehlt -> N und U werden angefordert (Priorität 100)
    it = c.get(f"{base}/item/P/3001?color=11", headers=H).json()
    assert it["pending_market"] == [{"item_type": "P", "item_no": "3001", "color_id": 11, "cond": "N"}], it["pending_market"]
    it2 = c.get(f"{base}/item/P/3001?color=5", headers=H).json()
    assert len(it2["pending_market"]) == 2, it2["pending_market"]
    db = idb.connect(path)
    q = db.execute("SELECT priority, reason FROM fetch_queue WHERE color_id=5").fetchall()
    assert len(q) == 2 and all(r[0] == 100 for r in q), [tuple(r) for r in q]
    db.close()
    # Tageslimit pro Nutzer (3): die nächste Anforderung wird nicht mehr eingereiht
    it3 = c.get(f"{base}/item/P/3002?color=1", headers=H).json()
    assert it3["pending_market"] == [], it3["pending_market"]

    assert c.get(f"{base}/top?metric=orders&days=365", headers=H).json()["rows"][0]["item_no"] == "3001"
    assert c.get(f"{base}/signals?flag=ladenhueter", headers=H).json()["total"] == 1
    assert c.get(f"{base}/signals?flag=quatsch", headers=H).status_code == 400
    assert c.get(f"{base}/overview", headers=H).json()["orders"] == 3

    # CORS: Erweiterungen ja, Webseiten nein
    pre = c.options(f"{base}/me", headers={"Origin": "moz-extension://abc-123", "Access-Control-Request-Method": "GET",
                                          "Access-Control-Request-Headers": "authorization"})
    assert pre.headers.get("access-control-allow-origin") == "moz-extension://abc-123", pre.headers
    pre2 = c.options(f"{base}/me", headers={"Origin": "https://www.bricklink.com", "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in pre2.headers, pre2.headers
    srv.shutdown()
    print("api: ok")


def test_mcp_tools(path, col):
    os.environ["BRICKLINK_DATA_DIR"] = os.path.dirname(os.path.dirname(path))
    from fastmcp.exceptions import ToolError

    from bricklink_mcp import server

    assert server.INSIGHTS_PATH == path, (server.INSIGHTS_PATH, path)
    fns = server.insights_fns
    api = FakeApi()
    server.collector.apis = {"steinaberfein": api}
    server.collector.market_store = "steinaberfein"
    res = fns["sales_top"](store="steinaberfein", metric="qty")
    assert res["store"] == "steinaberfein" and res["rows"][0]["item_no"] == "3001", res
    try:
        fns["sales_top"]()
    except ToolError as exc:
        assert "FRAGE DEN NUTZER" in str(exc)
    else:
        raise AssertionError("ohne Shop muss abgelehnt werden")
    det = fns["item_insights"](item_no="3001", color="11", store="steinaberfein")
    assert det["market_fetched_now"] == [{"color_id": 11, "cond": "N"}], det["market_fetched_now"]
    assert {v["cond"] for v in det["variants"]} >= {"U"}, det["variants"]
    sig = fns["insights_signals"](signal="nachkaufen", store="steinaberfein")
    assert sig["total"] >= 1, sig
    try:
        fns["insights_signals"](signal="x", store="steinaberfein")
    except ToolError:
        pass
    else:
        raise AssertionError("unbekanntes Signal")
    assert fns["sales_overview"](store="steinaberfein")["orders"] == 3
    st = fns["insights_status"](store="steinaberfein")
    assert st["orders_known"] == 5, st
    names = {t.name for t in __import__("asyncio").run(server.mcp.list_tools())}
    assert {"sales_top", "item_insights", "insights_signals", "sales_trends", "sales_overview",
            "partout_check", "insights_status"} <= names, names
    print("mcp tools: ok")


def test_feed(path):
    col = Collector(path, {"steinaberfein": FakeApi()}, feed_url="http://feed.invalid/api/market/rows")
    now = int(__import__("time").time())
    old_month = (TODAY - timedelta(days=400)).strftime("%Y-%m")
    cur_month = TODAY.strftime("%Y-%m")
    pages = {
        0: {"rows": [
            # neues Item, Angebot nicht abgerufen (null) → stock bleibt NULL, nicht 0
            {"item_type": "P", "item_no": "3004", "color_id": 5, "cond": "U", "fetched_at": now - 100,
             "sold_times": 50, "sold_qty": 200, "sold_qty_avg_price": 0.5, "sold_min": 0.1, "sold_max": 2,
             "stock_lots": None, "stock_qty": None, "stock_qty_avg_price": None, "stock_min": None,
             "sold_avg_price": 0.9,
             "monthly": [{"month": old_month, "times": 40, "qty": 150, "revenue": 75.0, "unit_price_sum": 30.0},
                         {"month": cur_month, "times": 10, "qty": 50, "revenue": 20.0, "unit_price_sum": 6.0}]},
            # ÄLTER als der On-Demand-Abruf von 3001/11/U → darf ihn NICHT überschreiben
            {"item_type": "P", "item_no": "3001", "color_id": 11, "cond": "U", "fetched_at": 1000,
             "sold_times": 1, "sold_qty": 1, "sold_qty_avg_price": 9, "stock_lots": 1, "stock_qty": 1, "monthly": []},
        ], "next_since": now - 100, "more": True},
        1: {"rows": [], "next_since": now - 100, "more": False},
    }
    calls = []

    def fake(url):
        calls.append(url)
        return pages[len(calls) - 1]

    res = col.ingest_feed(fetch_json=fake)
    assert res["rows"] == 1 and res["pages"] == 2, res
    assert "since=0" in calls[0] and f"since={now - 100}" in calls[1], calls
    db = idb.connect(path)
    r = db.execute("SELECT * FROM market WHERE item_no='3004'").fetchone()
    # Anzeige = BrickLinks Zusammenfassung aus der Zeile; Monate (ohne Nachzügler) nur für den Trend
    assert r["sold_times"] == 50 and r["sold_qty"] == 200 and r["stock_qty"] is None and r["source"] == "feed", dict(r)
    assert abs(r["sold_qty_avg"] - 0.5) < 1e-9 and abs(r["sold_avg"] - 0.9) < 1e-9, dict(r)
    assert db.execute("SELECT SUM(times) FROM market_monthly WHERE item_no='3004'").fetchone()[0] == 10
    keep = db.execute("SELECT source, sold_times FROM market WHERE item_no='3001' AND color_id=11 AND cond='U'").fetchone()
    assert keep["source"] == "ondemand" and keep["sold_times"] == 4, dict(keep)
    assert col.feed_alive()

    # Nichts löschen (Vorgabe 2026-11-29): ein Neuabruf ergänzt die Monatsreihe, statt sie zu
    # ersetzen — Monate außerhalb des 6-Monats-Fensters bleiben, ein angeschnittener Monat wird
    # nicht kleiner.
    with idb.tx(db):
        db.execute("INSERT INTO market_monthly VALUES('P','3004',5,'U','2020-01',7,9,1.0)")
    row = lambda ts, t: {"item_type": "P", "item_no": "3004", "color_id": 5, "cond": "U", "fetched_at": ts,
                         "sold_times": 50, "sold_qty": 200, "sold_qty_avg_price": 0.5,
                         "monthly": [{"month": cur_month, "times": t, "qty": t, "revenue": t * 0.5}]}
    cutoff = (TODAY - timedelta(days=183)).strftime("%Y-%m")
    for ts, t in ((now - 50, 12), (now - 10, 5)):
        with idb.tx(db):
            assert col._apply_market_row(db, row(ts, t), cutoff)
    mm = dict(db.execute("SELECT month, times FROM market_monthly WHERE item_no='3004'").fetchall())
    assert mm == {"2020-01": 7, cur_month: 12}, mm
    from bricklink_mcp.insights.query import _trend
    hist = [{"month": "2020-01", "times": 1000}, {"month": cur_month, "times": 20},
            {"month": (TODAY - timedelta(days=100)).strftime("%Y-%m"), "times": 10}]
    assert _trend(hist)["ratio"] == 4.0, _trend(hist)  # (20/2)/(10/4): 2020 zählt nicht mit
    n_log = db.execute("SELECT COUNT(*) FROM sync_log").fetchone()[0]
    with idb.tx(db):
        for _ in range(2100):
            idb.log_sync(db, "steinaberfein", "test", True)
    assert db.execute("SELECT COUNT(*) FROM sync_log").fetchone()[0] == n_log + 2100, "Sync-Log wird nicht gekürzt"

    # Namen/Farben aus einem (Mini-)Katalogindex kopieren — echter Pfad wie im Pod
    import sqlite3 as _sq

    cat_path = os.path.join(os.path.dirname(path), "catalog-test.db")
    cdb = _sq.connect(cat_path)
    cdb.executescript(
        "CREATE TABLE colors (id INTEGER PRIMARY KEY, name TEXT, rgb TEXT, type TEXT);"
        "CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT);"
        "CREATE TABLE items (item_type TEXT, item_no TEXT, name TEXT, category_id INTEGER, year INTEGER,"
        " weight REAL, alt_ids TEXT, image_color INTEGER, PRIMARY KEY(item_type, item_no));"
        "INSERT INTO colors VALUES (5,'Red','C91A09','Solid'),(11,'Black','212121','Solid');"
        "INSERT INTO categories VALUES (5,'Brick');"
        "INSERT INTO items VALUES ('P','3004','Brick 1 x 2',5,1958,0.8,'',5),('P','9999','nicht relevant',5,1,1,'',0);"
    )
    cdb.commit()
    cdb.close()
    col.catalog_path = cat_path
    db0 = idb.connect(path)
    recompute(db0, "steinaberfein")
    col.copy_names(db0)
    assert db0.execute("SELECT name FROM names WHERE item_no='3004'").fetchone()[0] == "Brick 1 x 2"
    assert db0.execute("SELECT COUNT(*) FROM names WHERE item_no='9999'").fetchone()[0] == 0, "nur relevante Items"
    assert db0.execute("SELECT name FROM colors WHERE id=5").fetchone()[0] == "Red"
    col.catalog_path = os.path.join(os.path.dirname(path), "fehlt.db")
    col.copy_names(db0)  # fehlender Index: still, kein Fehler
    db0.close()
    recompute(db, "steinaberfein")
    s = query.batch(db, "steinaberfein", [("P", "3004", None)])["P:3004"]
    assert s["score_basis"] == "market" and s["score"] is not None, s
    # Markt-Renner (gefragt, schnell abverkauft, NICHT im Lager) über die ganze Markttabelle
    db.execute("UPDATE market SET sold_times=500, sold_qty=5000, stock_qty=100, stock_lots=5 WHERE item_no='3023'")
    db.commit()
    mr = query.flagged(db, "steinaberfein", "marktrenner")
    assert mr["total"] >= 1 and mr["rows"][0]["item_no"] == "3023", mr
    md = query.ranking(db, "steinaberfein", metric="market_demand", limit=3)
    assert md["rows"][0]["item_no"] == "3023" and md["rows"][0]["score_basis"] == "market", md
    assert query.overview(db, "steinaberfein")["signals"]["marktrenner"] == mr["total"]
    det = query.item_detail(db, "steinaberfein", "P", "3004")
    assert det["variants"][0]["market"]["sell_through"] is None, det["variants"][0]["market"]
    # zweiter Lauf: since aus meta, nichts doppelt
    calls.clear()
    pages[0] = {"rows": [], "next_since": now - 100, "more": False}
    assert col.ingest_feed(fetch_json=fake)["rows"] == 0 and f"since={now - 100}" in calls[0]
    db.close()

    # Tagesbudget überlebt einen Neustart (neue Collector-Instanz = neuer Pod)
    c1 = Collector(path, {"steinaberfein": FakeApi()}, crawl_budget=4, ondemand_budget=0, quota_reserve=0)
    db = idb.connect(path)
    for no in ("a1", "a2", "a3", "a4"):
        idb.enqueue(db, "P", no, 1, "U", 40, "test")
    db.commit()
    db.close()
    assert c1.work_queue()["done"] == 2, "Budget 4 = 2 Abrufe"
    c2 = Collector(path, {"steinaberfein": FakeApi()}, crawl_budget=4, ondemand_budget=0, quota_reserve=0)
    assert c2.work_queue()["done"] == 0, "nach Neustart kein frisches Budget"
    # Affiliate-Zeile (nur Zusammenfassung) überschreibt die genauere Zeile mit Monaten NICHT;
    # eine Zeile in USD wird mit dem (hier festen) EZB-Kurs nach EUR umgerechnet.
    col._fx_cache = {"day": TODAY.isoformat(), "rates": {"USD": 1.10}}
    later = now + 10
    pages2 = {0: {"rows": [
        {"item_type": "P", "item_no": "3004", "color_id": 5, "cond": "U", "fetched_at": later, "source": "affiliate",
         "currency": "EUR", "sold_times": 50, "sold_qty": 200, "sold_qty_avg_price": 9.99, "sold_avg_price": 9.99,
         "stock_lots": 1, "stock_qty": 1, "monthly": []},
        {"item_type": "P", "item_no": "4444", "color_id": 1, "cond": "N", "fetched_at": later, "source": "affiliate",
         "currency": "USD", "sold_times": 4, "sold_qty": 8, "sold_qty_avg_price": 1.10, "sold_avg_price": 2.20,
         "sold_min": 0.55, "sold_max": 3.30, "stock_lots": 2, "stock_qty": 5, "stock_qty_avg_price": 1.10, "monthly": []},
        {"item_type": "P", "item_no": "5555", "color_id": 1, "cond": "N", "fetched_at": later, "source": "affiliate",
         "currency": "XYZ", "sold_times": 1, "sold_qty": 1, "sold_qty_avg_price": 1, "monthly": []},
    ], "next_since": later, "more": False}}
    calls2 = []
    col.ingest_feed(fetch_json=lambda url: (calls2.append(url), pages2[0])[1])
    db = idb.connect(path)
    keep = db.execute("SELECT sold_qty_avg, source, stock_qty FROM market WHERE item_no='3004'").fetchone()
    assert abs(keep["sold_qty_avg"] - 0.5) < 1e-9 and keep["source"] == "feed", dict(keep)
    assert keep["stock_qty"] == 1, "Angebot kommt auch von der Spot-Zeile"
    assert db.execute("SELECT sold_fx FROM market WHERE item_no='4444'").fetchone()[0] == "spot"
    usd = db.execute("SELECT * FROM market WHERE item_no='4444'").fetchone()
    assert abs(usd["sold_qty_avg"] - 1.0) < 1e-9 and abs(usd["sold_avg"] - 2.0) < 1e-9, dict(usd)
    assert abs(usd["stock_qty_avg"] - 1.0) < 1e-9 and usd["source"] == "feed:affiliate", dict(usd)
    assert db.execute("SELECT COUNT(*) FROM market WHERE item_no='5555'").fetchone()[0] == 0, "unbekannte Währung → verwerfen"
    db.close()

    # Migration: DB aus der Zeit vor sold_avg bekommt die Spalte nachgerüstet
    import sqlite3 as _sq

    oldp = os.path.join(os.path.dirname(path), "alt.db")
    odb = _sq.connect(oldp)
    odb.execute(
        "CREATE TABLE market (item_type TEXT, item_no TEXT, color_id INTEGER, cond TEXT, fetched_at INTEGER,"
        " sold_times INTEGER, sold_qty INTEGER, sold_qty_avg REAL, sold_min REAL, sold_max REAL, sold_eu_times INTEGER,"
        " sold_de_times INTEGER, stock_lots INTEGER, stock_qty INTEGER, stock_qty_avg REAL, stock_min REAL, source TEXT,"
        " PRIMARY KEY (item_type, item_no, color_id, cond))"
    )
    odb.execute("INSERT INTO market VALUES ('P','1',1,'U',1,1,1,0.5,0.5,0.5,0,0,1,1,0.5,0.5,'feed')")
    odb.commit()
    odb.close()
    mdb = idb.connect(oldp)
    assert "sold_avg" in {r[1] for r in mdb.execute("PRAGMA table_info(market)")}
    m0 = query._market_row(mdb.execute("SELECT * FROM market").fetchone())
    assert m0["sold_avg_price"] == 0.5 and m0["sold_avg_basis"] == "Stück", m0
    mdb.close()
    print("feed: ok")


def test_central_quota(path):
    from bricklink_mcp.central_quota import CentralQuota
    from bricklink_mcp.state import Quota, State

    answers = {"code": 200}
    seen = []

    class Q(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            seen.append(self.path)
            self.send_response(answers["code"])
            self.end_headers()
            self.wfile.write(b'{"detail": "Rest 0"}' if answers["code"] == 429 else b'{"ok": true, "remaining": 299}')

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Q)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    st = State(os.path.join(os.path.dirname(path), "q-state.db"), daily_budget=1000)
    cq = CentralQuota(f"http://127.0.0.1:{srv.server_port}/api/quota/acquire", st, emergency_budget=2)
    cq.acquire("steinaberfein")
    assert "store=steinaberfein" in seen[0] and "class=interactive" in seen[0] and "n=1" in seen[0], seen
    assert st.usage("steinaberfein")["used"] == 1, "lokal mitgebucht"
    answers["code"] = 429
    try:
        cq.acquire("steinaberfein")
    except Quota as exc:
        assert "zentral" in str(exc) and "Rest 0" in str(exc)
    else:
        raise AssertionError("429 muss Quota werfen")
    srv.shutdown()
    srv.server_close()
    # Dienst weg → Notbudget (2) nach BrickLink-Tag, dann Schluss
    down = CentralQuota("http://127.0.0.1:9/api/quota/acquire", st, emergency_budget=2, timeout=0.5)
    down.acquire("steinaberfein")
    down.acquire("steinaberfein")
    try:
        down.acquire("steinaberfein")
    except Quota as exc:
        assert "Notbudget" in str(exc)
    else:
        raise AssertionError("Notbudget erschöpft muss Quota werfen")
    # Abgeschaltet: lokal wie bisher
    off = CentralQuota("", st)
    assert not off.enabled
    off.acquire("dinoland")
    assert st.usage("dinoland")["used"] == 1
    print("central quota: ok")


def test_central_reads(path):
    """Sammler liest über bricklink-data (Fake-Dienst) statt direkt bei BrickLink."""
    class D(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            u = self.path
            if u.startswith("/api/shop/orders"):
                body = {"store": "steinaberfein", "now": 1800000000.5, "orders": [
                    {"order_id": 900, "order_date": "2026-11-20", "status": "Completed", "lots": 1, "subtotal": 1.0, "currency": "EUR",
                     "items": [{"lot_id": 1, "item_type": "P", "item_no": "3070", "color_id": 11, "condition": "N", "qty": 7, "price": 0.05}]},
                    {"order_id": 901, "order_date": "2020-01-01", "status": "Purged", "lots": 1, "items": []}]}
            elif u.startswith("/api/shop/inventory"):
                body = {"store": "steinaberfein", "lots": [
                    {"lot_id": 77, "item_type": "P", "item_no": "3070", "color_id": 11, "condition": "N", "qty": 3, "price": 0.06,
                     "date_added": "2025-01-01", "date_last_sold": "2026-11-20", "stockroom": None, "remarks": "Fach 1"}]}
            elif u.startswith("/api/market/item") and "no=3070" in u and "fx=per_sale" in u and "fresh=1" in u:
                body = {"item_type": "P", "item_no": "3070", "color_id": 11, "fetched_now": True, "age_seconds": 0, "conditions": [
                    {"cond": "N", "sold_times": 100, "sold_qty": 900, "sold_qty_avg_price": 0.04, "sold_avg_price": 0.05, "sold_fx": "per_sale",
                     "stock_lots": 50, "stock_qty": 4000, "stock_qty_avg_price": 0.06, "stock_min": 0.01, "monthly": []},
                    {"cond": "U", "sold_times": 10, "sold_qty": 30, "sold_qty_avg_price": 0.03, "sold_avg_price": 0.035, "sold_fx": "spot",
                     "stock_lots": 5, "stock_qty": 100, "monthly": []}]}
            else:
                self.send_response(404); self.end_headers(); self.wfile.write(b"{}"); return
            data = json.dumps(body).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), D)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    col = Collector(path, {"steinaberfein": FakeApi()}, data_url=f"http://127.0.0.1:{srv.server_port}")
    o = col.sync_orders("steinaberfein")
    assert o["via"] == "bricklink-data" and o["orders"] == 2 and o["items"] == 1, o
    db = idb.connect(path)
    r = db.execute("SELECT status, items_state, order_date FROM orders WHERE order_id='900'").fetchone()
    assert (r["status"], r["items_state"], r["order_date"]) == ("COMPLETED", "ok", "2026-11-20"), dict(r)
    assert db.execute("SELECT status, items_state FROM orders WHERE order_id='901'").fetchone()[1] == "purged"
    assert db.execute("SELECT value FROM meta WHERE key='orders_since:steinaberfein'").fetchone()[0] == "1800000000"
    i = col.sync_inventory("steinaberfein")
    assert i["lots"] == 1 and i["with_last_sold"] == 1, i
    m = col.fetch_market("P", "3070", 11, "N")
    assert m["N"]["sold_fx"] == "per_sale" and m["U"]["sold_fx"] == "spot", m
    row = db.execute("SELECT * FROM market WHERE item_no='3070' AND cond='N'").fetchone()
    assert row["sold_avg"] == 0.05 and row["sold_fx"] == "per_sale" and row["source"] == "feed:store_api", dict(row)
    try:
        col.fetch_market("P", "9999", 1, "N")
    except RuntimeError as exc:
        assert "nicht bepreisbar" in str(exc)
    else:
        raise AssertionError("404 muss als nicht bepreisbar gemeldet werden")
    assert col.plan_crawl() == 0, "kein eigener Crawl, wenn bricklink-data liest"
    # Alte Crawl-Einträge (aus der Zeit vor der Umstellung) dürfen NICHT über bricklink-data
    # (fresh=1 = interaktive Reserve) abgerufen werden — nur On-Demand, der Rest fliegt raus.
    with idb.tx(db):
        idb.enqueue(db, "P", "3070", 11, "N", 10, "crawl")
        idb.enqueue(db, "P", "4444", 1, "N", 10, "crawl")
    res = col.work_queue(max_items=10)
    assert res == {"done": 0, "failed": 0}, res
    assert db.execute("SELECT COUNT(*) FROM fetch_queue").fetchone()[0] == 0, "Crawl-Rest abgeräumt"
    with idb.tx(db):
        idb.enqueue(db, "P", "3070", 11, "N", 100, "ondemand")
    res = col.work_queue(max_items=10)
    assert res == {"done": 1, "failed": 0}, res
    db.close()
    srv.shutdown()
    print("central reads: ok")


if __name__ == "__main__":
    data = os.environ["BRICKLINK_DATA_DIR"]
    p = idb.default_path(data)
    collector = test_collector_and_score(p)
    test_queries(p)
    test_api(p)
    test_mcp_tools(p, collector)
    test_feed(p)
    test_central_quota(p)
    test_central_reads(p)
    print("INSIGHTS TESTS OK")

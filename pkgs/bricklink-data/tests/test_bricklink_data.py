"""Tests ohne Netz gegen einen Fake-BrickLink auf 127.0.0.1. Läuft im nix-`checkPhase` und lokal:

    PYTHONPATH=.:../bricklink-mcp python tests/test_bricklink_data.py
"""

import glob
import http.server
import json
import os
import shutil
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

os.environ["BRICKLINK_STORES"] = "alpha:Alpha,beta:Beta"
for slug in ("ALPHA", "BETA"):
    os.environ[f"BRICKLINK_STORE_{slug}_USERNAME"] = slug.title()
    os.environ[f"BRICKLINK_STORE_{slug}_WEB_TOKEN"] = f"web-{slug.lower()}"
    for part in ("CONSUMER_KEY", "CONSUMER_SECRET", "TOKEN_VALUE", "TOKEN_SECRET"):
        os.environ[f"BRICKLINK_STORE_{slug}_{part}"] = f"{slug.lower()}-{part.lower()}"

from bricklink_mcp import store as bl_store  # noqa: E402
from bricklink_mcp import web as bl_web  # noqa: E402

from bricklink_data import haendler, jobs, priceguide, reports, server, shops, state as st, tools  # noqa: E402
from bricklink_data.context import Context  # noqa: E402
from bricklink_data.lake import Lake  # noqa: E402
from bricklink_data.settings import Settings  # noqa: E402

TODAY = date.today()
D1 = (TODAY - timedelta(days=1)).isoformat()
D2 = TODAY.isoformat()


def us(d: date) -> str:
    return f"{d.month}/{d.day}/{d.year}"


class Fake:
    """Zustand des Fake-BrickLink; die Tests drehen daran."""

    fail_types: set[str] = set()
    items_p = [
        ("3001", "Brick 2 x 4", 5, 1958, "2.3", "11"),
        ("3003", "Brick 2 x 2 & Friends", 5, 1963, "1.2", "5"),
        ("2456", "Brick 2 x 6", 5, 1990, "3.1", ""),
    ]
    items_s = [("7644-1", "MX-81 Hypersonic", 7, 2007, "", "")]
    api_calls: list[tuple[str, dict]] = []
    api_error = False
    affiliate_calls: list[dict] = []
    order_status = "Paid"
    accounts = {"web-alpha": "Alpha", "web-beta": "Beta"}
    dead_tokens: set[str] = set()
    order_requests: list[tuple[str, str]] = []


def _items_xml(type_id: str, rows) -> bytes:
    body = "".join(
        f"<ITEM><ITEMTYPE>{type_id}</ITEMTYPE><ITEMID>{no}</ITEMID><ITEMNAME>{name}</ITEMNAME>"
        f"<CATEGORY>{cat}</CATEGORY><ITEMYEAR>{year}</ITEMYEAR><ITEMWEIGHT>{weight}</ITEMWEIGHT>"
        f"<IMAGECOLOR>{color}</IMAGECOLOR></ITEM>"
        for no, name, cat, year, weight, color in rows
    )
    return f'<?xml version="1.0" encoding="UTF-8"?><CATALOG>{body}</CATALOG>'.encode()


CATALOG = {
    "1": b"<CATALOG><ITEM><ITEMTYPE>P</ITEMTYPE><ITEMTYPENAME>Part</ITEMTYPENAME></ITEM>"
    b"<ITEM><ITEMTYPE>S</ITEMTYPE><ITEMTYPENAME>Set</ITEMTYPENAME></ITEM>"
    b"<ITEM><ITEMTYPE>U</ITEMTYPE><ITEMTYPENAME>Unsorted Lot</ITEMTYPENAME></ITEM></CATALOG>",
    "2": b"<CATALOG><ITEM><CATEGORY>5</CATEGORY><CATEGORYNAME>Brick</CATEGORYNAME></ITEM>"
    b"<ITEM><CATEGORY>7</CATEGORY><CATEGORYNAME>Space & Co</CATEGORYNAME></ITEM></CATALOG>",
    "3": b"<CATALOG><ITEM><COLOR>11</COLOR><COLORNAME>Black</COLORNAME><COLORRGB>212121</COLORRGB><COLORTYPE>Solid</COLORTYPE></ITEM>"
    b"<ITEM><COLOR>5</COLOR><COLORNAME>Red</COLORNAME><COLORRGB>C91A09</COLORRGB><COLORTYPE>Solid</COLORTYPE></ITEM></CATALOG>",
    "5": b"<CODES><ITEM><ITEMTYPE>P</ITEMTYPE><ITEMID>3001</ITEMID><COLOR>Black</COLOR><CODENAME>300126</CODENAME></ITEM>"
    b"<ITEM><ITEMTYPE>P</ITEMTYPE><ITEMID>3001</ITEMID><COLOR>Red</COLOR><CODENAME>300121</CODENAME></ITEM>"
    b"<ITEM><ITEMTYPE>P</ITEMTYPE><ITEMID>3003</ITEMID><COLOR>Mystery</COLOR><CODENAME>1</CODENAME></ITEM></CODES>",
}


def _inventory(token: str) -> bytes:
    if token != "web-alpha":
        return b"<INVENTORY></INVENTORY>"
    return (
        b"<INVENTORY>"
        b"<ITEM><LOTID>1</LOTID><DATEADDED>10/25/2022</DATEADDED><DATELASTSOLD>1/2/2026 4:36:00 AM</DATELASTSOLD>"
        b"<ITEMTYPE>P</ITEMTYPE><ITEMID>3001</ITEMID><COLOR>11</COLOR><QTY>10</QTY><PRICE>0.30</PRICE>"
        b"<MYCOST>0.05</MYCOST><CONDITION>N</CONDITION><REMARKS>Regal A1</REMARKS><STOCKROOM>N</STOCKROOM></ITEM>"
        b"<ITEM><LOTID>2</LOTID><DATEADDED>1/1/2020</DATEADDED><ITEMTYPE>P</ITEMTYPE><ITEMID>2456</ITEMID>"
        b"<COLOR>5</COLOR><QTY>3</QTY><PRICE>1.00</PRICE><CONDITION>U</CONDITION><STOCKROOM>Y</STOCKROOM>"
        b"<STOCKROOMID>B</STOCKROOMID></ITEM></INVENTORY>"
    )


def _orders(token: str, form: dict) -> bytes:
    if token != "web-alpha":
        return b""
    start = date(int(form["fYY"]), int(form["fMM"]), int(form["fDD"]))
    end = date(int(form["tYY"]), int(form["tMM"]), int(form["tDD"]))
    Fake.order_requests.append((start.isoformat(), end.isoformat()))
    orders = [
        (100, TODAY - timedelta(days=400), "Completed", "anna", "Germany", "20.00", "4.00", "24.00",
         [("3001", "11", 5, "0.30", "0.05", "N"), ("2456", "5", 1, "1.00", "", "U")]),
        (200, TODAY - timedelta(days=10), Fake.order_status, "Anna", "Germany", "9.00", "3.00", "12.00",
         [("3001", "11", 30, "0.30", "0.05", "N")]),
        (300, TODAY - timedelta(days=5), "Cancelled", "bob", "France", "99.00", "0", "99.00",
         [("7644-1", "0", 1, "99.00", "", "U")]),
    ]
    body = ""
    for oid, when, status, buyer, loc, total, ship, grand, lines in orders:
        if not start <= when <= end:
            continue
        items = "".join(
            f"<ITEM><ITEMID>{no}</ITEMID><ITEMTYPE>{'S' if '-' in no else 'P'}</ITEMTYPE><COLOR>{color}</COLOR>"
            f"<QTY>{qty}</QTY><PRICE>{price}</PRICE><MYCOST>{cost}</MYCOST><CONDITION>{cond}</CONDITION>"
            f"<CATEGORY>5</CATEGORY><LOTID>{oid}{i}</LOTID></ITEM>"
            for i, (no, color, qty, price, cost, cond) in enumerate(lines)
        )
        body += (
            f"<ORDER><ORDERID>{oid}</ORDERID><ORDERDATE>{us(when)}</ORDERDATE><BUYER>{buyer}</BUYER>"
            f"<ORDERSTATUS>{status}</ORDERSTATUS><LOCATION>{loc}</LOCATION><ORDERTOTAL>{total}</ORDERTOTAL>"
            f"<ORDERSHIPPING>{ship}</ORDERSHIPPING><BASEGRANDTOTAL>{grand}</BASEGRANDTOTAL>"
            f"<BASECURRENCYCODE>EUR</BASECURRENCYCODE><ORDERLOTS>{len(lines)}</ORDERLOTS>"
            f"<ORDERITEMS>{sum(l[2] for l in lines)}</ORDERITEMS>{items}</ORDER>"
        )
    return f"<ORDERS>{body}</ORDERS>".encode() if body else b""


class Handler(http.server.BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str = "text/xml") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def do_GET(self):  # noqa: N802
        url = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/www/catalogDownload.asp":
            view = q["viewType"]
            if view == "0":
                kind = q["itemType"]
                if kind in Fake.fail_types or kind == "U":
                    return self._send(500, b"boom")
                return self._send(200, _items_xml(kind, Fake.items_p if kind == "P" else Fake.items_s))
            return self._send(200, CATALOG[view])
        if url.path in ("/api/colors", "/api/categories"):
            Fake.api_calls.append((url.path, q))
            data = (
                [{"color_id": 11, "color_name": "Black", "color_code": "212121", "color_type": "Solid"},
                 {"color_id": 5, "color_name": "Red", "color_code": "C91A09", "color_type": "Solid"}]
                if url.path == "/api/colors"
                else [{"category_id": 5, "category_name": "Brick", "parent_id": 0}]
            )
            return self._send(200, json.dumps({"meta": {"code": 200}, "data": data}).encode(), "application/json")
        if url.path in ("/api/orders", "/api/inventories") or url.path.startswith("/api/orders/"):
            Fake.api_calls.append((url.path, q))
            alpha = "alpha-consumer_key" in (self.headers.get("Authorization") or "")
            item = lambda kind, no, name: {"type": kind, "no": no, "name": name, "category_id": 5}  # noqa: E731
            if url.path == "/api/inventories":
                data = [
                    {"inventory_id": 1, "item": item("PART", "3001", "Brick 2 x 4"), "color_id": 11, "new_or_used": "N",
                     "quantity": 10, "unit_price": "0.3000", "my_cost": "0.0500", "date_created": "2022-10-25T04:00:00.000Z",
                     "is_stock_room": False, "is_retain": False, "remarks": "Regal A1"},
                    {"inventory_id": 2, "item": item("PART", "2456", "Brick 2 x 6"), "color_id": 5, "new_or_used": "U",
                     "quantity": 3, "unit_price": "1.0000", "is_stock_room": True, "stock_room_id": "B", "is_retain": False},
                ]
            elif url.path == "/api/orders":
                head = lambda oid, days, status, buyer, sub, grand, lots, n: {  # noqa: E731
                    "order_id": oid, "date_ordered": f"{TODAY - timedelta(days=days)}T10:00:00.000Z", "status": status,
                    "buyer_name": buyer, "unique_count": lots, "total_count": n,
                    "cost": {"currency_code": "EUR", "subtotal": sub, "grand_total": grand}, "payment": {"method": "PayPal"}}
                data = (
                    [head(100, 400, "COMPLETED", "anna", "2.5000", "6.5000", 2, 6), head(50, 900, "PURGED", "carl", "5.0000", "8.0000", 1, 1)]
                    if q.get("filed") == "true"
                    else [head(200, 10, "PAID", "Anna", "9.0000", "12.0000", 1, 30), head(300, 5, "CANCELLED", "bob", "99.0000", "99.0000", 1, 1)]
                )
            else:
                line = lambda kind, no, name, color, qty, price, cond: {  # noqa: E731
                    "inventory_id": 7, "item": item(kind, no, name), "color_id": color, "quantity": qty,
                    "unit_price": price, "unit_price_final": price, "new_or_used": cond}
                data = {
                    "100": [[line("PART", "3001", "Brick 2 x 4", 11, 5, "0.3000", "N")], [line("PART", "2456", "Brick 2 x 6", 5, 1, "1.0000", "U")]],
                    "200": [[line("PART", "3001", "Brick 2 x 4", 11, 30, "0.3000", "N")]],
                    "300": [[line("SET", "7644-1", "MX-81 Hypersonic", 0, 1, "99.0000", "U")]],
                }[url.path.split("/")[3]]
            return self._send(200, json.dumps({"meta": {"code": 200}, "data": data if alpha else []}).encode(), "application/json")
        if url.path.startswith("/api/items/") and url.path.endswith("/subsets"):
            Fake.api_calls.append((url.path, q))
            entry = lambda kind, no, color, qty, **kw: {"item": {"no": no, "name": no, "type": kind, "category_id": 5},  # noqa: E731
                                                       "color_id": color, "quantity": qty, "extra_quantity": 0,
                                                       "is_alternate": False, "is_counterpart": False, **kw}
            data = [{"match_no": 0, "entries": [entry("PART", "3001", 11, 4)]},
                    {"match_no": 0, "entries": [entry("PART", "3001", 5, 2)]},
                    {"match_no": 1, "entries": [entry("PART", "3003", 11, 1, is_alternate=True)]}]
            return self._send(200, json.dumps({"meta": {"code": 200}, "data": data}).encode(), "application/json")
        if url.path.startswith("/api/items/"):
            Fake.api_calls.append((url.path, q))
            if Fake.api_error:
                return self._send(200, json.dumps({"meta": {"code": 400, "description": "BAD", "message": "nope"}}).encode(), "application/json")
            _, _, _, kind, no, _ = url.path.split("/")
            sold = q["guide_type"] == "sold"
            data = {
                "min_price": "0.1000", "max_price": "0.5000", "avg_price": "0.3000", "qty_avg_price": "0.2500",
                "unit_quantity": 4 if sold else 7, "total_quantity": 40 if sold else 700,
                "price_detail": (
                    [{"quantity": 10, "unit_price": "0.2000", "date_ordered": "2026-10-03T10:00:00.000Z",
                      "buyer_country_code": "DE", "seller_country_code": "DE"},
                     {"quantity": 30, "unit_price": "0.3000", "date_ordered": "2026-11-05T10:00:00.000Z",
                      "buyer_country_code": "US", "seller_country_code": "DE"}] + list(getattr(Fake, "extra_sales", []))
                    if sold else []
                ),
            }
            if no == "2456":
                data.update(unit_quantity=1, total_quantity=2, qty_avg_price="2.0000", price_detail=[])
            return self._send(200, json.dumps({"meta": {"code": 200}, "data": data}).encode(), "application/json")
        self._send(404, b"")

    def do_POST(self):  # noqa: N802
        url = urlsplit(self.path)
        raw = self._body()
        token = (self.headers.get("x-bl-session-token") or "").removeprefix("session-")
        if url.path == "/session":
            client = json.loads(raw)["clientToken"]
            if client in Fake.dead_tokens:
                return self._send(400, b"")
            return self._send(200, json.dumps({"sessionToken": f"session-{client}"}).encode(), "application/json")
        if url.path == "/www/v2/wanted/list.page":
            name = Fake.accounts.get(token, "?")
            return self._send(200, f"<script>var username = '{name}'; var userID = '1';</script>".encode(), "text/html")
        if url.path == "/www/invExcelFinal.asp":
            return self._send(200, _inventory(token))
        if url.path == "/www/orderExcelFinal.asp":
            body = _orders(token, {k: v[0] for k, v in parse_qs(raw.decode()).items()})
            if not body:
                self.send_response(302)
                self.send_header("Location", "/error.page?error=EOF")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            return self._send(200, body)
        if url.path == "/affiliate/price_guide_batch":
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            limit = getattr(Fake, "affiliate_max_body", None)
            if limit is not None and len(raw) > limit:
                Fake.affiliate_413 = getattr(Fake, "affiliate_413", 0) + 1
                return self._send(413, b"<html>413 Request Entity Too Large</html>", "text/html")
            batch = json.loads(raw)
            Fake.affiliate_calls.append({"query": q, "size": len(batch), "key": q.get("api_key")})
            n = getattr(Fake, "affiliate_429_after", None)
            if n is not None and q.get("api_key") == "keyA" and len([c for c in Fake.affiliate_calls if c["key"] == "keyA"]) > n:
                return self._send(429, json.dumps({"meta": {"code": 429, "description": "TOO_MANY", "message": "Daily API call limit exceeded"}}).encode(), "application/json")
            block = {"unit_quantity": 20, "total_quantity": getattr(Fake, "affiliate_lots", 4), "min_price": "0.1", "max_price": "0.9",
                     "total_price": "2.0", "total_qty_price": "8.0"}
            empty = {"unit_quantity": 0, "total_quantity": 0, "min_price": "N/A", "max_price": "N/A",
                     "total_price": "N/A", "total_qty_price": "N/A"}
            act = getattr(Fake, "affiliate_active", None)
            def blk(e):
                return block if act is None or (e["item"]["no"], e["color_id"]) in act else empty
            omit = getattr(Fake, "affiliate_omit", set())
            data = [{"item": e["item"], "color_id": e["color_id"], "inventory_new": blk(e), "inventory_used": empty,
                     "ordered_new": blk(e), "ordered_used": empty} for e in batch
                    if (e["item"]["no"], e["color_id"]) not in omit]
            return self._send(200, json.dumps({"meta": {"code": 200, "description": "OK", "message": "OK"}, "data": data}).encode(), "application/json")
        self._send(404, b"")

    def log_message(self, *_a):
        return


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_port}"
bl_web.SESSION_URL = f"{BASE}/session"
bl_web.WWW = f"{BASE}/www/"
bl_web.RETRY_DELAYS = (None,)
bl_store.BASE = f"{BASE}/api"
os.environ["BRICKLINK_AFFILIATE_BASE"] = f"{BASE}/affiliate"
os.environ["BRICKLINK_DATA_SHOP_API_OVERLAY"] = "0"  # eigener Test (test_read_api)
for name, value in (("CATALOG_PAUSE", "0"), ("API_PAUSE", "0"), ("AFFILIATE_PAUSE", "0"), ("API_BUDGET", "7")):
    os.environ[f"BRICKLINK_DATA_{name}"] = value


def ctx_for(**env: str) -> Context:
    os.environ["BRICKLINK_DATA_DIR"] = env.pop("data_dir", None) or tempfile.mkdtemp()
    # Vorwerte sichern und NACHHER wiederherstellen — ein bloßes del würde eine global
    # gesetzte Abschaltung (z.B. SHOP_API_OVERLAY=0) entfernen und spätere Tests anders laufen lassen.
    saved = {k: os.environ.get(k) for k in env}
    for key, value in env.items():
        os.environ[key] = value
    try:
        return Context.open(Settings.from_env())
    finally:
        for key, prev in saved.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev


def rows(ctx: Context, dataset: str, day: str, sql: str = "*", tail: str = ""):
    con = ctx.lake.con()
    try:
        return con.execute(f"SELECT {sql} FROM read_parquet('{ctx.lake.glob(dataset, day)}', union_by_name=true) {tail}").fetchall()
    finally:
        con.close()


def test_catalog(ctx: Context) -> None:
    Fake.fail_types = set()
    out = jobs.run_job(ctx, "catalog", D1)
    assert out["ok"] and out["items"] == 4 and out["items_per_type"] == {"P": 3, "S": 1}, out
    assert out["part_colors"] == 2 and out["unknown_code_colors"] == ["Mystery"], out
    assert ctx.state.get("snapshot:catalog") == D1
    got = rows(ctx, "catalog/items", D1, "item_no, name, year, weight, image_color", "WHERE item_no = '3003'")
    assert got == [("3003", "Brick 2 x 2 & Friends", 1963, 1.2, 5)], got  # nacktes & überlebt
    assert sorted(rows(ctx, "catalog/part_colors", D1, "item_no, color_id, code")) == [("3001", 5, "300121"), ("3001", 11, "300126")]
    assert os.path.exists(os.path.join(ctx.settings.data_dir, "raw", D1, "catalog-items-P.xml.zst"))

    # Tag 2: Sets scheitern → Vortag wird übernommen, der Lauf bleibt grün; ein neues Teil kommt dazu.
    Fake.fail_types = {"S"}
    Fake.items_p = Fake.items_p + [("9999", "Brandneu", 5, 2026, "1", "11")]
    out = jobs.run_job(ctx, "catalog", D2)
    assert out["ok"] and out["carried_types"] == {"S": D1}, out
    assert rows(ctx, "catalog/items", D2, "count(*)")[0][0] == 5
    Fake.fail_types = set()
    print("catalog: ok")


def test_shops(ctx: Context) -> None:
    Fake.order_requests.clear()
    out = jobs.run_job(ctx, "shops", D1)
    assert out["ok"], out
    assert out["alpha"]["inventory_lots"] == 2 and out["alpha"]["orders"] == 3 and out["alpha"]["backfill"], out
    assert out["beta"]["orders"] == 0 and out["beta"]["inventory_lots"] == 0, out
    # Erster Lauf: jahresweise ab Startjahr (der Fake zählt nur Alphas Anfragen).
    assert len(Fake.order_requests) == TODAY.year - ctx.settings.orders_start_year + 1, Fake.order_requests
    inv = rows(ctx, "shop/inventory", D1, "lot_id, item_no, color_id, qty, price, my_cost, stockroom, date_last_sold", "ORDER BY lot_id")
    assert inv[0][:6] == (1, "3001", 11, 10, 0.3, 0.05) and inv[0][6] is None and str(inv[0][7]) == "2026-01-02", inv
    assert inv[1][6] == "B", inv
    head = rows(ctx, "shop/orders", D1, "order_id, status, buyer_hash, grand_total, lots, items", "ORDER BY order_id")
    assert [h[0] for h in head] == [100, 200, 300] and head[1][1] == "Paid", head
    # Käufer nur als Hash, gleich für „anna" und „Anna"
    assert head[0][2] == head[1][2] and head[0][2] != head[2][2] and "anna" not in str(head), head
    assert head[1][3:] == (12.0, 1, 30), head

    # Tag 2: nur das jüngste Fenster; die alte Bestellung bleibt, die geänderte wird ersetzt.
    Fake.order_requests.clear()
    Fake.order_status = "Shipped"
    out = jobs.run_job(ctx, "shops", D2)
    assert out["ok"] and not out["alpha"]["backfill"], out
    assert out["alpha"]["orders"] == 3 and out["alpha"]["kept_orders"] == 1 and out["alpha"]["fetched_orders"] == 2, out
    assert len(Fake.order_requests) == 1, Fake.order_requests
    head = dict(rows(ctx, "shop/orders", D2, "order_id, status"))
    assert head == {100: "Completed", 200: "Shipped", 300: "Cancelled"}, head
    assert rows(ctx, "shop/order_items", D2, "count(*), sum(qty)")[0] == (4, 37)

    # Vertauschtes Web-Token: Konto passt nicht zum Shop → nichts wird als dieser Shop abgelegt.
    Fake.accounts["web-beta"] = "Alpha"
    out = jobs.run_job(ctx, "shops", D2)
    assert not out["ok"] and "FALSCHEN Shop" in out["error"], out
    Fake.accounts["web-beta"] = "Beta"
    print("shops: ok")


def test_priceguide_store_api(ctx: Context) -> None:
    # Universum: 3001 schwarz+rot, 3003 rot (Bildfarbe), 9999 schwarz, Set 7644-1, 2456 rot (nur Lager).
    everything = dict(priceguide.universe(ctx))
    assert everything == {
        ("P", "3001", 11): 0, ("P", "3001", 5): 1, ("P", "3003", 5): 1, ("P", "9999", 11): 1,
        ("S", "7644-1", 0): 0, ("P", "2456", 5): 0,
    }, everything

    # Budget 7 je Shop = 14 Requests: drei eigene Item-Farben mit 4 Blöcken (12), dann eine
    # fremde mit 2 Blöcken (14). Die nächste bekäme nichts mehr.
    Fake.api_calls.clear()
    out = jobs.run_job(ctx, "priceguide", D2)
    assert out["ok"] and out["backend"] == "store_api", out
    assert out["requests"] == 14 and out["fetched"] == 4 and out["remaining"] == 2, out
    assert sorted(out["exhausted"]) == ["alpha", "beta"], out
    assert ctx.state.used("alpha") == 7 and ctx.state.used("beta") == 7
    first = [c[0].split("/")[4] for c in Fake.api_calls[:12]]
    assert set(first) == {"3001", "2456", "7644-1"}, first  # eigenes Sortiment zuerst
    assert Fake.api_calls[0][1]["currency_code"] == "EUR"
    got = rows(ctx, "priceguide", D2, "item_no, color_id, ord_new_lots, ord_new_units, ord_new_qty_avg, inv_new_units, ord_new_monthly", "WHERE item_no = '3001' AND color_id = 11")
    assert got[0][:6] == ("3001", 11, 4, 40, 0.25, 700), got
    assert json.loads(got[0][6]) == [
        {"month": "2026-10", "times": 1, "qty": 10, "revenue": 2.0, "unit_price_sum": 0.2},
        {"month": "2026-11", "times": 1, "qty": 30, "revenue": 9.0, "unit_price_sum": 0.3},
    ], got
    # Fremdes Item: nur die Verkaufsblöcke, Angebot bleibt leer.
    other = rows(ctx, "priceguide", D2, "ord_used_lots, inv_new_lots", "WHERE source = 'store_api' AND inv_new_lots IS NULL")
    assert other == [(4, None)], other
    assert out["coverage"] == {"universe": 6, "fresh_1d": 4, "fresh_7d": 4, "fresh_30d": 4}, out

    # Zweiter Lauf am selben Tag: Budget ist weg → kein Request, klarer Fehler statt stiller Leere.
    Fake.api_calls.clear()
    out = jobs.run_job(ctx, "priceguide", D2)
    assert not out["ok"] and "Kein einziger" in out["error"] and not Fake.api_calls, out

    # Nächster Tag (frisches Budget simuliert): die zwei offenen kommen dran, das eigene
    # Sortiment NICHT schon wieder (own_refresh_days).
    todo = priceguide.queue(ctx, (TODAY + timedelta(days=1)).isoformat(), list(everything.items()))
    assert [k for k, _t in todo[:2]] == sorted(k for k in everything if k not in {("P", "3001", 11), ("P", "2456", 5), ("S", "7644-1", 0)} and ctx.state.seen().get(k) is None), todo
    late = priceguide.queue(ctx, (TODAY + timedelta(days=20)).isoformat(), list(everything.items()))
    # Eigenes Sortiment nach Shop-Absatz: 3001 schwarz (35 Stück) vor 2456 (1 Stück + Lager) vor dem Set.
    assert [k for k, t in late[:3]] == [("P", "3001", 11), ("P", "2456", 5), ("S", "7644-1", 0)], late
    print("priceguide store_api: ok")


def test_priceguide_errors() -> None:
    ctx = ctx_for(BRICKLINK_DATA_API_BUDGET="500")
    keep = Fake.items_p
    Fake.items_p = [(str(4000 + i), f"Teil {i}", 5, 2020, "1", "11") for i in range(40)]
    try:
        jobs.run_job(ctx, "catalog", D2)
        Fake.api_error = True
        Fake.api_calls.clear()
        out = jobs.run_job(ctx, "priceguide", D2)
    finally:
        Fake.api_error = False
        Fake.items_p = keep
    # Jedes Item scheitert; nach 20 Fehlern in Folge ist Schluss, statt das Budget zu verbrennen.
    assert not out["ok"] and "abgebrochen" in out["error"], out
    assert len(Fake.api_calls) == 20 and not ctx.state.seen(), (len(Fake.api_calls), ctx.state.seen())
    print("priceguide Fehlerserie: ok")


def test_priceguide_multikey() -> None:
    # Zwei Keys; der erste meldet beim zweiten Batch Tageslimit (429) → Rotation fällt auf den
    # zweiten Key, derselbe Batch wird wiederholt, nichts geht verloren.
    ctx = ctx_for(BRICKLINK_AFFILIATE_APIKEY="keyA , keyB", BRICKLINK_DATA_AFFILIATE_BATCH="2")
    jobs.run_job(ctx, "catalog", D2)
    Fake.affiliate_calls.clear()
    Fake.affiliate_429_after = 1  # erster Batch ok, danach meldet keyA 429
    try:
        out = jobs.run_job(ctx, "priceguide", D2)
    finally:
        Fake.affiliate_429_after = None
    assert out["ok"] and out["backend"] == "affiliate" and out["keys"] == 2, out
    assert out["fetched"] == out["universe"] == 5 and out.get("exhausted_keys") == 1, out
    # keyA zweimal (1 ok + 1×429), dann keyB für die restlichen Batches.
    used = [c["key"] for c in Fake.affiliate_calls]
    assert used.count("keyA") == 2 and "keyB" in used, used
    assert used[-1] == "keyB", used
    print("priceguide multikey: ok")


def test_priceguide_affiliate_cap() -> None:
    # 50%-Deckel: 1 Key, cap 2 Requests/Tag, batch 2, Universum 5 → b0+b1 (4 Item-Farben) laufen,
    # b2 würde den dritten Request buchen → über cap → Key raus, Rest bleibt für morgen.
    ctx = ctx_for(BRICKLINK_AFFILIATE_APIKEY="own-key", BRICKLINK_DATA_AFFILIATE_BATCH="2",
                  BRICKLINK_AFFILIATE_DAILY_REQUESTS="2")
    jobs.run_job(ctx, "catalog", D2)
    Fake.affiliate_calls.clear()
    out = jobs.run_job(ctx, "priceguide", D2)
    assert out["ok"] and out["requests"] == 2 and out["fetched"] == 4 and out["remaining"] == 1, out
    assert out.get("capped_keys") == 1 and not out.get("aborted"), out
    assert len(Fake.affiliate_calls) == 2, Fake.affiliate_calls
    # Zweiter Lauf am selben Tag: Deckel schon erreicht → kein einziger Request mehr.
    Fake.affiliate_calls.clear()
    out2 = jobs.run_job(ctx, "priceguide", D2)
    assert not Fake.affiliate_calls and not out2["ok"] and "Kein einziger" in out2["error"], (Fake.affiliate_calls, out2)
    print("priceguide affiliate cap: ok")


def test_priceguide_body_limits() -> None:
    # a) Größen-Batches: Grenze 150 B → je Batch höchstens 2 Einträge (~50 B je Eintrag).
    ctx = ctx_for(BRICKLINK_AFFILIATE_APIKEY="own-key", BRICKLINK_DATA_AFFILIATE_MAX_BODY="150")
    jobs.run_job(ctx, "catalog", D2)
    Fake.affiliate_calls.clear()
    out = jobs.run_job(ctx, "priceguide", D2)
    sizes = [c["size"] for c in Fake.affiliate_calls]
    assert out["ok"] and out["fetched"] == 5 and max(sizes) <= 2 and sum(sizes) == 5, (out, sizes)
    # b) 413 vom Server: Body erlaubt 10 KB, nginx nur 150 B → teilen bis es passt, nichts geht verloren.
    ctx = ctx_for(BRICKLINK_AFFILIATE_APIKEY="own-key", BRICKLINK_DATA_AFFILIATE_MAX_BODY="10000")
    jobs.run_job(ctx, "catalog", D2)
    Fake.affiliate_calls.clear()
    Fake.affiliate_413 = 0
    Fake.affiliate_max_body = 150
    try:
        out = jobs.run_job(ctx, "priceguide", D2)
    finally:
        Fake.affiliate_max_body = None
    assert out["ok"] and out["fetched"] == 5 and out.get("split_413", 0) >= 1 and Fake.affiliate_413 >= 1, out
    assert not out.get("errors"), out
    print("priceguide body limits: ok")


def test_unpriced() -> None:
    # BrickLink lässt eine Kombination trotz 200 OK weg → als nicht bepreisbar vermerkt, kein
    # Fehler, nicht am selben Tag erneut angefragt, Abdeckung 100 % des Bepreisbaren.
    ctx = ctx_for(BRICKLINK_AFFILIATE_APIKEY="own-key")
    jobs.run_job(ctx, "catalog", D2)
    Fake.affiliate_omit = {("3001", 5)}
    try:
        out = jobs.run_job(ctx, "priceguide", D2)
    finally:
        Fake.affiliate_omit = set()
    assert out["ok"] and out["unpriced"] == 1 and out["unpriced_known"] == 1, out
    assert out["coverage"]["universe"] == out["universe"] - 1 and out["coverage"]["fresh_1d"] == out["universe"] - 1, out
    todo = [k for k, _t in priceguide.queue(ctx, D2, priceguide.universe(ctx))]
    assert ("P", "3001", 5) not in todo and todo == [], todo
    # Lauf, in dem NUR Nicht-Bepreisbares ansteht und wieder fehlt: kein Fehler.
    with __import__("sqlite3").connect(os.path.join(ctx.settings.data_dir, "state.db")) as db:
        db.execute("DELETE FROM pg_unpriced")
    Fake.affiliate_omit = {("3001", 5)}
    try:
        only = jobs.run_job(ctx, "priceguide", D2)
    finally:
        Fake.affiliate_omit = set()
    assert only["ok"] and only["queued"] == 1 and only["unpriced"] == 1 and only["fetched"] == 0, only
    later = (TODAY + timedelta(days=8)).isoformat()
    assert ("P", "3001", 5) in [k for k, _t in priceguide.queue(ctx, later, priceguide.universe(ctx))]
    print("unpriced: ok")


def test_sales() -> None:
    from bricklink_data import sales

    # Dedup-Kern: Multimenge gegen den Vorstand, unabhängig vom Datum.
    a = {"quantity": 1, "unit_price": "1", "date_ordered": "2026-11-01T00:00:00.120Z"}
    b = {"quantity": 2, "unit_price": "1", "date_ordered": "2026-11-02T00:00:00.000Z"}
    late = {"quantity": 3, "unit_price": "1", "date_ordered": "2017-04-27T23:39:50.920Z"}
    fresh, seen, gone = sales.diff_lines([a, b], None)
    assert len(fresh) == 2 and gone == 0 and fresh[0][0] == "2026-11-01 00:00:00.120", fresh  # ms bleiben
    fresh, seen2, _ = sales.diff_lines([a, b], seen)
    assert fresh == [] and seen2 == seen, fresh  # nichts Neues
    fresh, seen3, _ = sales.diff_lines([a, b, dict(b)], seen)
    assert len(fresh) == 1, fresh  # zweites identisches Lot derselben Bestellung
    fresh, _, _ = sales.diff_lines([late, a, b, dict(b)], seen3)
    assert [f[0] for f in fresh] == ["2017-04-27 23:39:50.920"], fresh  # Nachzügler mit altem Datum
    fresh, _, gone = sales.diff_lines([b], seen3)  # Älteres fiel aus dem Fenster
    assert fresh == [] and gone == 2, (fresh, gone)

    ctx = ctx_for(BRICKLINK_AFFILIATE_APIKEY="own-key", BRICKLINK_DATA_API_BUDGET="500", BRICKLINK_DATA_SALES_RESERVE="0",
                  BRICKLINK_DATA_SALES_FLUSH_ROWS="3",  # Zeilengrenze greift mehrfach
                  BRICKLINK_DATA_SALES_REFRESH_SHARE="0.3", BRICKLINK_DATA_SALES_REFRESH_MIN_DAYS="1")
    jobs.run_job(ctx, "catalog", D2)
    jobs.run_job(ctx, "shops", D2)
    jobs.run_job(ctx, "priceguide", D2)
    tg = sales.targets(ctx)
    assert tg and tg[0][1] == 0 and all(x[0][3] == "N" for x in tg), tg[:3]  # eigenes zuerst
    with_sales = len([x for x in tg if x[0][1] != "2456"])  # 2456 hat im Fake keine Einzelverkäufe
    Fake.api_calls.clear()
    out = jobs.run_job(ctx, "sales", D2)
    assert out["ok"] and out["fetched"] == len(tg) and out["lines"] == 2 * with_sales, out
    assert all("/price" in c[0] and c[1]["guide_type"] == "sold" for c in Fake.api_calls)
    # Gleicher Tag: nichts fällig.
    again = jobs.run_job(ctx, "sales", D2)
    assert again["ok"] and again["requests"] == 0 and again["lines"] == 0, again
    # Vier Tage später, ohne Änderung im Affiliate-Stand: nichts fällig (kein blindes Neuholen).
    later = (TODAY + timedelta(days=4)).isoformat()
    quiet = jobs.run_job(ctx, "sales", later)
    assert quiet["ok"] and quiet["requests"] == 0, quiet
    # Der Affiliate-Stand zeigt neue Verkäufe (Zahl ändert sich) → genau diese Ziele werden nachgeführt.
    Fake.affiliate_lots = 5
    try:
        jobs.run_job(ctx, "priceguide", later)
    finally:
        Fake.affiliate_lots = 4
    Fake.extra_sales = [
        {"quantity": 5, "unit_price": "0.2500", "date_ordered": "2026-11-20T09:00:00.000Z", "buyer_country_code": "FR", "seller_country_code": "NL"},
        {"quantity": 30, "unit_price": "0.3000", "date_ordered": "2026-11-05T10:00:00.000Z", "buyer_country_code": "US", "seller_country_code": "DE"},
    ]
    try:
        third = jobs.run_job(ctx, "sales", later)
    finally:
        Fake.extra_sales = []
    assert third["ok"] and third["lines"] == 2 * with_sales, third
    # Nachkaufen/Ganzer Markt: Händler aus DE, je Ziel bis zu seinem Abruf. 3001/Schwarz/neu: 10 @0,20 + 2 × 30 @0,30.
    alle = tools.run(ctx, "nachkaufen", {"view": "alle", "days": "365", "limit": "100"})
    black = next(r for r in alle["rows"] if (r["item_no"], r["color_id"], r["cond"]) == ("3001", 11, "N"))
    assert black["sales"] == 3 and black["price"] == 0.3 and black["units_month"] == round(70 / 365 * 30, 1), black
    assert black["own_qty"] == 10 and black["name"] == "Brick 2 x 4" and "ItemImage/PT/11/3001" in black["img"], black
    assert alle["total"] == with_sales and alle["columns"][0]["kind"] == "item", alle["total"]
    fehlt = tools.run(ctx, "nachkaufen", {"view": "fehlt", "days": "365", "min_sales": "3"})
    assert all(r["own_qty"] == 0 for r in fehlt["rows"]) and fehlt["total"] == with_sales - 1, fehlt["total"]
    assert fehlt["summary"][0]["value"] == fehlt["total"]
    # Marktzeilen liegen einmal im Speicher, nicht je Shop (live 4 × 96 MB, 2026-12-29); der Bestand bleibt der des Shops.
    tools._cache.clear()
    per = {shop: tools.run(ctx, "nachkaufen", {"view": "alle", "days": "365", "limit": "100", "store": shop}) for shop in ("", "alpha", "beta")}
    assert sum(len(v) for k, (_t, _v, v) in tools._cache.items() if "nachkaufen" in k and isinstance(v, list)) == with_sales
    own = {shop: {r["own_qty"] for r in p["rows"] if (r["item_no"], r["color_id"], r["cond"]) == ("3001", 11, "N")} for shop, p in per.items()}
    assert own == {"": {10}, "alpha": {10}, "beta": {0}}, own
    # Beziehungsgraph auf echten Job-Daten: läuft durch, Cross-Selling liefert eine Liste (Details: test_relations).
    rel = jobs.run_job(ctx, "relations", later)
    assert rel["ok"] and rel["edges"] >= 0, rel
    assert tools.run(ctx, "crossselling", {})["columns"][0]["kind"] == "item"
    st = jobs.status(ctx)
    assert st["jobs"]["sales"]["last_run_ok"] and st["snapshots"]["sales/lines"]["days"] == 2
    assert st["priceguide"]["sales"]["fetched_total"] == len(tg) == st["priceguide"]["sales"]["targets"]
    # Fake 2456 meldet 1 Verkauf, liefert aber keine Einzelzeile → als gekappt gezählt; sonst max. 4 Einträge.
    assert third["capped_lists"] == 1 and third["max_list"] == 4, third

    # Planung: 10 Erstabrufe + 10 Nachführungen, Anteil 0,3 → unter den ersten 10 genau 3 Nachführungen.
    fake_targets = [(("P", f"f{i}", 1, "N"), 1, 100 - i) for i in range(10)] + [(("P", f"r{i}", 1, "N"), 1, 50 - i) for i in range(10)]
    curs = {("P", f"r{i}", 1, "N"): {"fetched": D1, "lots": 0} for i in range(10)}
    order = sales.plan(ctx, D2, fake_targets, curs)
    assert len(order) == 20 and sum(1 for x in order[:10] if x[1].startswith("r")) == 3, order[:10]
    assert order[0] == ("P", "f0", 1, "N"), order[:3]  # meistverkaufter Erstabruf zuerst
    # Gewicht (4. Feld) schlägt die Verkaufsanzahl: f9 hat wenig Verkäufe, aber den meisten Umsatz.
    weighted = [(t, tier, lots, 1000.0 if t[1] == "f9" else float(lots)) for t, tier, lots in fake_targets]
    assert sales.plan(ctx, D2, weighted, curs)[0] == ("P", "f9", 1, "N")
    tg_w = sales.targets(ctx)
    assert all(len(x) == 4 for x in tg_w) and ctx.settings.sales_order == "revenue"
    market = [x for x in tg_w if x[1] == 1]
    assert [x[3] for x in market] == sorted((x[3] for x in market), reverse=True), market  # Markt nach Umsatz
    assert ctx.state.get("sales:next") is not None
    # Standard: frühestens nach 7 Tagen nachführen — gestern Abgefragtes bleibt liegen.
    strict = ctx_for()
    assert strict.settings.sales_refresh_min_days == 7 and strict.settings.sales_refresh_share == 0.15
    assert all(x[1].startswith("f") for x in sales.plan(strict, D2, fake_targets, curs)), "zu früh nachgeführt"
    week = (date.fromisoformat(D1) + timedelta(days=7)).isoformat()
    assert any(x[1].startswith("r") for x in sales.plan(strict, week, fake_targets, curs))
    print("sales: ok")


def test_discover() -> None:
    # Teile × alle Farben (inkl. 0); aktiv sind nur drei Kombinationen. 2456/Rot kennt der
    # Katalog nicht (kein Farbcode, keine Bildfarbe) → erst die Entdeckung bringt es ins Universum.
    ctx = ctx_for(BRICKLINK_AFFILIATE_APIKEY="own-key", BRICKLINK_DATA_AFFILIATE_BATCH="2",
                  BRICKLINK_DATA_DISCOVER_MAX_REQUESTS="2")
    jobs.run_job(ctx, "catalog", D2)
    before = dict(priceguide.universe(ctx))
    assert ("P", "2456", 5) not in before
    parts = rows(ctx, "catalog/items", D2, "count(*)", "WHERE item_type = 'P'")[0][0]
    total = parts * 3  # Farben 0, 5, 11
    Fake.affiliate_active = {("3001", 11), ("3001", 5), ("2456", 5)}
    Fake.affiliate_calls.clear()
    try:
        first = jobs.run_job(ctx, "discover", D2)
        assert first["ok"] and first["requests"] == 2 and first["P"]["checked"] == 4 and first["P"]["completed"] is None, first
        runs = 1
        while not (ctx.state.get("discover:sweep:P") or {}).get("completed"):
            out = jobs.run_job(ctx, "discover", D2)
            assert out["ok"], out
            runs += 1
            assert runs < 20
    finally:
        Fake.affiliate_active = None
    sweep = ctx.state.get("discover:sweep:P")
    assert sweep["cursor"] == total == sweep["total"] and sweep["completed"] == D2, sweep
    # Der letzte Teile-Lauf hat sein Request-Limit ausgeschöpft; Gear kommt im nächsten Lauf dran
    # (im Fake keine Gear-Items → sofort fertig, ohne Request).
    Fake.affiliate_calls.clear()
    jobs.run_job(ctx, "discover", D2)
    assert (ctx.state.get("discover:sweep:G") or {}).get("completed") == D2 and not Fake.affiliate_calls
    assert ctx.state.active_count() == 3, ctx.state.active_count()
    after = dict(priceguide.universe(ctx))
    assert after[("P", "2456", 5)] == 1, after  # entdeckt, jetzt fest im Tages-Universum
    snap = rows(ctx, "priceguide", D2, "count(*)", "WHERE source = 'affiliate'")[0][0]
    assert snap == 3, snap  # nur aktive Kombinationen im Snapshot
    # Alle Durchläufe fertig → bis zum Intervall nichts mehr.
    Fake.affiliate_calls.clear()
    again = jobs.run_job(ctx, "discover", D2)
    assert again["ok"] and "skipped" in again and not Fake.affiliate_calls, again
    st = jobs.status(ctx)
    assert st["priceguide"]["discover"]["P"]["completed"] == D2 and st["priceguide"]["known_active_combos"] == 3

    # Altbestand: ein einzelner, abgeschlossener Durchlauf von vor der Aufteilung zählt als
    # fertiger Teile-Durchlauf; Gear startet neu.
    mig = ctx_for(BRICKLINK_AFFILIATE_APIKEY="own-key")
    jobs.run_job(mig, "catalog", D2)
    mig.state.set("discover:sweep", {"started": D2, "cursor": 99, "total": 99, "completed": D2})
    Fake.affiliate_calls.clear()
    res = jobs.run_job(mig, "discover", D2)
    assert res["ok"] and "skipped" in res["P"] and mig.state.get("discover:sweep") is None, res
    assert mig.state.get("discover:sweep:P")["migrated"] is True and not Fake.affiliate_calls
    print("discover: ok")


def test_priceguide_affiliate() -> None:
    ctx = ctx_for(BRICKLINK_AFFILIATE_APIKEY="own-key", BRICKLINK_DATA_AFFILIATE_BATCH="3")
    jobs.run_job(ctx, "catalog", D2)
    Fake.affiliate_calls.clear()
    Fake.api_calls.clear()
    out = jobs.run_job(ctx, "priceguide", D2)
    assert out["ok"] and out["backend"] == "affiliate" and out["fetched"] == out["universe"] == 5, out
    assert [c["size"] for c in Fake.affiliate_calls] == [3, 2] and not Fake.api_calls
    assert Fake.affiliate_calls[0]["query"] == {"currency_code": "EUR", "precision": "4", "vat_type": "0", "api_key": "own-key"}
    got = rows(ctx, "priceguide", D2, "ord_new_lots, ord_new_units, ord_new_avg, ord_new_qty_avg, ord_used_lots, source", "LIMIT 1")
    assert got == [(4, 20, 0.5, 0.4, 0, "affiliate")], got
    feed = reports.market_rows(ctx, 0, 100)["rows"]
    assert feed and all(r["sold_fx"] == "spot" for r in feed), feed[:1]  # Affiliate: Summe zum Tageskurs
    assert out["coverage"]["fresh_1d"] == 5
    print("priceguide affiliate: ok")


def test_tools(ctx: Context) -> None:
    specs = {sp["name"]: sp for sp in tools.specs(ctx)}
    assert list(specs) == ["lager", "nachkaufen", "crossselling", "partout", "haendler", "shop", "teil", "umsatz"], list(specs)
    assert server.nav(ctx)["shops"] == [("alpha", "Alpha"), ("beta", "Beta")]  # Shop-Wahl oben, aus den Einstellungen
    assert specs["lager"]["shop"] and not specs["partout"]["shop"]
    types = next(c for c in specs["nachkaufen"]["controls"] if c["key"] == "type")
    assert ["P", "Part"] in types["options"] and ["S", "Set"] in types["options"], types  # aus dem Katalog
    slow = next(c for c in specs["lager"]["controls"] if c["key"] == "chance_slow")
    assert slow["default"] is None and slow["views"] == ["runter"]  # leer = aus den Daten abgeleitet
    assert tools.quantile([4, 1, 3, 2], 0.5) == 2.5 and tools.quantile([], 0.5) is None

    months = tools.run(ctx, "umsatz", {"store": "alpha", "days": "1000"})
    by = {m["month"]: m for m in months["rows"]}
    recent = months["rows"][0]
    assert (recent["orders"], recent["goods"], recent["shipping"], recent["grand_total"]) == (1, 9.0, 3.0, 12.0), recent
    assert (recent["cogs"], recent["gross_profit"], recent["cost_pct"]) == (1.5, 7.5, 100), recent
    old = by[(TODAY - timedelta(days=400)).strftime("%Y-%m")]
    assert old["cogs"] == 0.25 and old["cost_pct"] == 60, old  # 2456 hat keinen Einstandspreis
    assert months["summary"][0]["value"] == 29.0 and months["summary"][1]["value"] == 2, months["summary"]
    teile = tools.run(ctx, "umsatz", {"view": "teile", "store": "alpha", "days": "30"})
    assert teile["total"] == 1 and (teile["rows"][0]["item_no"], teile["rows"][0]["units"], teile["rows"][0]["revenue"]) == ("3001", 30, 9.0), teile
    assert tools.run(ctx, "umsatz", {"view": "teile", "store": "beta", "days": "30"})["total"] == 0  # Shop-Filter
    assert tools.run(ctx, "umsatz", {"view": "teile", "store": "nope", "days": "30"})["total"] == 1  # unbekannt = alle
    # Spaltenfilter für jede Spalte: Zahlen (deutsch geschrieben), Bereiche, Text, leer.
    flt = lambda **f: tools.run(ctx, "umsatz", {"store": "alpha", "days": "1000", **{k.replace("__", "."): v for k, v in f.items()}})  # noqa: E731
    assert [m["goods"] for m in flt(f__goods__gt="10")["rows"]] == [20.0]
    assert [m["goods"] for m in flt(f__goods__le="9,0")["rows"]] == [9.0]
    assert flt(f__goods__between="5..25")["total"] == 2 and flt(f__goods__between="10..")["total"] == 1
    assert flt(f__goods__gt="5", f__goods__lt="10")["total"] == 1  # mehrere Filter: UND
    assert flt(f__shop__contains="alp")["total"] == 2 and flt(f__shop__notcontains="alp")["total"] == 0
    assert flt(f__cogs__empty="1")["total"] == 0 and flt(f__nope__gt="1")["total"] == 2  # unbekannte Spalte: ignoriert
    one = flt(f__goods__gt="10")
    assert one["summary"][0]["value"] == 20.0 and one["filters_applied"] == [{"key": "goods", "op": "gt", "value": "10"}]
    teile_f = tools.run(ctx, "umsatz", {"view": "teile", "days": "1000", "f.item.contains": "brick 2 x 4"})
    assert teile_f["total"] == 1 and teile_f["rows"][0]["item_no"] == "3001", teile_f["rows"]
    assert tools.run(ctx, "umsatz", {"view": "teile", "days": "1000", "f.item.eq": "2456"})["total"] == 1
    srt = tools.run(ctx, "umsatz", {"store": "alpha", "days": "1000", "sort": "goods", "dir": "asc"})
    assert [m["goods"] for m in srt["rows"]] == sorted(m["goods"] for m in srt["rows"]) and srt["dir"] == "asc"
    # Ohne Ledger / ROI / Set-Inhalte: leer, aber kein Fehler.
    for name in ("lager", "nachkaufen", "crossselling", "partout"):
        res = tools.run(ctx_for(), name, {})
        assert res["total"] == 0 and res["rows"] == [] and res["columns"], (name, res)
    print("tools: ok")


def test_market_rows(ctx: Context) -> None:
    page = reports.market_rows(ctx, 0, 2)
    assert page["rows"] and page["next_since"] > 0
    row = next(r for r in page["rows"] if r["item_no"] == "3001" and r["color_id"] == 11 and r["cond"] == "N")
    assert (row["sold_times"], row["sold_qty"], row["sold_qty_avg_price"], row["stock_qty"]) == (4, 40, 0.25, 700), row
    assert row["monthly"][0] == {"month": "2026-10", "times": 1, "qty": 10, "revenue": 2.0, "unit_price_sum": 0.2}, row
    assert row["sold_avg_price"] == 0.3, row  # BrickLinks avg_price aus der sold-Antwort
    assert row["sold_fx"] == "per_sale", row  # Store-API-Zeile: je Verkauf umgerechnet
    everything = reports.market_rows(ctx, 0, 1000)
    assert not everything["more"] and len(everything["rows"]) == 8, len(everything["rows"])  # 4 Item-Farben × N/U
    assert reports.market_rows(ctx, everything["next_since"], 1000)["rows"] == []
    print("market rows: ok")


def test_status_and_http(ctx: Context) -> None:
    status = jobs.status(ctx)
    assert status["jobs"]["catalog"]["last_run_ok"] and status["jobs"]["shops"]["last_ok_age_hours"] is not None
    # Der letzte Preis-Guide-Versuch scheiterte (Budget), der letzte Erfolg ist aber frisch.
    assert status["healthy"] and not status["jobs"]["priceguide"]["last_run_ok"], status["problems"]
    assert status["stores"][0]["api_used_today"] == 7 and status["snapshots"]["priceguide"]["days"] == 1

    app = server.App(ctx)
    code, _c, body = app.handle("/", {})
    start = body.decode()
    assert code == 200 and "Umsatz letzte 30 Tage" in start and "Alpha und Beta" in start, start[-2000:]
    assert all(f'href="/w/{n}"' in start for n in tools.TOOLS if not tools.spec(ctx, n).get("hidden")) and "Sync und Technik" in start, start[:3000]
    code, ctype, body = app.handle("/system", {})
    text = body.decode()
    # Der Verkaufs-Ledger lief hier noch nie → „wartet", aber kein Alarm.
    assert code == 200 and "Wartet auf ersten Lauf" in text and "Store-API-Kontingent" in text and "heute 7 von 4.900" in text, text[-3000:]
    assert "Farbsuche" not in text and "Bekannte aktive" not in text  # was sich nie ändert, fliegt raus
    assert "Shops und Abgleich" in text and "Letzte Läufe" in text and "<svg class=chart" in text, text[-1500:]
    assert "<script>" in text and "innerHTML" not in text  # Tooltips nur per textContent
    code, location, _b = app.handle("/r/market_top", {})
    assert code == 302 and location == "/w/nachkaufen?view=alle", location  # alte Lesezeichen
    assert app.handle("/preise", {})[1] == "/w/lager"
    code, _c, body = app.handle("/w/umsatz", {})
    page = body.decode()
    # Hülle + Spezifikation; Daten lädt das Skript. Drei Skripte: Tooltip, Spezifikation (JSON), Werkzeug.
    assert code == 200 and "id=spec" in page and page.count("<script") == 3 and "innerHTML" not in page, page[-1500:]
    code, _c, body = app.handle("/api/tools", {})
    assert code == 200 and [t["name"] for t in json.loads(body)] == list(tools.TOOLS)
    code, _c, body = app.handle("/api/tools/umsatz", {"view": "teile", "store": "alpha", "days": "30"})
    assert code == 200 and json.loads(body)["rows"][0]["item_no"] == "3001"
    code, _c, body = app.handle("/api/market/rows", {"since": "0", "limit": "5"})
    assert code == 200 and json.loads(body)["rows"]
    code, _c, body = app.handle("/metrics", {})
    text = body.decode()
    assert "bricklink_data_healthy 1" in text and 'bricklink_data_api_requests_used{store="alpha"} 7' in text, text
    assert 'bricklink_data_priceguide_fresh{window="7d"} 4' in text, text
    assert app.handle("/api/tools/nope", {})[0] == 404 and app.handle("/w/nope", {})[0] == 404 and app.handle("/healthz", {})[0] == 200

    # Echter HTTP-Weg einmal durch den Server.
    import urllib.error
    import urllib.request

    os.environ["BRICKLINK_DATA_PORT"] = "0"
    os.environ["BRICKLINK_DATA_DIR"] = ctx.settings.data_dir
    live = server.make_server(Context.open(Settings.from_env()))
    threading.Thread(target=live.serve_forever, daemon=True).start()
    with urllib.request.urlopen(f"http://127.0.0.1:{live.server_port}/api/status", timeout=10) as resp:
        assert json.load(resp)["healthy"] is True
    # Gewählter Shop kommt per Cookie, die Adresse geht vor.
    req = urllib.request.Request(f"http://127.0.0.1:{live.server_port}/api/tools/umsatz?view=teile&days=30", headers={"Cookie": "shop=beta"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        assert json.load(resp)["total"] == 0
    req = urllib.request.Request(f"http://127.0.0.1:{live.server_port}/api/tools/umsatz?view=teile&days=30&store=alpha", headers={"Cookie": "shop=beta"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        assert json.load(resp)["total"] == 1
    # Kontingent-Freigabe per POST: schnell, mit Rest; unbekannter Shop → 400.
    import time as _time

    t0 = _time.perf_counter()
    req = urllib.request.Request(f"http://127.0.0.1:{live.server_port}/api/quota/acquire?store=alpha&n=2&class=interactive", method="POST")
    with urllib.request.urlopen(req, timeout=2) as resp:
        got = json.load(resp)
    took = _time.perf_counter() - t0
    assert got["ok"] and got["used"] == 9 and got["remaining_total"] == 4900 - 9 and took < 0.5, (got, took)
    try:
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{live.server_port}/api/quota/acquire?store=nope", method="POST"), timeout=2)
    except urllib.error.HTTPError as exc:
        assert exc.code == 400
    else:
        raise AssertionError("unbekannter Shop hätte 400 geben müssen")
    with urllib.request.urlopen(f"http://127.0.0.1:{live.server_port}/api/quota", timeout=2) as resp:
        assert json.load(resp)["stores"]["alpha"]["classes"]["interactive"] == 2
    live.shutdown()

    empty = ctx_for()
    # Neue Jobs (hier: alle, frischer Dienst) warten 26 h auf ihren ersten Lauf, ohne Alarm …
    fresh = jobs.status(empty)
    assert fresh["healthy"] and set(fresh["waiting"]) >= {"catalog", "shops", "priceguide"}, fresh
    # … danach ist „nie gelaufen" ein Befund.
    import time as _t

    for name in jobs.JOBS:
        empty.state.set(f"job_first_seen:{name}", _t.time() - 30 * 3600)
    fresh = jobs.status(empty)
    assert not fresh["healthy"] and {"catalog: noch kein erfolgreicher Lauf", "shops: noch kein erfolgreicher Lauf",
                                     "priceguide: noch kein erfolgreicher Lauf"} <= set(fresh["problems"]), fresh["problems"]
    # Frisch gestarteter Dienst: bis der erste Lauf fällig war, ist „nie gelaufen" kein Befund …
    import time

    empty.state.set("first_start", time.time())
    fresh = jobs.status(empty)
    assert fresh["healthy"] and set(fresh["waiting"]) >= {"catalog", "shops", "priceguide"}, fresh
    assert "Wartet auf ersten Lauf" in server.system_page(empty, fresh).decode()
    # … ein gescheiterter Versuch aber sofort.
    empty.state.run_finish(empty.state.run_start("catalog", D2), False, {"error": "Token"})
    fresh = jobs.status(empty)
    assert not fresh["healthy"] and fresh["problems"] == ["catalog: noch kein erfolgreicher Lauf"], fresh
    print("status + http: ok")


def test_daily_and_lock(ctx: Context) -> None:
    # Heute liefen Katalog, Shops und Preis-Guide schon → der Tageslauf fasst nur den Rest an.
    first = jobs.run_daily(ctx, D2)
    assert list(first) == ["discover", "sets", "sales", "roi", "relations"] and "skipped" in first["discover"], first
    # Neuer Tag: alles; der Preis-Guide scheitert am Budget.
    out = jobs.run_daily(ctx, (TODAY + timedelta(days=1)).isoformat())
    assert list(out) == list(jobs.JOBS) and out["catalog"]["ok"] and out["shops"]["ok"], out
    assert not out["priceguide"]["ok"], out
    assert jobs.status(ctx)["running"] is False
    with jobs._Lock(ctx):
        assert jobs.status(ctx)["running"] is True
        try:
            jobs.run_job(ctx, "catalog", D2)
        except jobs.Busy:
            pass
        else:
            raise AssertionError("zweiter Lauf hätte an der Sperre scheitern müssen")
    print("daily + lock: ok")


def test_quota_day() -> None:
    ctx = ctx_for()
    ctx.state.spend("alpha", 2)
    ctx.state.spend("alpha", 2)
    try:
        ctx.state.spend("alpha", 2)
    except st.Quota:
        pass
    else:
        raise AssertionError("drittes Buchen hätte am Budget scheitern müssen")
    assert ctx.state.used("alpha") == 2 and ctx.state.used("beta") == 0

    # Ein Kontingent für alle: Hintergrund hält `keep_free` für interactive frei.
    caps = {"class_cap": 10, "total_cap": 12, "keep_free": 3}

    def refused(cls: str) -> bool:
        try:
            ctx.state.acquire("gamma", 1, cls, **caps)
        except st.Quota:
            return True
        return False

    for _ in range(9):
        assert not refused("background")
    assert refused("background")  # 9 + 3 frei = 12
    out = ctx.state.acquire("gamma", 2, "interactive", **caps)
    assert out["used"] == 11 and out["remaining_total"] == 1, out
    assert refused("background")  # 11 + 1 noch frei = 12
    assert not refused("interactive") and refused("interactive")
    assert ctx.state.quota_detail("gamma")["classes"] == {"background": 9, "interactive": 3}
    # Vor den Klassen gebuchte Calls zählen als Hintergrund.
    with st.closing(ctx.state._db()) as db, db:
        db.execute("INSERT INTO quota (day, store, n) VALUES (?,?,?)", (st.quota_day(), "delta", 8))
    try:
        ctx.state.acquire("delta", 3, "background", class_cap=10, total_cap=20, keep_free=0)
    except st.Quota:
        pass
    else:
        raise AssertionError("Alt-Buchungen hätten zum Hintergrund-Deckel zählen müssen")
    print("quota: ok")


def test_token_warning(ctx: Context) -> None:
    import time

    jobs.track_tokens(ctx)
    first = ctx.state.get("webtoken:alpha")
    assert first["mark"] and "web-alpha" not in json.dumps(first), first  # nur der Fingerabdruck
    jobs.track_tokens(ctx)
    assert ctx.state.get("webtoken:alpha") == first  # unverändertes Token behält sein Datum
    assert not [p for p in jobs.status(ctx)["problems"] if "Web-Token" in p]

    ctx.state.set("webtoken:alpha", {**first, "since": time.time() - 26 * 86400})
    ctx.state.set("webtoken:beta", {**ctx.state.get("webtoken:beta"), "since": time.time() - 40 * 86400})
    status = jobs.status(ctx)
    assert not status["healthy"], status
    assert "Web-Token Alpha: läuft in etwa 4 Tagen ab — jetzt erneuern" in status["problems"], status["problems"]
    assert any(p.startswith("Web-Token Beta: seit 40 Tagen") for p in status["problems"]), status["problems"]
    assert status["stores"][0]["web_token_age_days"] == 26.0

    # Neues Token → Uhr läuft neu.
    ctx.state.set("webtoken:alpha", {"mark": "alt", "since": time.time() - 26 * 86400})
    jobs.track_tokens(ctx)
    assert jobs.status(ctx)["stores"][0]["web_token_age_days"] == 0.0
    print("token warning: ok")


def test_api_fallback() -> None:
    """Beide Web-Tokens tot: Katalog scheitert, Shops und Preis-Guide laufen über die Store API."""
    ctx = ctx_for(BRICKLINK_DATA_API_BUDGET="500")
    Fake.dead_tokens = {"web-alpha", "web-beta"}
    try:
        Fake.api_calls.clear()
        daily = jobs.run_daily(ctx, D1)
        assert not daily["catalog"]["ok"] and "HTTP 400" in daily["catalog"]["error"], daily["catalog"]
        assert "'colors': 2, 'categories': 1" in daily["catalog"]["error"], daily["catalog"]
        assert ctx.state.get("snapshot:catalog") is None  # kein Katalog, nur die Nachschlagelisten
        alpha = daily["shops"]["alpha"]
        assert daily["shops"]["ok"] and alpha["source"] == "api" and "abgelaufen" in alpha["web_error"], daily["shops"]
        assert (alpha["inventory_lots"], alpha["orders"], alpha["order_items"], alpha["items_fetched_for_orders"]) == (2, 4, 4, 3), alpha
        assert daily["shops"]["beta"]["source"] == "api" and daily["shops"]["beta"]["orders"] == 0

        inv = rows(ctx, "shop/inventory", D1, "lot_id, item_type, item_no, color_id, condition, qty, price, my_cost, description, stockroom, date_added, date_last_sold", "ORDER BY lot_id")
        assert inv[0][:9] == (1, "P", "3001", 11, "N", 10, 0.3, 0.05, "Brick 2 x 4") and str(inv[0][10]) == "2022-10-25" and inv[0][11] is None, inv
        assert inv[1][9] == "B", inv
        head = {r[0]: r[1:] for r in rows(ctx, "shop/orders", D1, "order_id, status, grand_total, lots, items, payment_type, location")}
        assert head[200] == ("Paid", 12.0, 1, 30, "PayPal", None) and head[50][0] == "Purged", head
        items = rows(ctx, "shop/order_items", D1, "order_id, item_type, item_no, qty, price", "ORDER BY order_id, item_no")
        assert items == [(100, "P", "2456", 1, 1.0), (100, "P", "3001", 5, 0.3), (200, "P", "3001", 30, 0.3), (300, "S", "7644-1", 1, 99.0)], items
        assert not [c for c in Fake.api_calls if c[0] == "/api/orders/50/items"]  # gelöschte Bestellung: kein Call

        # Preis-Guide ohne Katalog: nur das eigene Sortiment, mit allen vier Blöcken.
        pg = daily["priceguide"]
        assert pg["ok"] and pg["catalog"] is False and pg["universe"] == 3 and pg["fetched"] == 3 and pg["requests"] == 12, pg
        teile = tools.run(ctx, "umsatz", {"view": "teile", "store": "alpha", "days": "30"})
        assert teile["rows"][0]["name"] == "Brick 2 x 4" and teile["rows"][0]["color"] == "Black", teile["rows"]  # Name aus dem Inventar, Farbe aus der Store API
        month = tools.run(ctx, "umsatz", {"store": "alpha", "days": "30"})["rows"][0]
        assert (month["orders"], month["goods"], month["grand_total"], month["cogs"]) == (1, 9.0, 12.0, None), month

        # Zweiter Tag: Positionen bekannter Bestellungen werden nicht noch einmal geholt.
        Fake.api_calls.clear()
        again = jobs.run_job(ctx, "shops", D2)
        assert again["ok"] and again["alpha"]["items_fetched_for_orders"] == 0 and again["alpha"]["order_items"] == 4, again
        assert not [c for c in Fake.api_calls if c[0].endswith("/items")], Fake.api_calls
        status = jobs.status(ctx)
        assert not status["healthy"] and status["problems"] == ["catalog: noch kein erfolgreicher Lauf"], status["problems"]
        assert "Store API (ohne Web-Token)" in server.system_page(ctx, status).decode()
    finally:
        Fake.dead_tokens = set()
    print("api fallback: ok")


def test_probe() -> None:
    from bricklink_data import probe

    ctx = ctx_for()
    Fake.accounts["web-beta"] = "Alpha"
    try:
        got = probe.run(ctx)
    finally:
        Fake.accounts["web-beta"] = "Beta"
    assert got["alpha"]["web"] == "ok" and got["alpha"]["api"] == "ok", got
    assert got["alpha"]["sample"]["sold_units"] == 40 and got["alpha"]["sample"]["months"] == 2, got
    assert got["beta"]["web"] == "FALSCHES Konto: Alpha", got
    assert ctx.state.used("alpha") == 1 and not ctx.lake.days("priceguide")
    print("probe: ok")


def test_read_api() -> None:
    """Lese-API für den MCP: Katalog, Markt (inkl. Sofortabruf), Shop mit Änderungs-Cursor."""
    ctx = ctx_for(BRICKLINK_AFFILIATE_APIKEY="own-key", BRICKLINK_DATA_SHOP_API_OVERLAY="1")
    jobs.run_job(ctx, "catalog", D2)
    shop = jobs.run_job(ctx, "shops", D2)
    jobs.run_job(ctx, "priceguide", D2)
    # Store-API-Liste über dem Web-Export: PURGED und Bestellungen außerhalb des Exports.
    assert shop["ok"] and shop["alpha"]["api_only_orders"] >= 1 and shop["alpha"]["changed_orders"] == shop["alpha"]["orders"], shop
    app = server.App(ctx)

    def get(path: str, **q: str) -> tuple[int, dict]:
        code, _ctype, body = app.handle(path, dict(q))
        return code, json.loads(body)

    code, item = get("/api/catalog/item", type="P", no="3001")
    assert code == 200 and item["item"]["name"] == "Brick 2 x 4", item
    assert 11 in [c["color_id"] for c in item["item"]["colors"]], item
    assert get("/api/catalog/item", type="P", no="nope")[0] == 404
    assert get("/api/catalog/item", type="X", no="3001")[0] == 400
    code, found = get("/api/catalog/search", q="3001")
    assert code == 200 and found["results"][0]["item_no"] == "3001" and found["results"][0]["rank"] == 0, found
    code, found = get("/api/catalog/search", q="brick 2")
    assert code == 200 and {r["item_no"] for r in found["results"]} >= {"3001"}, found
    assert get("/api/catalog/colors")[0] == 200 and get("/api/catalog/categories")[0] == 200

    code, m = get("/api/market/item", type="P", no="3001", color="11", fresh="1")
    assert code == 200 and not m["fetched_now"] and m["conditions"][0]["cond"] == "N", m  # jung genug, kein Abruf
    assert "sold_fx" in m["conditions"][0] and "monthly" in m["conditions"][0]
    before = len(Fake.affiliate_calls)
    code, m = get("/api/market/item", type="P", no="3001", color="5", fresh="1")
    assert len(Fake.affiliate_calls) <= before + 1, Fake.affiliate_calls[before:]  # höchstens ein Request
    assert code in (200, 404), m

    # Verkaufspreise je Verkauf umgerechnet: zwei Store-API-Calls (interactive), Angebot bleibt.
    Fake.api_calls.clear()
    code, m = get("/api/market/item", type="P", no="3001", color="11", fresh="1", fx="per_sale")
    assert code == 200 and m["fetched"] == ["per_sale"], m
    assert {c[1]["guide_type"] for c in Fake.api_calls} == {"sold"} and len(Fake.api_calls) == 2, Fake.api_calls
    n = next(c for c in m["conditions"] if c["cond"] == "N")
    assert n["sold_fx"] == "per_sale" and n["stock_lots"] is not None and n["monthly"], n
    assert ctx.state.quota_detail("alpha")["classes"].get("interactive", 0) + ctx.state.quota_detail("beta")["classes"].get("interactive", 0) == 2
    code, m2 = get("/api/market/item", type="P", no="3001", color="11", fresh="1", fx="per_sale")
    assert code == 200 and m2["fetched"] == [] and len(Fake.api_calls) == 2, m2  # 7 Tage gültig
    code, m3 = get("/api/market/item", type="P", no="3001", color="11")
    assert next(c for c in m3["conditions"] if c["cond"] == "N")["stock_lots"] == n["stock_lots"], m3

    code, inv = get("/api/shop/inventory", store="alpha")
    assert code == 200 and len(inv["lots"]) == 2 and inv["lots"][0]["remarks"], inv
    code, orders = get("/api/shop/orders", store="alpha")
    assert code == 200 and orders["orders"] and all("items" in o and o["changed_at"] for o in orders["orders"]), orders
    statuses = {o["order_id"]: o["status"] for o in orders["orders"]}
    assert statuses.get(50) == "Purged", statuses
    cursor = str(orders["now"])
    # Unveränderter Abgleich: seit `now` nichts Neues.
    jobs.run_job(ctx, "shops", D2)
    code, delta = get("/api/shop/orders", store="alpha", since=cursor)
    assert code == 200 and delta["orders"] == [], delta
    ctx.state.track_orders("alpha", {200: "anders"})
    code, delta = get("/api/shop/orders", store="alpha", since=cursor)
    assert [o["order_id"] for o in delta["orders"]] == [200], delta
    assert get("/api/shop/orders", store="nope")[0] == 400
    assert get("/api/sales/item", type="P", no="3001", color="11")[0] == 404  # noch kein Ledger
    print("read api: ok")


def test_backup_and_retention() -> None:
    import sqlite3

    ctx = ctx_for()
    ctx.state.set("probe", {"x": 1})
    sched = jobs.Scheduler(ctx)
    assert sched.backup_due() == (datetime.now(timezone.utc).hour >= ctx.settings.state_backup_hour_utc)
    sched.backup()
    copy = os.path.join(ctx.settings.data_dir, "backup", "state.db")
    with sqlite3.connect(copy) as db:
        assert db.execute("SELECT value FROM kv WHERE key='probe'").fetchone()[0] == '{"x": 1}'
    assert not sched.backup_due() and jobs.status(ctx)["state_backup"]["bytes"] > 0
    # Aufbewahrung: alter Tag weg, aber der Tag, auf den der Zeiger zeigt, bleibt.
    old, older = "2020-01-02", "2020-01-01"
    for day in (old, older):
        os.makedirs(ctx.lake.dir("catalog/items", day))
        open(os.path.join(ctx.lake.dir("catalog/items", day), "P.parquet"), "wb").close()
    assert ctx.lake.prune("catalog/items", 0) == 0 and ctx.lake.prune_raw(0) == 0  # Vorgabe: nie löschen
    assert ctx.settings.priceguide_keep_days == ctx.settings.sales_keep_days == ctx.settings.catalog_keep_days == 0
    assert ctx.settings.raw_keep_days == 0
    assert ctx.lake.prune("catalog/items", 90, protect=[old]) == 1
    assert ctx.lake.days("catalog/items") == [old]
    print("backup + retention: ok")


def test_roi() -> None:
    import math
    import random

    from bricklink_data import roi

    # Bausteine: Poisson-Erwartung gedeckelt durch die Lotgröße, Öffnungstage, α-Schätzung.
    assert abs(roi.expected_sold(0.1, 30, 100) - 3.0) < 0.01 and roi.expected_sold(5, 30, 4) <= 4.0
    assert roi.expected_sold(0, 30, 10) == 0.0
    assert roi.spearman([1, 2, 3, 4, 5], [10, 20, 30, 40, 50]) == 1.0 and roi.spearman([1, 2], [2, 1]) is None
    d = date(2026, 1, 1)
    assert roi.open_days([d + timedelta(days=i) for i in (0, 1, 2, 30, 31)], d, d + timedelta(days=40), 10) == 40 - 28  # Lücke 2→30 zu, 31→40 (9 Tage) offen
    rng = random.Random(7)
    true_alpha, s0 = 2.0, 0.05
    data = []
    for _ in range(3000):
        n = rng.choice([20, 50, 200, 1000])
        share = rng.gammavariate(true_alpha, s0 / true_alpha)
        lam = share * n
        # Poisson per Inversion (lam klein genug)
        k, p, u = 0, math.exp(-lam), rng.random()
        c = p
        while u > c and k < 10000:
            k += 1
            p *= lam / k
            c += p
        data.append((k, n))
    est = roi.fit_alpha(data, sum(y for y, _ in data) / sum(n for _, n in data))
    assert 1.2 < est < 3.5, est  # gelernt, nicht vorgegeben

    ctx = ctx_for(BRICKLINK_AFFILIATE_APIKEY="own-key", BRICKLINK_DATA_API_BUDGET="500", BRICKLINK_DATA_SALES_RESERVE="0")
    jobs.run_job(ctx, "catalog", D2)
    jobs.run_job(ctx, "shops", D2)
    jobs.run_job(ctx, "priceguide", D2)
    jobs.run_job(ctx, "sales", D2)
    out = jobs.run_job(ctx, "roi", D2)
    assert out["ok"] and "alpha" in out["stores"], out
    lots = rows(ctx, "roi/lots", D2, "store, item_no, cond, qty, market_source, rate_day, days_to_sell, units_90d", "ORDER BY lot_id")
    # Das Lagerraum-Lot (2456, stockroom B) steht nicht zum Verkauf und fehlt.
    assert [r[1] for r in lots] == ["3001"] and lots[0][4] in ("ledger", "aggregate", "none"), lots
    assert lots[0][7] <= lots[0][3], lots  # nie mehr verkauft als vorhanden
    model = ctx.state.get("roi:model")
    assert model["stores"]["alpha"]["backtest"]["days"] == ctx.settings.roi_backtest_days, model
    assert len(ctx.state.get("roi:history")) == 1
    cols = {r[0] for r in ctx.lake.con().execute(f"DESCRIBE SELECT * FROM read_parquet('{ctx.lake.glob('roi/lots', D2)}')").fetchall()}
    assert {"mkt_p25", "mkt_p40", "mkt_p50", "mkt_p60", "mkt_p75", "mkt_sales"} <= cols and "suggest_kind" not in cols, cols
    # Lager & Preise: Bänder = Quartile gezahlter Preise (hier 10 @0,20 und 30 @0,30 → Median 0,25).
    # Euer Preis 0,30 liegt über dem oberen Quartil (0,275) → senken auf das 60. Perzentil (0,26).
    assert tools.run(ctx, "lager", {"view": "runter"})["total"] == 0  # 2 Verkäufe < price_min_sales (5)
    low = ctx_for(data_dir=ctx.settings.data_dir, BRICKLINK_DATA_PRICE_MIN_SALES="2")
    auto = tools.run(low, "lager", {"view": "runter"})
    # Ohne Eingabe: Schwelle = Median der Verkaufschance eurer Lots (hier ein Lot → es selbst, also nicht „darunter“).
    assert auto["total"] == 0 and "chance_slow" in auto["auto"], auto["auto"]
    down = tools.run(low, "lager", {"view": "runter", "chance_slow": "100"})
    assert down["total"] == 1 and down["rows"][0]["suggest"] == 0.26 and down["rows"][0]["value"] == 3.0, down["rows"]
    assert down["summary"][1]["value"] == 3.0 and "60. Perzentil" in down["note"], down["summary"]
    assert tools.run(low, "lager", {"view": "rauf"})["total"] == 0  # über dem Markt: kein Rauf
    assert 0 <= down["rows"][0]["chance"] <= 100 and "Verkaufschance" in down["summary"][0]["detail"], down["rows"][0]
    assert tools.run(low, "lager", {"view": "runter", "store": "beta", "chance_slow": "100"})["total"] == 0  # Shop
    assert tools.run(low, "lager", {"view": "runter", "store": "alpha", "chance_slow": "100"})["total"] == 1
    need = tools.run(low, "nachkaufen", {"view": "fehlt"})
    assert need["auto"]["min_sales"] == 2 and need["total"] > 0, need["auto"]  # Median der Verkäufe je Teil
    app = server.App(low)
    code, _c, body = app.handle("/api/tools/lager", {"view": "runter", "chance_slow": "100"})
    assert code == 200 and json.loads(body)["rows"][0]["mkt_p50"] == 0.25
    code, _c, body = app.handle("/", {})
    start = body.decode()
    assert code == 200 and "img.bricklink.com/ItemImage/PT/" in start and "Nachkaufen" in start  # Handlungslisten mit Bild
    assert "davon Ladenhüter" in start and "Verkaufschance in 12 Monaten unter" in start and "Tage bis leer" not in start, start
    # Übersicht je Shop: Auswahl oben, Zahlen nur dieses Shops.
    beta = app.handle("/", {"store": "beta"})[2].decode()
    assert '<option value="beta" selected>' in beta and "0,00 €" in beta, beta[:2500]
    print("roi: ok")


def test_sets() -> None:
    from bricklink_data import sets

    ctx = ctx_for(BRICKLINK_AFFILIATE_APIKEY="own-key", BRICKLINK_DATA_API_BUDGET="500", BRICKLINK_DATA_SALES_RESERVE="0",
                  BRICKLINK_DATA_SETS_DAILY="5")
    jobs.run_job(ctx, "catalog", D2)
    jobs.run_job(ctx, "shops", D2)
    jobs.run_job(ctx, "priceguide", D2)
    todo = sets.candidates(ctx, D2)
    assert todo == ["7644-1"], todo  # Sets mit Verkäufen laut Preis-Guide
    Fake.api_calls.clear()
    out = jobs.run_job(ctx, "sets", D2)
    assert out["ok"] and out["sets"] == 1 and out["entries"] == 3 and out["open"] == 0, out
    assert [c[0] for c in Fake.api_calls] == ["/api/items/SET/7644-1/subsets"], Fake.api_calls
    again = jobs.run_job(ctx, "sets", D2)
    assert again["ok"] and again["requests"] == 0, again  # Inhalte ändern sich nicht: einmal reicht
    res = tools.run(ctx, "partout", {})
    assert res["total"] == 1, res
    row = res["rows"][0]
    # Ohne Ersatz-/Alternativteile: 3001 Schwarz ×4 + 3001 Rot ×2; Preise aus dem Preis-Guide (kein Ledger).
    assert (row["item_no"], row["lots"], row["pieces"], row["priced_pct"]) == ("7644-1", 2, 6, 100), row
    assert row["profit"] == round(row["value_net"] - row["set_price"], 2) and row["img"].endswith("/ST/0/7644-1.t1.png"), row
    assert row["rendite"] == round(100 * (row["value_net"] / row["set_price"] - 1)) and res["sort"] == "rendite", row
    assert tools.run(ctx, "partout", {"f.rendite.gt": "100000"})["total"] == 0
    assert tools.run(ctx, "partout", {"f.rendite.gt": "-100", "f.pieces.eq": "6"})["total"] == 1
    # Ein bestimmtes Set auf Anfrage: ein Call im interaktiven Kontingent, dann in der Liste.
    Fake.api_calls.clear()
    one = tools.run(ctx, "partout", {"q": "6000"})
    assert one["total"] == 1 and one["rows"][0]["item_no"] == "6000-1" and "eben geholt" in one["note"], one
    assert "6000-1" in sets.fetched(ctx) and len(Fake.api_calls) == 1
    assert sum(ctx.state.quota_detail(s)["classes"].get("interactive", 0) for s in ("alpha", "beta")) == 1
    assert jobs.status(ctx)["sets"]["fetched_total"] == 2 and jobs.status(ctx)["sets"]["open"] == 0  # inkl. Abruf auf Anfrage
    # Teilseite: Set → Inhalt, Teil → „kommt vor in“ (ohne Ersatz-/Alternativteile), jeweils verlinkt.
    st = tools.run(ctx, "teil", {"type": "S", "no": "7644-1"})
    assert "Farbe" not in st["entity"]["meta"] and "Not Applicable" not in st["entity"]["meta"], st["entity"]  # Sets haben keine Farbe
    inh = st["extra"][2]
    assert inh["title"].startswith("Inhalt") and len(inh["rows"]) == 2 and sum(r["qty"] for r in inh["rows"]) == 6, inh
    part = inh["rows"][0]
    assert part["part_url"] == f"/w/teil?type=P&no=3001&color={part['color_id']}", part
    vor = tools.run(ctx, "teil", {"type": "P", "no": "3001", "color": str(part["color_id"])})["extra"][2]["rows"]
    assert "7644-1" in [r["item_no"] for r in vor] and vor[0]["part_url"].startswith("/w/teil?type=S&no="), vor
    print("sets: ok")


def test_relations() -> None:
    """Beziehungsgraph: Körbe → Kanten (NPMI, Top-K), Kaufempfehlungen (Warenkorb +, Graph-Nähe), Navigation."""
    from bricklink_data import relations, sales

    ctx = ctx_for()
    day = date.today().isoformat()
    # Körbe: A+B (3×), A+C, B+C+D (2×), E allein. Der Store führt nur A.
    baskets = [["A", "B"], ["A", "B"], ["A", "B"], ["A", "C"], ["B", "C", "D"], ["B", "C", "D"], ["E"]]
    lines = []
    for i, b in enumerate(baskets):
        ts = (datetime.now(timezone.utc) - timedelta(days=1, minutes=i)).strftime("%Y-%m-%d %H:%M:%S.%f")[:23]
        lines += [("P", no, 1, "N", ts, 1, 0.1, "EUR", "DE", "DE", 0) for no in b]
    ctx.lake.write("sales/lines", day, sales.COLUMNS, lines)
    ctx.lake.write("shop/inventory", day, {"store": "VARCHAR", "item_type": "VARCHAR", "item_no": "VARCHAR", "color_id": "INTEGER",
                                           "qty": "BIGINT", "condition": "VARCHAR"}, [("alpha", "P", "A", 1, 5, "N")])
    ctx.state.set("snapshot:shop", day)
    out = jobs.run_job(ctx, "relations", day)
    # Kanten: A–B, B–D, C–D (B–C ist schwächer als Zufall, A–C hat nur 1 gemeinsame Bestellung) — je in beide Richtungen.
    assert out["ok"] and out["baskets"] == 7 and out["multi"] == 6 and out["edges"] == 6, out
    kaufen = tools.run(ctx, "crossselling", {})
    got = {r["item_no"]: r for r in kaufen["rows"]}
    assert set(got) == {"B", "C", "D"} and kaufen["rows"][0]["item_no"] == "B", kaufen["rows"]
    assert (got["B"]["gain"], got["B"]["near"], got["C"]["gain"], got["C"]["near"], got["D"]["gain"]) == (1.5, 3, 0.5, 1, 0), got
    assert got["D"]["ppr"] > 0 and got["B"]["via"].startswith("A"), got  # D nur über den Graphen (A→B→D) erreichbar
    bez = tools.run(ctx, "crossselling", {"view": "beziehungen"})
    assert [(r["item_no"], r["dst_no"], r["own"]) for r in bez["rows"]] == [("A", "B", "nein")], bez["rows"]
    assert bez["rows"][0]["partner_url"] == "/w/teil?type=P&no=B&color=1"
    teil = tools.run(ctx, "teil", {"type": "P", "no": "B", "color": "1"})
    nb = {r["no"]: r["habt"] for r in teil["extra"][1]["rows"]}
    assert nb == {"A": "ja", "D": "nein"} and {n["label"] for n in teil["graph"]["nodes"]} == {"A", "D"}, teil["extra"][1]
    assert server.App(ctx).handle("/w/ergaenzungen", {})[:2] == (302, "/w/crossselling")
    code, ctype, xml = server.App(ctx).handle("/api/export/wantedlist/crossselling", {"f.item.eq": "B"})
    assert code == 200 and ctype.startswith("application/xml") and xml.decode().count("<ITEM>") == 1, xml
    assert "<ITEMID>B</ITEMID><COLOR>1</COLOR><MINQTY>" in xml.decode() and got["B"]["suggest_qty"] >= 1, xml
    assert server.App(ctx).handle("/api/export/wantedlist/lager", {})[0] == 404  # nur, wer einen Export anbietet
    # Map: Index im Speicher, Nachbarn in O(1), Suche, Einstieg, Seiten.
    from bricklink_data import graph
    gn = graph.nodes(ctx, ["P|A|1", "P|nope|1"], "")
    assert gn["nodes"]["P|A|1"]["own"] and [a[0] for a in gn["adj"]["P|A|1"]] == ["P|B|1"], gn
    assert gn["nodes"]["P|B|1"]["chance"] is not None and not gn["nodes"]["P|B|1"]["own"] and "P|nope|1" not in gn["adj"]
    assert 0 < gn["adj"]["P|A|1"][0][1] <= 1 and gn["nodes"]["P|A|1"]["img"].endswith("/PT/1/A.t1.png"), gn
    assert graph.search(ctx, "b", "")[0]["no"] == "B" and graph.start(ctx, "")[0]["no"] == "B"
    # Nie neben einem Datenjob bauen, auch nicht beim ersten Aufbau (OOM-Schleife 2026-12-23): solange antwortet der alte Stand.
    with jobs._Lock(ctx):
        cur = graph._index
        ctx.state.set("relations:version", "neu")
        assert graph.get(ctx) is cur and not graph._building.is_set()
        graph._index = None
        assert graph.get(ctx) is None and graph.nodes(ctx, ["P|A|1"], "")["building"] and not graph._building.is_set()
    assert graph.get(ctx).version[1] == "neu"
    assert server.App(ctx).handle("/map", {})[0] == 200 and "MAP_JS" not in server.App(ctx).handle("/map", {})[2].decode()
    assert json.loads(server.App(ctx).handle("/api/graph/nodes", {"keys": "P|B|1"})[2])["adj"]["P|B|1"]
    emb = server.App(ctx).handle("/map", {"embed": "1", "type": "P", "no": "B", "color": "1"})[2].decode()
    assert "class=embed" in emb and "<nav" not in emb and "id=map" in emb, emb[:300]  # Teilseite bettet dieselbe Map ein
    assert kaufen["rows"][0]["map_url"] == "/map?type=P&no=B&color=1"
    # Zeitlimit: bricht DuckDB eine Abfrage ab (Timer → interrupt), scheitert der Lauf sauber mit Meldung,
    # die Job-Sperre ist wieder frei und der letzte Stand bleibt nutzbar.
    import duckdb

    class Stuck:
        def __init__(self, con):
            self.con = con

        def execute(self, *_a, **_k):
            raise duckdb.InterruptException("INTERRUPT Error: Interrupted!")

        def interrupt(self):
            self.con.interrupt()

        def close(self):
            self.con.close()

    orig = relations.connect
    relations.connect = lambda c: (Stuck(orig(c)[0]), {"sales": "x"})
    try:
        stuck = jobs.run_job(ctx, "relations", day)
    finally:
        relations.connect = orig
    assert not stuck["ok"] and "Zeitlimit" in stuck["error"], stuck
    assert tools.run(ctx, "crossselling", {})["total"] == 3 and jobs.run_job(ctx, "relations", day)["ok"]
    print("relations: ok")


def test_resolve() -> None:
    """Zuordnung ohne Datenbank: eindeutig nur bei einem Kandidaten, Ausschluss über eindeutige Bestellungen."""
    c = lambda u, d: {"u": u, "n": u.upper(), "drop": d, "t0": None}  # noqa: E731
    orders = [
        {"units": 4, "w": 1, "cands": [c("t", 4)]},             # nur T
        {"units": 2, "w": 1, "cands": [c("s", 3), c("t", 4)]},  # T ist von der 4er aufgebraucht → nur noch S
        {"units": 3, "w": 2, "cands": [c("s", 3), c("u", 7)]},  # S genau, U mehr
        {"units": 1, "w": 3, "cands": [c("a", 1), c("b", 1)]},  # zwei genau
        {"units": 2, "w": 4, "cands": [c("c", 5), c("d", 9)]},  # nur mehr
        {"units": 9, "w": 5, "cands": []},
        {"units": 2, "w": 6, "cands": [c("e", 3)]},             # zwei Bestellungen, ein Shop, Abgang zu klein:
        {"units": 2, "w": 6, "cands": [c("e", 3)]},             # beide trotzdem nur bei E möglich
    ]
    tools._resolve(orders)
    got = [(o["status"], o["shop"]["u"] if o["shop"] else None) for o in orders]
    assert got == [("eindeutig", "t"), ("eindeutig", "s"), ("wahrscheinlich", "s"), ("unsicher", None), ("moeglich", None),
                   ("keiner", None), ("eindeutig", "e"), ("eindeutig", "e")], got
    assert [x["u"] for x in orders[1]["out"]] == ["t"] and orders[1]["live"][0]["rest"] == 3, orders[1]
    print("resolve: ok")


def test_sellers() -> None:
    """Händler-Sync: Shopverzeichnis → Änderungen je Shop → Zuordnung rekonstruierter Bestellungen."""
    import gzip
    import time as _time

    from bricklink_data import sales, sellers

    def country_html(stores, expected=None):
        rows = "".join(f"<A HREF='store.asp?p={u}'>{n} <a href=\"https://www.bricklink.com/help.asp?helpID=2466\"><I class=\"fas fa-bolt\">"
                       f"</I></a></A> - {q:,}<BR>" for u, n, q in stores)
        n = len(stores) if expected is None else expected
        return f"<TR><TD><FONT><B>{n}</B> Open Stores:</B></FONT></TD></TR><TR><TD>{rows}</TD></TR>".encode()

    browse = ("<table>" + "".join(
        f"<tr><td><a href='/browseStores.asp?countryID={c}&groupState=Y'><img class='flag' src='/images/flagsM/{c}.gif' alt='{n}'>{n}</a>"
        f"</td><td style='text-align:right;'><span>{k:,}</span></td></tr>" for c, n, k in (("DE", "Germany", 3), ("LU", "Luxembourg", 1), ("BR", "Brazil", 0)))
        + "</table>").encode()
    assert sellers.parse_countries(browse.decode()) == {"DE": {"name": "Germany", "stores": 3}, "LU": {"name": "Luxembourg", "stores": 1},
                                                        "BR": {"name": "Brazil", "stores": 0}}
    exp, parsed = sellers.parse_country(country_html([("alpha%20one", "Alpha &amp; Co", 1234), ("b", "B", 5)]).decode())
    assert exp == 2 and parsed == [("alpha one", "Alpha & Co", 1234), ("b", "B", 5)], parsed
    assert sellers.parse_country("<B>1</B> Open Store:<A HREF='store.asp?p=x'>X</A> - 3<BR>")[0] == 1  # Einzahl

    ctx = ctx_for(BRICKLINK_DATA_SELLER_TOKEN="tok")
    assert ctx.settings.sellers_enabled and not ctx_for().settings.sellers_enabled  # ohne Token aus
    now = _time.time()
    T0, T1, T2 = now - 3 * 3600, now - 3 * 3600 + 900, now - 3 * 3600 + 1800
    assert sellers.next_path(ctx, T0)["path"] == sellers.BROWSE  # zuerst die Länderliste
    assert sellers.ingest(ctx, sellers.BROWSE, T0, 200, 1000, gzip.compress(browse))["countries"] == 3
    de = "/browseStores.asp?countryID=DE&groupState=Y"
    assert sellers.next_path(ctx, T0)["path"] in (de, "/browseStores.asp?countryID=LU&groupState=Y")  # Länder ohne Shops nie
    first = sellers.ingest(ctx, de, T0, 200, 4000, gzip.compress(country_html([("a", "Shop A", 100), ("b", "Shop B", 50), ("c", "Shop C", 30)])))
    assert first["ok"] and first["changes"] == 0, first  # erster Stand: Ausgangsbasis
    sellers.ingest(ctx, "/browseStores.asp?countryID=LU&groupState=Y", T0, 200, 900, country_html([("l", "Lux", 7)]))
    # Ein Abrufer, 60 s Abstand: 54 Abrufe/h. Erst DE (4/h), dann LU stündlich, der Rest wieder nach DE.
    iv = sellers.intervals(ctx, T0)
    assert iv["LU"] == 3600 and abs(iv["DE"] - 3600 / 53) < 0.01, iv
    idle = sellers.next_path(ctx, T0 + 60)
    assert idle["path"] is None and 5 <= idle["wait"] <= 10, idle  # DE in ~8 s wieder fällig
    assert idle["pace"] == 60  # Mindestabstand je Ausgang ohne gelernte Grenze
    assert sellers.next_path(ctx, T1)["path"] == de  # 15 min später fällig, das eigene Land zuerst
    # Fenster 1: A und B verlieren je 10 Stück (gleiche Zahl → eine 10er-Bestellung ist unsicher), C bekommt 3 dazu.
    r1 = sellers.ingest(ctx, de, T1, 200, 4000, gzip.compress(country_html([("a", "Shop A", 90), ("b", "Shop B", 40), ("c", "Shop C", 33)])))
    assert r1["changes"] == 3, r1
    # Fenster 2: nur A verliert 5; B verschwindet aus der Liste (geschlossen) — das ist kein Verkauf.
    r2 = sellers.ingest(ctx, de, T2, 200, 4000, gzip.compress(country_html([("a", "Shop A", 85), ("c", "Shop C", 33)], expected=2)))
    assert r2["changes"] == 2, r2
    # Unvollständige Seite: kein Vergleich, nichts geändert.
    bad = sellers.ingest(ctx, de, T2 + 900, 200, 100, country_html([("a", "Shop A", 1)], expected=3))
    assert not bad["ok"] and "1 von 3" in bad["error"], bad

    def ts(t):
        return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:23]

    line = lambda no, t, q, buyer, seller="DE": ("P", no, 11, "N", ts(t), q, 0.5, "EUR", buyer, seller, int(now))  # noqa: E731
    ctx.lake.write("sales/lines", D2, sales.COLUMNS, [
        line("3001", T0 + 300, 4, "FR"), line("3003", T0 + 300, 6, "FR"),  # 10 Stück in Fenster 1 → A oder B
        line("3001", T1 + 100, 5, "DE"),                                     # 5 in Fenster 2 → genau A
        line("3001", T1 + 200, 2, "US"),                                     # 2 in Fenster 2 → nur „möglich“ (A fiel um 5)
        line("3001", T1 + 300, 50, "AT"),                                    # 50 → kein Shop fiel so stark
        line("3001", T0 + 400, 10, "FR", "NL"),                              # anderes Land: gehört nicht hierher
    ])
    res = tools.run(ctx, "haendler", {"country": "DE", "days": "2", "sort": "t", "dir": "asc"})
    got = [(r["buyer"], r["units"], r["status"], r["shop"]) for r in res["rows"]]
    # Vorberechnet: nur Länder mit Shopdaten (die NL-Bestellung fehlt), Positionen in der sortierten Datei.
    assert haendler.status(ctx)["stats"]["orders"] == 4 and haendler.status(ctx)["stats"]["lines"] == 5, haendler.status(ctx)
    assert "top" not in res["rows"][0] and "Zuordnung gerechnet" in res["basis"], res["basis"]
    # US: A ist im Fenster der einzige Shop mit Abgang — also eindeutig, auch wenn die 5er-Bestellung A schon ausschöpft
    # (Abgänge sind Nettowerte; der Ausschluss nimmt nie den letzten Kandidaten).
    assert got == [("FR", 10, "unsicher", "2 Shops gleich"), ("DE", 5, "eindeutig", "Shop A"), ("US", 2, "eindeutig", "Shop A"),
                   ("AT", 50, "kein Treffer", None)], got
    unsure = res["rows"][0]
    assert "Shop A (−10)" in unsure["candidates"] and "Shop B (−10)" in unsure["candidates"], unsure
    assert res["rows"][1]["shop_user"] == "a"  # Shop-Spalte: intern zur Shopseite, ↗ zu BrickLink
    assert [t["value"] for t in res["summary"]] == [4, 2, 0, 1, 1], res["summary"]
    assert tools.run(ctx, "haendler", {"country": "DE", "days": "2", "f.status.eq": "unsicher"})["total"] == 1
    # Eine Bestellung aufrufen: ihre Positionen und alle Kandidaten mit Fenster.
    detail = tools.run(ctx, "haendler", {"country": "DE", "days": "2", "order": unsure["key"]})
    assert sorted(r["item_no"] for r in detail["rows"]) == ["3001", "3003"] and detail["detail"] == "order", detail
    assert {r["shop"] for r in detail["extra"]["rows"]} == {"Shop A", "Shop B"}, detail["extra"]
    # Liste: Vorschaubilder der Positionen, ganze Zeile führt zur Bestellung; Detail: wiedererkennbarer Kopf.
    assert len(unsure["thumbs"]) == 2 and unsure["thumbs"][0]["img"].startswith("https://img.bricklink.com/ItemImage/PT/11/"), unsure["thumbs"]
    assert unsure["row_url"].startswith("/w/haendler?order=") and "×" in unsure["thumbs"][0]["title"]
    assert detail["entity"]["name"].startswith("Bestellung vom") and len(detail["entity"]["gallery"]) == 2, detail["entity"]
    assert [x["label"] for x in detail["summary"]][:4] == ["Lots", "Teile", "Wert", "Ø je Teil"], detail["summary"]
    assert all(r["fit"] == "genau" for r in detail["extra"]["rows"])
    shops = {r["username"]: r for r in tools.run(ctx, "haendler", {"country": "DE", "days": "2", "view": "shops"})["rows"]}
    assert (shops["a"]["sold"], shops["a"]["drops"], shops["a"]["orders_matched"], shops["a"]["qty"]) == (15, 2, 2, 85), shops["a"]
    assert shops["c"]["added"] == 3 and shops["b"]["sold"] == 10, shops
    # Vollständigkeit: Fenster 1 — A und B je −10, nur Kandidaten der unsicheren FR-Bestellung; Fenster 2 — A −5,
    # eindeutig zugeordnet DE 5 + US 2 ≥ 5 → vollständig. Tage nach UTC: die Fenster können über Mitternacht fallen.
    cov = tools.run(ctx, "haendler", {"country": "DE", "days": "2", "view": "vollstaendigkeit"})
    tot = {k: sum(r[k] for r in cov["rows"]) for k in (*haendler.COVER, "drops", "units", "explained")}
    assert tot == {"full": 1, "likely": 0, "partial": 0, "unsure": 2, "none_": 0, "drops": 3, "units": 25, "explained": 5}, tot
    assert [t["value"] for t in cov["summary"]] == [3, 33.3, 33.3, 0.0, 66.7], cov["summary"]
    ch = cov["chart"]  # Säulen je Tag: drei erklärte Klassen in % der Abgänge des Tages, zusammen ≤ 100
    assert [s[0] for s in ch["series"]] == ["vollständig – eindeutig", "vollständig – mit wahrscheinlichen", "teilweise erklärt"], ch
    assert ch["days"] == [r["day"] for r in cov["rows"]] and len(ch["extra"]) == len(ch["days"]), ch
    assert all(sum(s[2][i] for s in ch["series"]) <= 100 for i in range(len(ch["days"]))), ch
    # Facetten kommen mit jeder Liste: Zuordnung mit fester Reihenfolge und Anzahl.
    fac = {f["key"]: f for f in res["facets"]}
    assert [v for v, _n in fac["status"]["values"]] == ["eindeutig", "wahrscheinlich", "unsicher", "möglich", "kein Treffer"], fac
    assert dict(fac["status"]["values"])["eindeutig"] == 2 and "shop" not in fac and "t" not in fac, fac
    one = tools.run(ctx, "haendler", {"country": "DE", "days": "2", "f.status.eq": "eindeutig"})
    assert one["total"] == 2 and dict({f["key"]: f for f in one["facets"]}["status"]["values"])["unsicher"] == 1  # andere Werte zählen weiter
    # Die Liste filtert, zählt und sortiert in SQL (_sql_list): dieselben Zeilen wie die Python-Filter von run().
    base_rows = haendler.orders(haendler.current(ctx), "DE", haendler.since_us(2))[0]
    cols = {c["key"]: c for c in res["columns"]}
    for params in ({"q": "shop a"}, {"q": "fr", "sort": "value", "dir": "asc"}, {"f.units.gt": "4"}, {"f.units.between": "2..10"},
                   {"f.buyer.ne": "de", "sort": "status"}, {"f.shop.empty": "1"}, {"f.status.eq": "Kein Treffer"}, {"f.status.eq": "MÖGLICH"},
                   {"f.candidates.notcontains": "shop b", "sort": "units"}, {"f.value.le": "2,5", "f.buyer.starts": "u"}):
        got = tools.run(ctx, "haendler", {"country": "DE", "days": "2", **params})
        want = [r for r in base_rows if not params.get("q") or params["q"] in " ".join(str(r.get(k) or "") for k in ("shop", "buyer", "candidates")).lower()]
        want, _ = tools._column_filters(want, list(cols.values()), params)
        key = params.get("sort", "t")
        want = sorted([r for r in want if r.get(key) is not None], key=lambda r: tools._sort_key(r.get(key)), reverse=params.get("dir") != "asc") \
            + [r for r in want if r.get(key) is None]
        assert [r["key"] for r in got["rows"]] == [r["key"] for r in want] and got["total"] == len(want), (params, got["rows"], want)
    # Shopseite: Bestellungen, für die Shop A mindestens „unsicher“ in Frage kommt; Verlauf; Datenstände.
    sp = tools.run(ctx, "shop", {"u": "a", "days": "2"})
    assert sp["entity"]["name"] == "Shop A" and sp["entity"]["external"] == "https://store.bricklink.com/a", sp["entity"]
    assert sorted((r["buyer"], r["status"]) for r in sp["rows"]) == [("DE", "eindeutig"), ("FR", "unsicher"), ("US", "eindeutig")], sp["rows"]
    assert sp["spark"]["points"][-1][1] == 85 and len(sp["spark"]["points"]) >= 3, sp["spark"]
    assert tools.run(ctx, "shop", {"u": "nope"})["note"].startswith("Diesen Shop kennt")
    assert sp["extra"] == [] and "Lots" not in [k["label"] for k in sp["summary"]]  # ohne Datenstand keine leeren Felder
    app2, hdr = server.App(ctx), {"x-bricklink-snapshot": "1"}
    snap = lambda body, h=hdr: app2.handle_post("/api/shops/snapshot", {}, json.dumps(body).encode(), "", h)  # noqa: E731
    assert snap({"username": "a", "fields": {"lots": 12}}, {})[0] == 403  # ohne eigenen Kopf: abgewiesen
    assert snap({"username": "zz", "fields": {"lots": 1}})[0] == 400  # nie im Verzeichnis gesehen
    assert snap({"username": "a", "fields": {"lots": -1}})[0] == 400 and snap({"username": "a", "fields": {}})[0] == 422
    code, _ct, body = snap({"username": "a", "fields": {"lots": 12, "items": 85, "fans": 3, "feedback": 40, "feedback_pct": 99.5}, "source": "test"})
    assert code == 200 and json.loads(body)["stored"]["lots"] == 12, body
    assert json.loads(snap({"username": "a", "fields": {"lots": 13}})[2]).get("skipped")  # höchstens einer je 5 min
    sp = tools.run(ctx, "shop", {"u": "a", "days": "2"})
    assert sp["extra"][0]["rows"][0]["lots"] == 12 and next(t for t in sp["summary"] if t["label"] == "Lots")["value"] == 12, sp["summary"]
    assert json.loads(app2.handle("/api/shops/snapshot", {"u": "a"})[2])["last"] > 0
    assert "Shop" not in [label for label, _h in server.nav(ctx)["links"]] and app2.handle("/w/shop", {"u": "a"})[0] == 200
    # Teilseite: jeder Ledger-Verkauf des Teils (alle Händlerländer), Wochenverlauf, Link in den Katalog.
    tp = tools.run(ctx, "teil", {"type": "P", "no": "3001", "color": "11", "days": "2"})
    assert tp["total"] == 5 and {r["seller"] for r in tp["rows"]} == {"DE", "NL"}, tp["rows"]
    assert tp["entity"]["external"].startswith("https://www.bricklink.com/v2/catalog/catalogitem.page?P=3001&C=11"), tp["entity"]
    assert sum(pt[1] for pt in tp["spark"]["points"]) == 71 and tp["summary"][0]["value"] == 5, (tp["spark"], tp["summary"])
    assert tools.run(ctx, "teil", {"type": "P", "no": "9999", "color": "1"})["note"].startswith("Zu P 9999")
    assert [x["title"] for x in tp["extra"]][2].startswith("Kommt vor in") and tp["extra"][2]["rows"] == [], tp["extra"]
    assert "Teil" not in [label for label, _h in server.nav(ctx)["links"]] and app2.handle("/w/teil", {"no": "3001"})[0] == 200
    # Nachlauf: die im Shop-Land meistverkauften Ziele zuerst, sofern seit gestern nicht abgefragt.
    ctx.state.set_sales_cursors({("P", "3001", 11, "N"): {"fetched": D2}, ("P", "3003", 11, "N"): {"fetched": D2}})
    curs = {("P", "3001", 11, "N"): {"fetched": "2000-01-01"}, ("P", "3003", 11, "N"): {"fetched": "2999-01-01"}}
    hot = sales.hot_targets(ctx, D2, curs)
    assert hot[0] == ("P", "3001", 11, "N") and ("P", "3003", 11, "N") not in hot, hot
    assert sales.hot_targets(ctx_for(data_dir=ctx.settings.data_dir), D2, curs) == []  # ohne Händler-Sync: aus
    # Puffer → Lake: dieselbe Auswertung aus Parquet.
    # Änderungen älter als eine Stunde gingen schon beim Übernehmen in den Lake; der Rest jetzt.
    sellers.flush(ctx, force=True)
    assert not ctx.state.seller_changes() and rows(ctx, sellers.DATASET, None, "count(*)")[0][0] == 5  # alle Tage (UTC-Partition)
    # Neuer Datenstand: der Index baut im Hintergrund neu, bis dahin antwortet der alte (gleiche Zeilen).
    old_index = haendler.current(ctx).path
    assert tools.run(ctx, "haendler", {"country": "DE", "days": "2"})["total"] == 4
    assert haendler.refresh(ctx).path != old_index
    assert tools.run(ctx, "haendler", {"country": "DE", "days": "2"})["total"] == 4
    # Lake-Datei doppelt (zwei gleichzeitige Flushes, so am 2026-12-03 passiert): jede Änderung zählt einmal.
    for f in glob.glob(ctx.lake.glob(sellers.DATASET)):
        shutil.copy(f, f.replace(".parquet", "-copy.parquet"))
    ctx.state.set("sellers:version", (ctx.state.get("sellers:version") or 0) + 1)
    haendler.refresh(ctx)
    again = tools.run(ctx, "haendler", {"country": "DE", "days": "2", "sort": "t", "dir": "asc"})
    assert [(r["units"], r["status"]) for r in again["rows"]] == [(10, "unsicher"), (5, "eindeutig"), (2, "eindeutig"), (50, "kein Treffer")], again["rows"]

    # Umleitung (der tägliche 302 um ~06:50 UTC auf allen IPs): kurz warten, kein Ratenlimit lernen.
    assert sellers.verdict(302, "") == "other" and sellers.verdict(405, "") == "bot" and sellers.verdict(200, "ok") is None
    red = sellers.ingest(ctx, de, now, 302, 0, b"", location="https://www.bricklink.com/x.asp")
    assert red["stop"] and red["pause_until"] - _time.time() <= 601, red
    assert "302 → https://www.bricklink.com/x.asp" in sellers.next_path(ctx)["reason"]
    assert sellers.next_path(ctx)["pace"] == 60 and sellers._pace(ctx)["limit"] == 0  # Takt unverändert
    ctx.state.set("sellers:pause", {})
    # Bot-Prüfung: anhalten und exponentiell zurückziehen, Abstand wächst.
    stop = sellers.ingest(ctx, de, now, 405, 0, b"")
    assert stop["stop"] and "Bot-Prüfung" in sellers.next_path(ctx)["reason"]
    assert stop["kind"] == "bot" and stop["limit"] == 60 and stop["pace"] == 90, stop  # → ntfy-Meldung des Abrufers
    assert sellers.next_path(ctx)["pace"] == 60 * 1.5  # Grenze 60 s
    for _ in range(200):  # lange ruhig: der Abstand sinkt, aber nie unter Grenze × 1,5
        sellers._pace(ctx, "ok")
    assert sellers._pace(ctx)["seconds"] == 90 and sellers._pace(ctx)["limit"] == 60
    hours = sellers.status(ctx)["hourly"]
    assert any(v.get("nas", {}).get("challenge") for v in hours.values()) and any(v.get("nas", {}).get("ok") for v in hours.values())
    assert sellers.status(ctx)["cadence"]["home"] == 15.0
    again = sellers.ingest(ctx, de, now, 200, 300, b"<title>Human Verification</title>")
    assert again["stop"] and ctx.state.get("sellers:pause")["streak"] == 2
    ctx.state.set("sellers:pause", {})
    assert sellers.traffic(ctx)["requests"] >= 2  # gezählt wird weiter, ein Tagesbudget gibt es nicht mehr
    # Alte, von 302 hochgetriebene Grenze (110,5 s): einmal auf die letzte echte Prüfung (49,1 s) zurück.
    old = ctx_for(data_dir=tempfile.mkdtemp(), BRICKLINK_DATA_SELLER_TOKEN="tok")
    old.state.set("sellers:pace", {"seconds": 165.7, "ok": 3, "limit": 110.5})
    assert sellers._pace(old)["limit"] == 49.1 and abs(sellers._pace(old)["seconds"] - 73.65) < 0.01
    old.state.set("sellers:pace", {**old.state.get("sellers:pace"), "limit": 80.0})  # danach echt gelernt: bleibt
    assert sellers._pace(old)["limit"] == 80

    # HTTP: nur mit Token; Status ohne.
    app = server.App(ctx)
    assert app.handle_agent("/api/sellers/next", {}, "")[0] == 403
    assert app.handle_agent("/api/sellers/next", {}, "Bearer tok")[0] == 200 and ctx.state.get("sellers:agents")["nas"]["at"]
    assert app.handle_post("/api/sellers/ingest", {"at": "1", "status": "200"}, b"", "Bearer falsch")[0] == 403
    code, _c, body = app.handle_post("/api/sellers/ingest", {"path": sellers.BROWSE, "at": str(now), "status": "200"}, gzip.compress(browse), "Bearer tok")
    assert code == 200 and json.loads(body)["ok"]
    assert json.loads(app.handle("/api/sellers/status", {})[2])["stores"] == 3
    # Zu wenig Kapazität (ein Abrufer, 1 Seite je 15 min): das eigene Land behält den Takt so weit
    # es geht, der Rest teilt sich, was übrig bleibt — nach √(Shops).
    big = ctx_for(data_dir=tempfile.mkdtemp(), BRICKLINK_DATA_SELLER_TOKEN="tok")
    big.state.set("sellers:countries", {"DE": {"name": "D", "stores": 1800}, "US": {"name": "U", "stores": 6600},
                                        "MT": {"name": "M", "stores": 1}, "LU": {"name": "L", "stores": 25}})
    big.state.set("sellers:pace", {"seconds": 60.0, "ok": 0, "limit": 40.0})  # 60 Seiten/h × 0,9 = 54
    iv = sellers.intervals(big)
    # Übrige stündlich (3/h), DE bekommt den Rest: 4 + 47 = 51/h.
    assert iv["US"] == iv["MT"] == iv["LU"] == 3600 and abs(iv["DE"] - 3600 / 51) < 0.01, iv
    tight = ctx_for(data_dir=big.settings.data_dir, BRICKLINK_DATA_SELLER_TOKEN="tok")
    tight.state.set("sellers:pace", {"seconds": 600.0, "ok": 0, "limit": 40.0})  # 6/h × 0,9 = 5,4
    iv = sellers.intervals(tight)
    assert iv["DE"] == 900 and iv["US"] == 3600 and iv["MT"] > iv["LU"] > 3600, iv  # DE zuerst, dann große Märkte
    assert sellers.status(tight)["plan"]["at_target"] == 1 and sellers.status(tight)["plan"]["home_s"] == 900
    # Zweiter Ausgang (Router bei Max): eigene Länder, eigener Takt, eigener Rückzug.
    ctx.state.set("sellers:last", {})
    sellers.heartbeat(ctx, "router", "2")
    t = _time.time()
    a = sellers.next_path(ctx, t, agent="nas")
    b = sellers.next_path(ctx, t, agent="router")
    assert a["path"] == de and b["path"] == "/browseStores.asp?countryID=LU&groupState=Y", (a, b)  # nie dieselbe Seite
    assert b["pace"] == a["pace"] == 135, (a, b)  # neuer Ausgang beginnt mit der bekannten Grenze (90 s), tastet nicht neu an
    assert sellers.next_path(ctx, t, agent="router")["path"] == b["path"]  # eigene Seite erneut, DE gehört dem NAS
    off = sellers.ingest(ctx, b["path"], t, 0, 0, b"", agent="router")  # Tunnel noch nicht da: kurz warten, kein Rückzug
    assert off["stop"] and off["pause_until"] - _time.time() <= 61 and not (ctx.state.get("sellers:pause:router") or {}).get("streak")
    assert sellers._live_agents(ctx, _time.time()) == ["nas"]  # ohne Verbindung zählt er nicht als Kapazität
    ctx.state.set("sellers:pause:router", {})
    sellers.ingest(ctx, b["path"], t, 405, 0, b"", agent="router")
    assert "Rückzug" in sellers.next_path(ctx, t + 60, agent="router")["reason"]
    assert "Rückzug" not in sellers.next_path(ctx, t + 60, agent="nas")["reason"]  # der NAS-Ausgang läuft weiter
    code, _c, body = app.handle_agent("/api/sellers/next", {"agent": "router"}, "Bearer tok")
    assert code == 200 and json.loads(body)["path"] is None
    st_ = sellers.status(ctx)["agents"]
    assert set(st_) == {"nas", "router"} and st_["router"]["pause"]["streak"] == 1, st_
    page = server.system_page(ctx, jobs.status(ctx)).decode()
    assert "Händler-Sync" in page and "vom NAS" in page, page[-3000:]
    assert app.handle("/w/haendler", {})[0] == 200
    # Zwei Abrufer liefern im selben Augenblick ab: der Puffer geht genau einmal in den Lake.
    ctx.state.seller_update("DE", now, [("a", "Shop A", 80)], [("DE", "a", "Shop A", now - 900, now, 85, 80)])
    write, done = ctx.lake.write, []
    ctx.lake.write = lambda *a, **k: (_time.sleep(0.2), write(*a, **k))[1]
    threads = [threading.Thread(target=lambda: done.append(sellers.flush(ctx, force=True))) for _ in range(2)]
    [th.start() for th in threads]
    [th.join() for th in threads]
    ctx.lake.write = write
    assert sorted(done) == [0, 1], done
    print("sellers: ok")


def test_sales_leftover() -> None:
    from bricklink_data import sales

    # Tageslauf: Hintergrund hält 3 Calls je Shop frei; Nachlauf darf sie (und den Rest) aufbrauchen.
    ctx = ctx_for(BRICKLINK_AFFILIATE_APIKEY="own-key", BRICKLINK_DATA_API_BUDGET="2", BRICKLINK_DATA_API_CAP="6",
                  BRICKLINK_DATA_INTERACTIVE_RESERVE="3", BRICKLINK_DATA_SALES_RESERVE="0",
                  BRICKLINK_DATA_SALES_LEFTOVER_KEEP="1")
    jobs.run_job(ctx, "catalog", D2)
    jobs.run_job(ctx, "shops", D2)
    jobs.run_job(ctx, "priceguide", D2)
    total = len(sales.targets(ctx))
    first = jobs.run_job(ctx, "sales", D2)
    assert first["ok"] and first["fetched"] == 4, first  # 2 je Shop (Hintergrund-Deckel)
    out = jobs.run_leftover(ctx)
    assert out["ok"] and out["fetched"] == min(total - 4, 6), (out, total)  # bis 6 − 1 Rest je Shop
    assert ctx.state.get("sales_leftover:day") == st.quota_day()
    assert any(r["job"] == "sales-nachlauf" for r in ctx.state.recent_runs(5))
    assert ctx.state.ok_on("sales", D2)  # der Tageslauf-Job bleibt eigenständig
    print("sales leftover: ok")


def test_tool_cache() -> None:
    """Ein neuer Datenstand ersetzt den alten: blieben alte Stände liegen, wüchse der Dienst je
    Stand um ~330 MB bis zum OOM (2026-12-22)."""
    tools._cache.clear()
    calls: list[str] = []

    def load(v: str):
        return lambda: calls.append(v) or v

    for v in ("a", "b", "c"):
        assert tools._cached(["lager"], load(v), [v]) == v
        assert tools._cached(["lager"], load(v), [v]) == v
    assert calls == ["a", "b", "c"], calls
    assert len(tools._cache) == 1, list(tools._cache)
    # Andere Parameter leben daneben; Abgelaufenes verschwindet beim nächsten Rechnen.
    tools._cached(["umsatz", 30], load("x"), ["c"])
    assert len(tools._cache) == 2
    for k, e in list(tools._cache.items()):
        tools._cache[k] = (e[0] - tools.CACHE_TTL, *e[1:])
    tools._cached(["umsatz", 90], load("y"), ["c"])
    assert list(tools._cache) == ['["umsatz", 90]'], list(tools._cache)
    tools._cache.clear()


def test_lake_temp_dir() -> None:
    """Verbindungen laufen nebeneinander (Index-Bau, Jobs, Seiten). Teilen sie sich das Auslagerungsverzeichnis, überschreiben
    und löschen sie einander die gleichnamigen duckdb_temp_storage_*-Dateien: Lesefehler, falsche Daten, Segfault (2026-12-22)."""
    lake = Lake(tempfile.mkdtemp(), "64MB")
    spill = "CREATE TEMP TABLE x AS SELECT i, md5((i + {0})::VARCHAR) AS m FROM range(2000000) r(i)"
    check = "SELECT count(*) FILTER (WHERE m = md5((i + {0})::VARCHAR)) FROM x"
    a, b = lake.con(), lake.con()
    a.execute(spill.format(0))
    b.execute(spill.format(7))
    assert b.execute(check.format(7)).fetchone()[0] == 2_000_000
    b.close()  # räumt nur die eigenen Dateien weg
    assert a.execute(check.format(0)).fetchone()[0] == 2_000_000
    a.close()
    assert os.listdir(os.path.join(lake.root, "tmp")) == []
    shutil.rmtree(lake.root)
    print("lake temp dir: ok")


def test_haendler_lines_memory() -> None:
    """Positionsdateien eines großen Landes unter knappem Limit: mit zwei Threads stapelten sich beim sortierten Schreiben
    fertige Row-Groups (nicht auslagerbar) bis ans DuckDB-Limit — je nach Last mal OutOfMemory, mal nicht (2026-12-22)."""
    lake = Lake(tempfile.mkdtemp(), "80MB")
    con = lake.con()
    con.execute("CREATE TEMP TABLE d AS SELECT 'US' AS country")
    con.execute("""CREATE TEMP VIEW sales AS SELECT 'US' AS seller_country, 'DE' AS buyer_country, 'P' AS item_type,
        (hash(i) % 40000)::VARCHAR AS item_no, (i % 90)::INTEGER AS color_id, 'N' AS cond, 1 AS quantity, (hash(i) % 997) / 100 AS unit_price,
        make_timestamp(((hash(i + 1) % 2000000) * 1000000 + 1)::BIGINT) AS date_ordered FROM range(800000) r(i)""")
    con.execute("CREATE TEMP VIEW items AS SELECT 'P' AS item_type, i::VARCHAR AS item_no, repeat(md5(i::VARCHAR), 3) AS name, 1 AS category_id FROM range(40000) r(i)")
    out = os.path.join(lake.root, "lines")
    assert haendler._lines(con, {"sales": D2, "items": D2}, 0, out) == 800_000
    # Nach Zeit sortiert, sonst läse die Bestellseite statt einer Row-Group die ganze Datei.
    assert con.execute(f"SELECT count(*) FROM (SELECT t < lag(t) OVER (ORDER BY file_row_number) AS back FROM "
                       f"read_parquet('{out}/US.parquet', file_row_number=true)) WHERE back").fetchone()[0] == 0
    con.close()
    shutil.rmtree(lake.root)
    print("haendler lines memory: ok")


def test_worker() -> None:
    """Schweres läuft in eigenem Prozess (danach ist der Speicher zurück) und nie nebeneinander: der Dienst hielt nach
    Index-Bau und Tageslauf 0,7–1,1 GB fest und riss damit den Node in den OOM (2026-12-29)."""
    import sys

    from bricklink_data import worker

    mod = tempfile.mkdtemp()
    with open(os.path.join(mod, "worker_probe.py"), "w") as fh:
        fh.write("import os\n\n\ndef where(ctx, a, *, b):\n    print('nicht ins Ergebnis')\n    os.write(1, b'DuckDB-Fortschritt am Python-stdout vorbei')\n"
                 "    return os.getpid(), ctx.settings.data_dir, ctx.state.get('probe'), a + b\n\n\n"
                 "def fail(ctx):\n    raise ValueError('kaputt')\n\n\ndef killed(ctx):\n    os.kill(os.getpid(), 9)\n")
    sys.path.insert(0, mod)
    import worker_probe

    # Anderer Prozess, aber dieselben Einstellungen (nicht die der Umgebung) und derselbe Datenbestand.
    ctx = ctx_for()
    ctx.state.set("probe", 7)
    os.environ["BRICKLINK_DATA_DIR"] = "/nirgendwo"
    pid, *rest = worker.run(ctx, worker_probe.where, 1, b=2)
    assert pid != os.getpid() and rest == [ctx.settings.data_dir, 7, 3], (pid, rest)
    # Ein Fehler kommt mit Typ und Text zurück, ein getöteter Prozess als Fehler statt als Ergebnis.
    for fn, typ, text in ((worker_probe.fail, ValueError, "kaputt"), (worker_probe.killed, RuntimeError, "-9")):
        try:
            worker.run(ctx, fn)
        except typ as exc:
            assert text in str(exc), exc
        else:
            raise AssertionError(f"{fn.__name__}: Fehler ging verloren")
    # Index-Bau und die Jobs des Zeitplans gehen über den Worker.
    seen: list[str] = []
    orig = worker.run
    worker.run = lambda c, fn, *a, **k: seen.append(f"{fn.__module__.split('.')[-1]}.{fn.__name__}") or fn(c, *a, **k)
    try:
        haendler.refresh(ctx)
        jobs.run_daily(ctx, D2, isolate=True)
        jobs.run_leftover(ctx, isolate=True)
    finally:
        worker.run = orig
    assert seen == ["haendler.build", *(f"{n}.run" for n in jobs.JOBS), "sales.run"], seen
    # Solange ein Index baut, ist nichts fällig — auch kein Versuch, der 3 h Wartezeit auslöst.
    late = ctx_for(BRICKLINK_DATA_RUN_HOUR_UTC="0", BRICKLINK_DATA_SALES_LEFTOVER_HOUR_UTC=str(datetime.now(timezone.utc).hour))
    sched = jobs.Scheduler(late)
    assert sched.due()
    stop = threading.Event()
    th = threading.Thread(target=stop.wait, daemon=True)
    th.start()
    haendler._building[late.settings.data_dir] = th
    assert not sched.due() and not sched.leftover_due()
    stop.set()
    th.join()
    assert sched.due()
    print("worker: ok")


main = ctx_for()
test_catalog(main)
test_shops(main)
test_priceguide_store_api(main)
test_tools(main)
test_market_rows(main)
test_status_and_http(main)
test_daily_and_lock(main)
test_token_warning(main)
test_priceguide_errors()
test_priceguide_affiliate()
test_quota_day()
test_tool_cache()
test_lake_temp_dir()
test_haendler_lines_memory()
test_priceguide_multikey()
test_priceguide_affiliate_cap()
test_priceguide_body_limits()
test_unpriced()
test_sales()
test_discover()
test_read_api()
test_backup_and_retention()
test_roi()
test_sets()
test_relations()
test_resolve()
test_sellers()
test_sales_leftover()
test_api_fallback()
test_probe()
test_worker()
print("ALLE TESTS OK")

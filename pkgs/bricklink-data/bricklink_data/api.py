"""Lese-API für andere Dienste (bricklink-mcp): Katalog, Markt, eigene Shops, Einzelverkäufe —
aus dem Lake, ohne BrickLink-Call. Damit gibt es EINEN Dienst, der mit BrickLink spricht, und
ein Kontingent (siehe server.App.acquire).

Ausnahmen, die BrickLink fragen (immer im interactive-Kontingent bzw. über den Affiliate-Key):
  - market/item?fresh=1: fehlt der Preis-Guide oder ist er älter als 24 h, sofort nachholen.
  - catalog/subsets: Set-Inhalte gibt es nicht als Katalog-Export; Store API, 30 Tage gecacht.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import date, datetime, timezone
from typing import Any

from bricklink_mcp.store import StoreApi

from . import priceguide
from .context import Context
from .priceguide import API_TYPES, COLUMNS, Key
from .state import Quota

FRESH_SECONDS = 24 * 3600
PER_SALE_SECONDS = 7 * 86400
SUBSETS_TTL = 30 * 86400
# Tage, in denen market/item den jüngsten Stand sucht: der Tageslauf deckt alles täglich ab.
MARKET_DAYS = 3
_FRESH_LOCK = threading.Lock()


class NotFound(Exception):
    pass


class BadRequest(Exception):
    pass


def _type(value: str | None) -> str:
    t = (value or "").strip().upper()
    t = {v: k for k, v in API_TYPES.items()}.get(t, t[:1])
    if t not in API_TYPES:
        raise BadRequest(f"unbekannter Item-Typ {value!r} (P, S, M, G, B, C, I, O)")
    return t


def _no(value: str | None) -> str:
    no = (value or "").strip()
    if not no or len(no) > 64:
        raise BadRequest("Item-Nummer fehlt")
    return no


def _color(value: str | None) -> int:
    try:
        return int(value or 0)
    except ValueError as exc:
        raise BadRequest(f"color muss eine Zahl sein, nicht {value!r}") from exc


def _rows(cur: Any) -> list[dict[str, Any]]:
    names = [d[0] for d in cur.description]
    return [
        {k: (v.isoformat() if isinstance(v, (date, datetime)) else v) for k, v in zip(names, row)}
        for row in cur.fetchall()
    ]


def _file(ctx: Context, dataset: str, day: str | None, part: str) -> str | None:
    if not day:
        return None
    path = os.path.join(ctx.lake.dir(dataset, day), f"{part}.parquet")
    return path if os.path.exists(path) else None


def _q(path: str) -> str:
    return path.replace("'", "''")


# ── Katalog ─────────────────────────────────────────────────────────────────


def _catalog_day(ctx: Context) -> str | None:
    return ctx.state.get("snapshot:catalog")


def catalog_item(ctx: Context, q: dict[str, str]) -> dict[str, Any]:
    t, no = _type(q.get("type")), _no(q.get("no"))
    day = _catalog_day(ctx)
    items = _file(ctx, "catalog/items", day, t)
    if not items:
        raise NotFound("kein Katalog-Snapshot für diesen Typ")
    con = ctx.lake.con()
    try:
        found = _rows(con.execute(f"SELECT * FROM read_parquet('{_q(items)}') WHERE item_no = ?", [no]))
        if not found:
            raise NotFound(f"{t} {no} nicht im Katalog ({day})")
        item = found[0]
        cats = ctx.lake.latest("catalog/categories")
        if cats and item.get("category_id") is not None:
            row = con.execute(
                f"SELECT name FROM read_parquet('{_q(ctx.lake.glob('catalog/categories', cats))}') WHERE category_id = ?",
                [item["category_id"]],
            ).fetchone()
            item["category"] = row[0] if row else None
        item["colors"] = _known_colors(ctx, con, t, no, item.get("image_color"))
    finally:
        con.close()
    return {"snapshot": day, "item": item}


def _known_colors(ctx: Context, con: Any, t: str, no: str, image_color: int | None) -> list[dict[str, Any]]:
    """Farben, in denen es das Item gibt: Part-Color-Codes, aktive Kombinationen aus der
    Farbsuche (Angebot oder Verkäufe) und die Bildfarbe."""
    ids: dict[int, str | None] = {}
    codes = ctx.lake.glob("catalog/part_colors", _catalog_day(ctx)) if _catalog_day(ctx) in ctx.lake.days("catalog/part_colors") else None
    if codes:
        for cid, code in con.execute(
            f"SELECT color_id, code FROM read_parquet('{_q(codes)}') WHERE item_type = ? AND item_no = ?", [t, no]
        ).fetchall():
            ids[int(cid)] = code
    for cid in ctx.state.active_colors(t, no):
        ids.setdefault(cid, None)
    if image_color is not None and not ids:
        ids[int(image_color)] = None
    names = _color_names(ctx, con)
    return [{"color_id": c, "name": names.get(c), "code": code} for c, code in sorted(ids.items())]


def _color_names(ctx: Context, con: Any) -> dict[int, str]:
    day = ctx.lake.latest("catalog/colors")
    if not day:
        return {}
    return {
        int(c): n
        for c, n in con.execute(f"SELECT color_id, name FROM read_parquet('{_q(ctx.lake.glob('catalog/colors', day))}')").fetchall()
    }


def catalog_colors(ctx: Context, q: dict[str, str]) -> dict[str, Any]:
    con = ctx.lake.con()
    try:
        if q.get("no"):
            t, no = _type(q.get("type") or "P"), _no(q.get("no"))
            return {"item_type": t, "item_no": no, "colors": _known_colors(ctx, con, t, no, None)}
        day = ctx.lake.latest("catalog/colors")
        if not day:
            raise NotFound("keine Farbliste")
        return {
            "snapshot": day,
            "colors": _rows(con.execute(f"SELECT * FROM read_parquet('{_q(ctx.lake.glob('catalog/colors', day))}') ORDER BY color_id")),
        }
    finally:
        con.close()


def catalog_categories(ctx: Context, q: dict[str, str]) -> dict[str, Any]:
    day = ctx.lake.latest("catalog/categories")
    if not day:
        raise NotFound("keine Kategorienliste")
    con = ctx.lake.con()
    try:
        return {
            "snapshot": day,
            "categories": _rows(con.execute(f"SELECT * FROM read_parquet('{_q(ctx.lake.glob('catalog/categories', day))}') ORDER BY category_id")),
        }
    finally:
        con.close()


def catalog_search(ctx: Context, q: dict[str, str]) -> dict[str, Any]:
    """Rangfolge: exakte Nummer > exakter Name > Präfix (Nummer oder Name) > Teilwort. Innerhalb
    eines Rangs das am meisten Verkaufte (Preis-Guide), dann kurze Namen zuerst."""
    text = (q.get("q") or "").strip()
    if len(text) < 2:
        raise BadRequest("q braucht mindestens 2 Zeichen")
    day = _catalog_day(ctx)
    if not day:
        raise NotFound("kein Katalog-Snapshot")
    types = [_type(q.get("type"))] if q.get("type") else None
    limit = max(1, min(200, int(q.get("limit") or 25)))
    if types:
        files = [f for f in (_file(ctx, "catalog/items", day, t) for t in types) if f]
        if not files:
            raise NotFound("kein Katalog-Snapshot für diesen Typ")
        src = "[" + ",".join(f"'{_q(f)}'" for f in files) + "]"
    else:
        src = f"'{_q(ctx.lake.glob('catalog/items', day))}'"
    low = text.casefold()
    words = [w for w in low.split() if w]
    con = ctx.lake.con()
    try:
        word_filter = " AND ".join(["lower(name) LIKE ?"] * len(words)) or "false"
        rows = _rows(
            con.execute(
                f"""
                WITH i AS (SELECT item_type, item_no, name, category_id, year FROM read_parquet({src}, union_by_name=true)),
                hit AS (
                    SELECT *, CASE
                        WHEN lower(item_no) = ? THEN 0
                        WHEN lower(name) = ? THEN 1
                        WHEN starts_with(lower(item_no), ?) OR starts_with(lower(name), ?) THEN 2
                        ELSE 3 END AS rank
                    FROM i
                    WHERE lower(item_no) = ? OR starts_with(lower(item_no), ?) OR ({word_filter}))
                SELECT * FROM hit ORDER BY rank, length(name), item_no LIMIT ?
                """,
                [low, low, low, low, low, low, *[f"%{w}%" for w in words], limit],
            )
        )
    finally:
        con.close()
    return {"snapshot": day, "query": text, "results": rows}


def catalog_subsets(ctx: Context, q: dict[str, str]) -> dict[str, Any]:
    """Set-Inhalt (Store API /subsets), 30 Tage gecacht, Abruf im interactive-Kontingent."""
    t, no = _type(q.get("type") or "S"), _no(q.get("no"))
    flags = (q.get("break_minifigs") in ("1", "true"), q.get("instruction") in ("1", "true"))
    key = f"cache:subsets:{t}:{no}:{int(flags[0])}{int(flags[1])}"
    hit = ctx.state.get(key)
    if hit and time.time() - hit.get("at", 0) < SUBSETS_TTL:
        return {"item_type": t, "item_no": no, "cached_at": hit["at"], "entries": hit["data"]}
    data = _interactive_call(ctx, lambda api: api.subsets(API_TYPES[t], no, *flags))
    ctx.state.set(key, {"at": int(time.time()), "data": data})
    return {"item_type": t, "item_no": no, "cached_at": int(time.time()), "entries": data}


class _Interactive:
    """Budget-Objekt für StoreApi: bucht im interactive-Kontingent (wie der MCP)."""

    def __init__(self, ctx: Context) -> None:
        self._ctx = ctx

    def spend(self, store: str, n: int = 1) -> None:
        cap = self._ctx.settings.api_cap
        self._ctx.state.acquire(store, n, "interactive", class_cap=cap, total_cap=cap, keep_free=0)

    def cached(self, _key: str, _ttl: int) -> None:
        return None

    def store(self, _key: str, _value: Any) -> None:
        return None


def _interactive_call(ctx: Context, call: Any) -> Any:
    last: Exception | None = None
    for store in ctx.settings.bl.stores:
        if not store.usable:
            continue
        try:
            return call(StoreApi(ctx.settings.bl, _Interactive(ctx), store))
        except Quota as exc:
            last = exc
    raise Quota(str(last) if last else "kein Shop mit API-Credentials")


# ── Markt ───────────────────────────────────────────────────────────────────


def _latest_pg(ctx: Context, key: Key, where: str = "") -> dict[str, Any] | None:
    days = ctx.lake.days("priceguide")[-MARKET_DAYS:]
    if not days:
        return None
    files = []
    for day in days:
        base = ctx.lake.dir("priceguide", day)
        files.extend(os.path.join(base, f) for f in os.listdir(base) if f.endswith(".parquet"))
    if not files:
        return None
    src = "[" + ",".join(f"'{_q(f)}'" for f in files) + "]"
    con = ctx.lake.con()
    try:
        rows = _rows(
            con.execute(
                f"SELECT * FROM read_parquet({src}, union_by_name=true) WHERE item_type = ? AND item_no = ? AND color_id = ? "
                f"{'AND ' + where if where else ''} ORDER BY fetched_at DESC LIMIT 1",
                list(key),
            )
        )
    finally:
        con.close()
    return rows[0] if rows else None


STOCK = "(inv_new_lots IS NOT NULL OR inv_used_lots IS NOT NULL)"
PER_SALE = "source = 'store_api' AND (ord_new_lots IS NOT NULL OR ord_used_lots IS NOT NULL)"


def _fetch_sold_per_sale(ctx: Context, key: Key) -> bool:
    """Verkaufsblöcke mit Umrechnung je Verkauf (Store API, zwei Calls interactive). Das
    Angebot ist im Affiliate-Stand exakt und wird nicht neu geholt."""
    s = ctx.settings
    blocks: dict[str, dict[str, Any]] = {}
    for block in ("ord_new", "ord_used"):
        guide, cond = priceguide.STORE_PARAMS[block]
        data = _interactive_call(
            ctx, lambda api, g=guide, c=cond: api.price_guide(API_TYPES[key[0]], key[1], key[2], g, c, currency_code=s.currency)
        )
        blocks[block] = priceguide._store_block(data or {})
    day = date.today().isoformat()
    ctx.lake.write("priceguide", day, COLUMNS, [priceguide._row(key, "store_api", s.currency, blocks)], part=f"fresh-{time.time_ns()}")
    return True


def _fetch_now(ctx: Context, key: Key) -> bool:
    """Ein Item-Farbe sofort abrufen und als eigene Datei in den heutigen Preis-Guide legen.
    Affiliate (ein Request, alle vier Blöcke) vor Store API (vier Calls, interactive)."""
    s = ctx.settings
    day = date.today().isoformat()
    rows: list[tuple] = []
    stats: dict[str, Any] = {}
    answered = False
    with _FRESH_LOCK:
        if s.affiliate_keys:
            for batch, payload in priceguide.affiliate_stream(ctx, iter([[key]]), stats):
                answered = True
                for k, row, active in priceguide.affiliate_rows(batch, payload, s.currency):
                    rows.append(row)
                    if active:
                        ctx.state.mark_active([k], day)
            if answered and not rows:
                ctx.state.mark_unpriced([key], day)
        # Store API nur, wenn der Affiliate-Weg nicht antworten konnte (kein Key, Deckel, Fehler);
        # eine leere Affiliate-Antwort heißt „nicht bepreisbar", das wäre dort genauso.
        if not answered:
            blocks: dict[str, dict[str, Any]] = {}
            for block, (guide, cond) in priceguide.STORE_PARAMS.items():
                data = _interactive_call(
                    ctx, lambda api, g=guide, c=cond: api.price_guide(API_TYPES[key[0]], key[1], key[2], g, c, currency_code=s.currency)
                )
                blocks[block] = priceguide._store_block(data or {})
            rows.append(priceguide._row(key, "store_api", s.currency, blocks))
        if rows:
            ctx.lake.write("priceguide", day, COLUMNS, rows, part=f"fresh-{time.time_ns()}")
            ctx.state.mark_seen([key], day)
    return bool(rows)


def market_item(ctx: Context, q: dict[str, str]) -> dict[str, Any]:
    """Jüngster Preis-Guide einer Item-Farbe, beide Zustände.

    fresh=1: fehlt der Stand oder ist er älter als 24 h, sofort nachholen.
    fx=per_sale (mit fresh=1): Verkaufspreise wie auf BrickLinks Webseite (jeder Verkauf zum
    Kurs seines Tages) — fehlen sie oder sind sie älter als 7 Tage, zwei Store-API-Calls im
    interactive-Kontingent. Das Angebot kommt immer aus dem jüngsten Stand (dort exakt)."""
    key: Key = (_type(q.get("type")), _no(q.get("no")), _color(q.get("color")))
    fresh = q.get("fresh") in ("1", "true")
    want_per_sale = (q.get("fx") or "") == "per_sale"
    # Maßgeblich fürs Alter ist der volle Stand (mit Angebot); ein per_sale-Abruf allein
    # (nur Verkaufsblöcke) macht ihn nicht frisch.
    full = _latest_pg(ctx, key, STOCK)
    fetched: list[str] = []
    if fresh and (full is None or time.time() - (full.get("fetched_at") or 0) > FRESH_SECONDS):
        if _fetch_now(ctx, key):
            fetched.append("latest")
            full = _latest_pg(ctx, key, STOCK)
    row = _latest_pg(ctx, key)
    if row is None:
        unpriced = key in ctx.state.unpriced("0000-00-00")
        raise NotFound(f"kein Preis-Guide für {key}" + (" (bei BrickLink nicht bepreisbar)" if unpriced else ""))
    stock = full or row
    sold = row
    note = None
    if want_per_sale:
        per_sale = _latest_pg(ctx, key, PER_SALE)
        if fresh and (per_sale is None or time.time() - (per_sale.get("fetched_at") or 0) > PER_SALE_SECONDS):
            try:
                if _fetch_sold_per_sale(ctx, key):
                    fetched.append("per_sale")
                    per_sale = _latest_pg(ctx, key, PER_SALE)
            except Quota as exc:
                note = f"per_sale nicht abrufbar: {exc}"
        if per_sale is not None:
            sold = per_sale
        elif note is None:
            note = "per_sale liegt nicht vor (fresh=1 holt es)"
    merged = {**stock}
    for k, v in sold.items():
        if k.startswith("ord_") or k == "source":
            merged[k] = v
    from .reports import _market_conditions

    return {
        "item_type": key[0], "item_no": key[1], "color_id": key[2],
        "fetched_now": bool(fetched), "fetched": fetched,
        "age_seconds": int(time.time() - (stock.get("fetched_at") or 0)),
        "sold_age_seconds": int(time.time() - (sold.get("fetched_at") or 0)),
        "stock_age_seconds": int(time.time() - (stock.get("fetched_at") or 0)),
        **({"note": note} if note else {}),
        "conditions": _market_conditions(merged),
    }


# ── Einzelverkäufe ──────────────────────────────────────────────────────────


def sales_item(ctx: Context, q: dict[str, str]) -> dict[str, Any]:
    t, no, c = _type(q.get("type")), _no(q.get("no")), _color(q.get("color"))
    cond = (q.get("cond") or "").upper()[:1]
    days = max(1, min(3650, int(q.get("days") or 183)))
    limit = max(1, min(20000, int(q.get("limit") or 2000)))
    if not ctx.lake.days("sales/lines"):
        raise NotFound("noch kein Verkaufs-Ledger")
    cursor = {
        c_: v for c_, v in ((cc, ctx.state.sales_cursors_for(t, no, c, cc)) for cc in ("N", "U")) if v
    }
    con = ctx.lake.con()
    try:
        where = "item_type = ? AND item_no = ? AND color_id = ? AND date_ordered >= now() - to_days(?)" + (" AND cond = ?" if cond else "")
        params: list[Any] = [t, no, c, days] + ([cond] if cond else [])
        src = f"read_parquet('{_q(ctx.lake.glob('sales/lines'))}', hive_partitioning=true, union_by_name=true)"
        lines = _rows(
            con.execute(
                f"SELECT cond, date_ordered, quantity, unit_price, currency, buyer_country, seller_country "
                f"FROM {src} WHERE {where} ORDER BY date_ordered DESC LIMIT ?",
                params + [limit],
            )
        )
        monthly = _rows(
            con.execute(
                f"SELECT cond, strftime(date_ordered, '%Y-%m') AS month, count(*) AS sales, sum(quantity) AS qty, "
                f"round(sum(quantity * unit_price), 4) AS revenue, round(avg(unit_price), 4) AS avg_price "
                f"FROM {src} WHERE {where} GROUP BY ALL ORDER BY month, cond",
                params,
            )
        )
    finally:
        con.close()
    return {
        "item_type": t, "item_no": no, "color_id": c,
        "tracked": {k: {"fetched": v.get("fetched"), "detail": v.get("detail")} for k, v in cursor.items()},
        "monthly": monthly, "lines": lines,
    }


# ── Eigene Shops ────────────────────────────────────────────────────────────


def _store(ctx: Context, q: dict[str, str]) -> str:
    slug = q.get("store", "")
    if slug not in {s.slug for s in ctx.settings.bl.stores}:
        raise BadRequest(f"unbekannter Shop {slug!r}")
    return slug


def shop_inventory(ctx: Context, q: dict[str, str]) -> dict[str, Any]:
    slug = _store(ctx, q)
    day = ctx.lake.latest("shop/inventory")
    path = _file(ctx, "shop/inventory", day, slug)
    if not path:
        raise NotFound(f"kein Inventar-Snapshot für {slug}")
    con = ctx.lake.con()
    try:
        lots = _rows(con.execute(f"SELECT * EXCLUDE (store) FROM read_parquet('{_q(path)}') ORDER BY lot_id"))
    finally:
        con.close()
    return {"store": slug, "synced_at": ctx.state.get(f"shop:synced:{slug}"), "snapshot": day, "lots": lots}


def shop_orders(ctx: Context, q: dict[str, str]) -> dict[str, Any]:
    """Bestellungen mit Positionen. `since` (Unix-Sekunden) liefert nur, was sich seither
    geändert hat (neu, Status, Positionen); `now` der Antwort ist der nächste `since`."""
    slug = _store(ctx, q)
    since = float(q.get("since") or 0)
    now = time.time()
    day = ctx.lake.latest("shop/orders")
    head = _file(ctx, "shop/orders", day, slug)
    if not head:
        raise NotFound(f"kein Bestell-Snapshot für {slug}")
    changed = ctx.state.orders_changed(slug, since)
    if since and not changed:
        return {"store": slug, "now": now, "synced_at": ctx.state.get(f"shop:synced:{slug}"), "orders": []}
    items = _file(ctx, "shop/order_items", day, slug)
    con = ctx.lake.con()
    try:
        flt = f"WHERE order_id IN ({','.join(str(int(i)) for i in sorted(changed))})" if since else ""
        orders = _rows(con.execute(f"SELECT * EXCLUDE (store) FROM read_parquet('{_q(head)}') {flt} ORDER BY order_id"))
        lines: dict[int, list[dict[str, Any]]] = {}
        if items:
            for r in _rows(con.execute(f"SELECT * EXCLUDE (store, order_date) FROM read_parquet('{_q(items)}') {flt} ORDER BY order_id, lot_id")):
                lines.setdefault(r.pop("order_id"), []).append(r)
    finally:
        con.close()
    for o in orders:
        o["changed_at"] = changed.get(o["order_id"])
        o["items"] = lines.get(o["order_id"], [])
    return {"store": slug, "now": now, "synced_at": ctx.state.get(f"shop:synced:{slug}"), "orders": orders}


ROUTES = {
    "/api/catalog/item": catalog_item,
    "/api/catalog/colors": catalog_colors,
    "/api/catalog/categories": catalog_categories,
    "/api/catalog/search": catalog_search,
    "/api/catalog/subsets": catalog_subsets,
    "/api/market/item": market_item,
    "/api/sales/item": sales_item,
    "/api/shop/inventory": shop_inventory,
    "/api/shop/orders": shop_orders,
}


def handle(ctx: Context, path: str, q: dict[str, str]) -> tuple[int, dict[str, Any]] | None:
    fn = ROUTES.get(path)
    if fn is None:
        return None
    try:
        return 200, fn(ctx, q)
    except BadRequest as exc:
        return 400, {"error": str(exc)}
    except NotFound as exc:
        return 404, {"error": str(exc)}
    except Quota as exc:
        return 429, {"error": str(exc)}

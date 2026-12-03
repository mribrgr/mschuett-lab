"""Eigene Shops: Inventar und Bestellungen.

Normalweg sind die XML-Exporte der Web-Session: kein API-Kontingent, und nur sie liefern
DATELASTSOLD, Einstandspreise der Positionen und das Käuferland. Inventar ist ein voller
Tages-Snapshot. Bestellungen werden einmal komplett geholt (jahresweise) und danach täglich
nur das jüngste Fenster, das in den Vortagsstand gemischt wird.

Rückfallweg ist die Store API, wenn das Web-Token fehlt oder abgelaufen ist (30 Tage, nur im
Browser erneuerbar): ein Call fürs Inventar, zwei für die Bestellliste, einer je NEUER
Bestellung für deren Positionen. So steht der Dienst bei einem vergessenen Token nicht still.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import time
from contextlib import contextmanager
from datetime import date, timedelta
from typing import Any, Iterator

from bricklink_mcp.config import Store
import requests
from bricklink_mcp.exports import parse_inventory, parse_orders, us_date
from bricklink_mcp.store import BrickLinkError, StoreApi
from bricklink_mcp.web import TokenExpired, WebSession, WebSessionError

from .context import Context
from .priceguide import FROM_API, _Budget
from .state import Quota

log = logging.getLogger("bricklink-data.shops")

INVENTORY = {
    "store": "VARCHAR",
    "lot_id": "BIGINT",
    "item_type": "VARCHAR",
    "item_no": "VARCHAR",
    "color_id": "INTEGER",
    "condition": "VARCHAR",
    "qty": "INTEGER",
    "price": "DOUBLE",
    "my_cost": "DOUBLE",
    "category_id": "INTEGER",
    "description": "VARCHAR",
    "remarks": "VARCHAR",
    "date_added": "DATE",
    "date_last_sold": "DATE",
    "stockroom": "VARCHAR",
    "retain": "VARCHAR",
    "weight": "DOUBLE",
}

ORDERS = {
    "store": "VARCHAR",
    "order_id": "BIGINT",
    "order_date": "DATE",
    "status": "VARCHAR",
    "status_changed": "DATE",
    # Käufername nur als Hash: reicht für „Stammkunde ja/nein", ohne Personendaten im Lake.
    "buyer_hash": "VARCHAR",
    "location": "VARCHAR",
    "currency": "VARCHAR",
    "lots": "INTEGER",
    "items": "INTEGER",
    "subtotal": "DOUBLE",
    "shipping": "DOUBLE",
    "insurance": "DOUBLE",
    "add_charges": "DOUBLE",
    "credits": "DOUBLE",
    "sales_tax": "DOUBLE",
    "vat": "DOUBLE",
    "grand_total": "DOUBLE",
    "payment_type": "VARCHAR",
}

ORDER_ITEMS = {
    "store": "VARCHAR",
    "order_id": "BIGINT",
    "order_date": "DATE",
    "lot_id": "BIGINT",
    "item_type": "VARCHAR",
    "item_no": "VARCHAR",
    "color_id": "INTEGER",
    "condition": "VARCHAR",
    "qty": "INTEGER",
    "price": "DOUBLE",
    "my_cost": "DOUBLE",
    "weight": "DOUBLE",
    "category_id": "INTEGER",
    "description": "VARCHAR",
}


def _f(value: Any) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _i(value: Any) -> int | None:
    number = _f(value)
    return int(number) if number is not None else None


def _t(value: Any) -> str | None:
    text = " ".join(str(value or "").split())
    return text or None


def _iso(value: Any) -> str | None:
    text = str(value or "")
    return text if len(text) == 10 and text[4] == "-" else None


def _export_day(raw: Any) -> str | None:
    """Datum aus dem Web-Export: DATEADDED ist `M/D/YYYY`, DATELASTSOLD `M/D/YYYY h:mm:ss AM`
    (2026-11-29 gesehen) — nur der Datumsteil zählt."""
    text = str(raw or "").strip().split(" ")[0]
    return _iso(us_date(text)) if text else None


def _open_web(ctx: Context, store: Store) -> tuple[WebSession | None, str]:
    """Web-Session des Shops oder (None, Grund), wenn nur der API-Weg bleibt."""
    if not store.has_web:
        return None, "kein Web-Token hinterlegt"
    web = WebSession(
        ctx.settings.bl,
        client_token=store.web_token,
        context=f"Shop {store.label}",
        secret_hint=f"bricklink-api-{store.slug}.age",
    )
    try:
        web.login()
    except (WebSessionError, requests.RequestException) as exc:
        return None, f"Web-Token ungültig oder abgelaufen ({exc})"[:200]
    try:
        # Ein Web-Token gehört zu einem KONTO: ohne diese Prüfung landeten bei vertauschten
        # Tokens die Daten von Shop A unter dem Namen von Shop B. Ein falsches Konto ist ein
        # Konfigurationsfehler und bricht ab — dafür gibt es keinen Rückfall.
        web.verify_account(store.username)
    except TokenExpired:
        return None, "Web-Token abgelaufen"
    return web, ""


def _inventory(ctx: Context, store: Store, web: WebSession, day: str, archive: bool = True) -> int:
    raw = web.inventory_xml()
    if archive:
        ctx.lake.archive_raw(day, f"shop-{store.slug}-inventory.xml", raw)
    rows = []
    for lot in parse_inventory(raw):
        stockroom = (lot.get("stockroom") or "N").upper()
        rows.append(
            (
                store.slug,
                _i(lot.get("lotid")),
                (lot.get("itemtype") or "")[:1].upper() or None,
                lot.get("itemid"),
                _i(lot.get("color")) or 0,
                (lot.get("condition") or "")[:1].upper() or None,
                _i(lot.get("qty")) or 0,
                _f(lot.get("price")),
                _f(lot.get("mycost")),
                _i(lot.get("category")),
                _t(lot.get("description")),
                _t(lot.get("remarks")),
                _export_day(lot.get("dateadded")),
                _export_day(lot.get("datelastsold")),
                (lot.get("stockroomid") or "A") if stockroom == "Y" else None,
                "Y" if (lot.get("retain") or "N").upper() == "Y" else "N",
                _f(lot.get("itemweight")),
            )
        )
    return ctx.lake.write("shop/inventory", day, INVENTORY, rows, part=store.slug)


def _order_rows(store: Store, orders: list[dict[str, Any]]) -> tuple[list[tuple], list[tuple]]:
    head: list[tuple] = []
    items: list[tuple] = []
    for o in orders:
        order_id = _i(o.get("orderid"))
        if order_id is None:
            continue
        order_date = _iso(o.get("order_date"))
        buyer = (o.get("buyer") or "").strip().casefold()
        head.append(
            (
                store.slug,
                order_id,
                order_date,
                _t(o.get("orderstatus")),
                _iso(o.get("status_changed")),
                hashlib.sha256(buyer.encode()).hexdigest()[:16] if buyer else None,
                _t(o.get("location")),
                o.get("basecurrencycode"),
                _i(o.get("orderlots")) or o.get("lots"),
                _i(o.get("orderitems")) or o.get("items_total"),
                _f(o.get("ordertotal")),
                _f(o.get("ordershipping")),
                _f(o.get("orderinsurance")),
                (_f(o.get("orderaddchrg1")) or 0) + (_f(o.get("orderaddchrg2")) or 0),
                (_f(o.get("ordercredit")) or 0) + (_f(o.get("ordercreditcoupon")) or 0),
                _f(o.get("ordersalestax")),
                _f(o.get("ordervat")),
                _f(o.get("basegrandtotal")),
                _t(o.get("paymenttype")),
            )
        )
        for it in o.get("items") or []:
            items.append(
                (
                    store.slug,
                    order_id,
                    order_date,
                    _i(it.get("lotid")),
                    (it.get("itemtype") or "")[:1].upper() or None,
                    it.get("itemid"),
                    _i(it.get("color")) or 0,
                    (it.get("condition") or "")[:1].upper() or None,
                    _i(it.get("qty")) or 0,
                    _f(it.get("price")),
                    _f(it.get("mycost")),
                    _f(it.get("weight")),
                    _i(it.get("category")),
                    _t(it.get("description")),
                )
            )
    return head, items


def _orders(ctx: Context, store: Store, web: WebSession, day: str, archive: bool = True) -> dict[str, Any]:
    today = date.fromisoformat(day)
    pointer = f"snapshot:shop/orders:{store.slug}"
    previous = ctx.state.get(pointer)

    if previous:
        ranges = [(today - timedelta(days=ctx.settings.orders_refresh_days), today)]
    else:
        ranges = [
            (date(year, 1, 1), min(date(year, 12, 31), today))
            for year in range(ctx.settings.orders_start_year, today.year + 1)
        ]

    fresh: list[dict[str, Any]] = []
    for start, end in ranges:
        raw = web.orders_xml("received", start, end)
        if raw.strip() and archive:
            ctx.lake.archive_raw(day, f"shop-{store.slug}-orders-{start}_{end}.xml", raw)
        fresh.extend(parse_orders(raw))
    head, items = _order_rows(store, fresh)
    overlay = _api_overlay(ctx, store, day, head, items, previous) if store.usable and ctx.settings.shop_api_overlay else {}

    # Auch bei previous == day: ein zweiter Lauf am selben Tag liest erst den eigenen Stand
    # und überschreibt ihn dann, sonst gingen die Bestellungen außerhalb des Fensters verloren.
    kept_head, kept_items = _merge_previous(ctx, store, previous, head, items) if previous else (0, 0)

    n_orders = ctx.lake.write("shop/orders", day, ORDERS, head, part=store.slug)
    n_items = ctx.lake.write("shop/order_items", day, ORDER_ITEMS, items, part=store.slug)
    ctx.state.set(pointer, day)
    changed = _track(ctx, store, head, items)
    return {
        "orders": n_orders,
        "order_items": n_items,
        "changed_orders": changed,
        **overlay,
        "fetched_orders": len(fresh),
        "kept_orders": kept_head,
        "kept_items": kept_items,
        "backfill": not previous,
    }


def _merge_previous(ctx: Context, store: Store, previous: str, head: list[tuple], items: list[tuple]) -> tuple[int, int]:
    """Hängt aus dem Vortagsstand an, was heute nicht neu geholt wurde."""
    fresh_heads = {row[1] for row in head}
    fresh_items = {row[1] for row in items}
    kept = [0, 0]
    con = ctx.lake.con()
    try:
        for index, (dataset, target, fresh) in enumerate(
            (("shop/orders", head, fresh_heads), ("shop/order_items", items, fresh_items))
        ):
            path = ctx.lake.glob(dataset, previous).replace("*.parquet", f"{store.slug}.parquet")
            try:
                old = con.execute(f"SELECT * FROM read_parquet('{path}', hive_partitioning=false)").fetchall()
            except Exception:  # noqa: BLE001 - Vortag ohne Datei (Shop hatte nie Bestellungen)
                old = []
            keep = [tuple(str(v) if isinstance(v, date) else v for v in row) for row in old if row[1] not in fresh]
            target.extend(keep)
            kept[index] = len(keep)
    finally:
        con.close()
    return kept[0], kept[1]


def _day(value: Any) -> str | None:
    return _iso(str(value or "")[:10])


def _api_head(store: Store, order_id: int, o: dict[str, Any]) -> tuple:
    cost = o.get("cost") or {}
    status = str(o.get("status") or "").upper()
    buyer = str(o.get("buyer_name") or "").strip().casefold()
    return (
        store.slug,
        order_id,
        _day(o.get("date_ordered")),
        status.title() or None,
        _day(o.get("date_status_changed")),
        hashlib.sha256(buyer.encode()).hexdigest()[:16] if buyer else None,
        None,  # Käuferland steht nur im Web-Export bzw. im Bestelldetail
        cost.get("currency_code"),
        _i(o.get("unique_count")),
        _i(o.get("total_count")),
        _f(cost.get("subtotal")),
        _f(cost.get("shipping")),
        _f(cost.get("insurance")),
        (_f(cost.get("etc1")) or 0) + (_f(cost.get("etc2")) or 0),
        (_f(cost.get("credit")) or 0) + (_f(cost.get("coupon")) or 0),
        _f(cost.get("salesTax")),
        _f(cost.get("vat_amount")),
        _f(cost.get("grand_total")),
        _t((o.get("payment") or {}).get("method")),
    )


def _api_items(store: Store, order_id: int, order_date: str | None, batches: Any) -> Iterator[tuple]:
    for batch in batches or []:
        for it in batch:
            item = it.get("item") or {}
            yield (
                store.slug,
                order_id,
                order_date,
                _i(it.get("inventory_id")),
                FROM_API.get(str(item.get("type") or "").upper()),
                item.get("no"),
                _i(it.get("color_id")) or 0,
                str(it.get("new_or_used") or "")[:1].upper() or None,
                _i(it.get("quantity")) or 0,
                _f(it.get("unit_price_final")) or _f(it.get("unit_price")),
                None,  # Einstandspreis der Position gibt es nur im Web-Export
                _f(it.get("weight")),
                _i(item.get("category_id")),
                _t(item.get("name")),
            )


def _known_items(ctx: Context, store: Store, previous: str | None) -> set[int]:
    if not previous:
        return set()
    con = ctx.lake.con()
    try:
        path = ctx.lake.glob("shop/order_items", previous).replace("*.parquet", f"{store.slug}.parquet")
        return {r[0] for r in con.execute(f"SELECT DISTINCT order_id FROM read_parquet('{path}', hive_partitioning=false)").fetchall()}
    except Exception:  # noqa: BLE001 - noch keine Positionen abgelegt
        return set()
    finally:
        con.close()


def _api_overlay(ctx: Context, store: Store, day: str, head: list[tuple], items: list[tuple], previous: str | None) -> dict[str, Any]:
    """Store-API-Bestellliste über den Web-Export legen: aktueller Status (auch PURGED) und
    Bestellungen, die der Export nicht enthält. Ein Call je Abgleich für die offenen
    Bestellungen, die abgelegten einmal am Tag; Positionen nur für unbekannte Bestellungen."""
    api = StoreApi(ctx.settings.bl, _Budget(ctx), store)
    filed_key = f"shop:filed:{store.slug}"
    lists = [False] + ([True] if ctx.state.get(filed_key) != day else [])
    by_id = {row[1]: i for i, row in enumerate(head)}
    have_items = {row[1] for row in items} | _known_items(ctx, store, previous)
    stats = {"api_orders": 0, "api_only_orders": 0, "api_items_fetched": 0}
    try:
        for filed in lists:
            for o in api.orders(direction="in", filed=filed):
                oid = _i(o.get("order_id"))
                if oid is None:
                    continue
                stats["api_orders"] += 1
                api_row = _api_head(store, oid, o)
                if oid in by_id:
                    # Offene Bestellungen: Status ist live (jeder Abgleich holt diese Liste). Bei
                    # abgelegten bleibt der Export maßgeblich, sonst wechselte der Status zwischen
                    # Abgleichen mit und ohne Liste der abgelegten hin und her.
                    if not filed:
                        row = list(head[by_id[oid]])
                        row[3], row[4] = api_row[3] or row[3], api_row[4] or row[4]
                        head[by_id[oid]] = tuple(row)
                    continue
                stats["api_only_orders"] += 1
                by_id[oid] = len(head)
                head.append(api_row)
                if oid in have_items or str(o.get("status") or "").upper() == "PURGED":
                    continue
                items.extend(_api_items(store, oid, api_row[2], api.order_items(oid)))
                have_items.add(oid)
                stats["api_items_fetched"] += 1
            if filed:
                ctx.state.set(filed_key, day)
    except Quota:
        stats["api_quota"] = True  # der Web-Export allein ist trotzdem gültig
    except (BrickLinkError, requests.RequestException) as exc:
        stats["api_error"] = str(exc)[:200]
    return stats


def _track(ctx: Context, store: Store, head: list[tuple], items: list[tuple]) -> int:
    lines: dict[int, list[tuple]] = {}
    for row in items:
        lines.setdefault(row[1], []).append(row[3:])
    def canon(values: Any) -> list[Any]:
        # Frisch gebaute und aus dem Vortags-Parquet übernommene Zeilen müssen gleich aussehen
        # (0 vs. 0.0, date vs. str), sonst gälte jede übernommene Bestellung als geändert.
        return [
            None if v is None else round(float(v), 4) if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v)
            for v in values
        ]

    digests = {
        row[1]: hashlib.sha1(
            json.dumps([canon(row[2:]), sorted((canon(x) for x in lines.get(row[1], [])), key=repr)]).encode()
        ).hexdigest()
        for row in head
    }
    return ctx.state.track_orders(store.slug, digests)


@contextmanager
def shop_lock(ctx: Context) -> Iterator[None]:
    """Täglicher Lauf und 30-Minuten-Abgleich schreiben dieselben Dateien: nacheinander."""
    with open(os.path.join(ctx.settings.data_dir, "shops.lock"), "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _api_inventory(ctx: Context, store: Store, api: StoreApi, day: str) -> int:
    rows = []
    for lot in api.inventories():
        item = lot.get("item") or {}
        rows.append(
            (
                store.slug,
                _i(lot.get("inventory_id")),
                FROM_API.get(str(item.get("type") or "").upper()),
                item.get("no"),
                _i(lot.get("color_id")) or 0,
                str(lot.get("new_or_used") or "")[:1].upper() or None,
                _i(lot.get("quantity")) or 0,
                _f(lot.get("unit_price")),
                _f(lot.get("my_cost")),
                _i(item.get("category_id")),
                _t(item.get("name")),
                _t(lot.get("remarks")),
                _day(lot.get("date_created")),
                None,  # DATELASTSOLD gibt es nur im Web-Export
                (lot.get("stock_room_id") or "A") if lot.get("is_stock_room") else None,
                "Y" if lot.get("is_retain") else "N",
                None,
            )
        )
    return ctx.lake.write("shop/inventory", day, INVENTORY, rows, part=store.slug)


def _api_orders(ctx: Context, store: Store, api: StoreApi, day: str) -> dict[str, Any]:
    pointer = f"snapshot:shop/orders:{store.slug}"
    previous = ctx.state.get(pointer)
    known: set[int] = set()
    if previous:
        con = ctx.lake.con()
        try:
            path = ctx.lake.glob("shop/order_items", previous).replace("*.parquet", f"{store.slug}.parquet")
            known = {r[0] for r in con.execute(f"SELECT DISTINCT order_id FROM read_parquet('{path}', hive_partitioning=false)").fetchall()}
        except Exception:  # noqa: BLE001 - noch keine Positionen abgelegt
            known = set()
        finally:
            con.close()

    head: list[tuple] = []
    items: list[tuple] = []
    fetched = pending = failed = 0
    budget_left = True
    for filed in (False, True):
        for o in api.orders(direction="in", filed=filed):
            order_id = _i(o.get("order_id"))
            if order_id is None:
                continue
            status = str(o.get("status") or "").upper()
            order_date = _day(o.get("date_ordered"))
            head.append(_api_head(store, order_id, o))
            # Positionen einmal je Bestellung; gelöschte (PURGED) haben keine mehr.
            if order_id in known or status == "PURGED":
                continue
            if not budget_left:
                pending += 1
                continue
            try:
                batches = api.order_items(order_id)
            except Quota:
                budget_left = False
                pending += 1
                continue
            except (BrickLinkError, requests.RequestException) as exc:
                log.warning("Positionen für Bestellung %s nicht ladbar: %s", order_id, exc)
                failed += 1
                continue
            fetched += 1
            items.extend(_api_items(store, order_id, order_date, batches))

    kept_head, kept_items = _merge_previous(ctx, store, previous, head, items) if previous else (0, 0)
    n_orders = ctx.lake.write("shop/orders", day, ORDERS, head, part=store.slug)
    n_items = ctx.lake.write("shop/order_items", day, ORDER_ITEMS, items, part=store.slug)
    ctx.state.set(pointer, day)
    changed = _track(ctx, store, head, items)
    return {
        "orders": n_orders,
        "order_items": n_items,
        "changed_orders": changed,
        "items_fetched_for_orders": fetched,
        "items_pending_orders": pending,
        "items_failed_orders": failed,
        "kept_orders": kept_head,
        "kept_items": kept_items,
    }


def run(ctx: Context, day: str, archive: bool = True) -> dict[str, Any]:
    with shop_lock(ctx):
        return _run(ctx, day, archive)


def _run(ctx: Context, day: str, archive: bool) -> dict[str, Any]:
    out: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for store in ctx.settings.bl.stores:
        try:
            web, why = _open_web(ctx, store)
            if web:
                out[store.slug] = {
                    "source": "web",
                    "inventory_lots": _inventory(ctx, store, web, day, archive),
                    **_orders(ctx, store, web, day, archive),
                }
            elif store.usable:
                api = StoreApi(ctx.settings.bl, _Budget(ctx), store)
                out[store.slug] = {
                    "source": "api",
                    "web_error": why,
                    "inventory_lots": _api_inventory(ctx, store, api, day),
                    **_api_orders(ctx, store, api, day),
                }
            else:
                errors[store.slug] = f"{why}; auch keine API-Credentials"
        except Exception as exc:  # noqa: BLE001 - ein Shop darf den anderen nicht mitreißen
            log.exception("Shop %s fehlgeschlagen", store.slug)
            errors[store.slug] = f"{type(exc).__name__}: {exc}"
        else:
            ctx.state.set(f"shop:synced:{store.slug}", time.time())
    if errors:
        raise RuntimeError(f"Shops fehlgeschlagen: {errors} (ok: {sorted(out)})")
    ctx.state.set("snapshot:shop", day)
    return out

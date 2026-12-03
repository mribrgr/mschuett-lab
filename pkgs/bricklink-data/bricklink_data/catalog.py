"""Katalog-Snapshot: Item-Typen, Kategorien, Farben, alle Items, Part-Color-Codes.

Quelle ist catalogDownload.asp über die Web-Session (derselbe Weg wie bricklink-mcp und
BrickStore). Zehn Downloads pro Tag, mit Pause dazwischen.
"""

from __future__ import annotations

import logging
import os
import shutil
import time
from typing import Any, Iterator

import requests
from bricklink_mcp.catalog import _items
from bricklink_mcp.store import StoreApi
from bricklink_mcp.web import WebSession, WebSessionError

from .context import Context

log = logging.getLogger("bricklink-data.catalog")

# `U` (Unsorted Lot) hat keinen Katalog-Export: HTTP 500 auch nach allen Retries.
SKIP_TYPES = {"U"}

ITEMS = {
    "item_type": "VARCHAR",
    "item_no": "VARCHAR",
    "name": "VARCHAR",
    "category_id": "INTEGER",
    "year": "INTEGER",
    "weight": "DOUBLE",
    "dim_x": "DOUBLE",
    "dim_y": "DOUBLE",
    "dim_z": "DOUBLE",
    "alt_ids": "VARCHAR",
    "image_color": "INTEGER",
}


def _int(value: str | None) -> int | None:
    value = (value or "").strip()
    return int(value) if value.lstrip("-").isdigit() else None


def _float(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def _text(value: str | None) -> str:
    return " ".join((value or "").split())


def _item_rows(type_id: str, raw: bytes) -> Iterator[tuple]:
    for r in _items(raw):
        if not r.get("ITEMID"):
            continue
        yield (
            type_id,
            r["ITEMID"],
            _text(r.get("ITEMNAME")),
            _int(r.get("CATEGORY")),
            _int(r.get("ITEMYEAR")),
            _float(r.get("ITEMWEIGHT")),
            _float(r.get("ITEMDIMX")),
            _float(r.get("ITEMDIMY")),
            _float(r.get("ITEMDIMZ")),
            r.get("ALTITEMIDS") or None,
            _int(r.get("IMAGECOLOR")),
        )


def _lookups_via_api(ctx: Context, day: str) -> dict[str, int]:
    """Farben und Kategorien über die Store API (zwei Calls): das Einzige vom Katalog, was
    es ohne Web-Token gibt. Reicht, damit Auswertungen Farbnamen statt Nummern zeigen."""
    from .priceguide import _Budget

    store = next((s for s in ctx.settings.bl.stores if s.usable), None)
    if store is None:
        return {}
    api = StoreApi(ctx.settings.bl, _Budget(ctx), store)
    return {
        "colors": ctx.lake.write(
            "catalog/colors",
            day,
            {"color_id": "INTEGER", "name": "VARCHAR", "rgb": "VARCHAR", "type": "VARCHAR"},
            (
                (int(c["color_id"]), _text(c.get("color_name")), c.get("color_code") or None, c.get("color_type") or None)
                for c in api._get("/colors") or []
                if str(c.get("color_id", "")).isdigit()
            ),
        ),
        "categories": ctx.lake.write(
            "catalog/categories",
            day,
            {"category_id": "INTEGER", "name": "VARCHAR"},
            (
                (int(c["category_id"]), _text(c.get("category_name")))
                for c in api._get("/categories") or []
                if str(c.get("category_id", "")).isdigit()
            ),
        ),
    }


def run(ctx: Context, day: str) -> dict[str, Any]:
    web = WebSession(ctx.settings.bl)
    lake = ctx.lake
    try:
        web.login()
    except (WebSessionError, requests.RequestException) as exc:
        try:
            got = _lookups_via_api(ctx, day)
        except Exception as inner:  # noqa: BLE001 - der eigentliche Befund bleibt das Token
            got = {"fehler": f"{type(inner).__name__}: {inner}"[:120]}
        raise RuntimeError(
            f"Web-Token ungültig oder abgelaufen — der Katalog ist ohne es nicht abrufbar ({exc}). "
            f"Nur Farben und Kategorien über die Store API: {got}"
        ) from exc

    def fetch(name: str, getter) -> bytes:
        raw = getter()
        lake.archive_raw(day, f"catalog-{name}.xml", raw)
        time.sleep(ctx.settings.catalog_pause)
        return raw

    types = [
        (r["ITEMTYPE"][:1].upper(), _text(r.get("ITEMTYPENAME")) or r["ITEMTYPE"])
        for r in _items(fetch("types", lambda: web.catalog_view(1)))
        if r.get("ITEMTYPE")
    ]
    counts = {
        "item_types": lake.write(
            "catalog/item_types", day, {"item_type": "VARCHAR", "name": "VARCHAR"}, types
        ),
        "categories": lake.write(
            "catalog/categories",
            day,
            {"category_id": "INTEGER", "name": "VARCHAR"},
            (
                (int(r["CATEGORY"]), _text(r.get("CATEGORYNAME")))
                for r in _items(fetch("categories", lambda: web.catalog_view(2)))
                if (r.get("CATEGORY") or "").isdigit()
            ),
        ),
    }

    colors = [
        (int(r["COLOR"]), _text(r.get("COLORNAME")), r.get("COLORRGB") or None, r.get("COLORTYPE") or None)
        for r in _items(fetch("colors", lambda: web.catalog_view(3)))
        if (r.get("COLOR") or "").isdigit()
    ]
    counts["colors"] = lake.write(
        "catalog/colors",
        day,
        {"color_id": "INTEGER", "name": "VARCHAR", "rgb": "VARCHAR", "type": "VARCHAR"},
        colors,
    )

    # Der Code-Export nennt die Farbe beim NAMEN, nicht bei der ID.
    color_ids = {name.casefold(): cid for cid, name, _rgb, _typ in colors}
    unknown_colors: set[str] = set()

    def code_rows() -> Iterator[tuple]:
        for r in _items(fetch("part-colors", lambda: web.catalog_view(5))):
            color = color_ids.get(_text(r.get("COLOR")).casefold())
            if color is None:
                unknown_colors.add(_text(r.get("COLOR")))
                continue
            if r.get("ITEMID"):
                yield ((r.get("ITEMTYPE") or "P")[:1].upper(), r["ITEMID"], color, r.get("CODENAME") or None)

    counts["part_colors"] = lake.write(
        "catalog/part_colors",
        day,
        {"item_type": "VARCHAR", "item_no": "VARCHAR", "color_id": "INTEGER", "code": "VARCHAR"},
        code_rows(),
    )

    # Ein Typ, der heute scheitert, wird aus dem letzten vollständigen Snapshot übernommen:
    # ein Katalog ohne Sets wäre für jede Auswertung schlimmer als einer mit Sets von gestern.
    previous = ctx.state.get("snapshot:catalog")
    per_type: dict[str, int] = {}
    carried: dict[str, str] = {}
    failed: dict[str, str] = {}
    for type_id, _name in types:
        if type_id in SKIP_TYPES:
            continue
        try:
            raw = fetch(f"items-{type_id}", lambda t=type_id: web.catalog_items(t))
            per_type[type_id] = lake.write("catalog/items", day, ITEMS, _item_rows(type_id, raw), part=type_id)
        except Exception as exc:  # noqa: BLE001 - ein Typ darf den Lauf nicht kippen
            log.warning("Item-Typ %s nicht geladen: %s", type_id, exc)
            old = os.path.join(lake.dir("catalog/items", previous), f"{type_id}.parquet") if previous else ""
            if old and os.path.exists(old) and previous != day:
                os.makedirs(lake.dir("catalog/items", day), exist_ok=True)
                shutil.copyfile(old, os.path.join(lake.dir("catalog/items", day), f"{type_id}.parquet"))
                carried[type_id] = previous
            else:
                failed[type_id] = f"{type(exc).__name__}: {exc}"

    if not per_type:
        raise RuntimeError(f"Kein einziger Item-Typ konnte geladen werden: {failed or carried}")
    if failed:
        raise RuntimeError(f"Item-Typen ohne Daten und ohne Vortag: {failed}")

    ctx.state.set("snapshot:catalog", day)
    return {
        **counts,
        "items": sum(per_type.values()),
        "items_per_type": per_type,
        "carried_types": carried,
        "unknown_code_colors": sorted(unknown_colors)[:20],
    }

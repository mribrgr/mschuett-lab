"""Preis-Guide-Snapshot für das ganze Item-Farb-Universum.

Zwei Wege, pro Lauf genau einer:

  store_api   GET /items/{typ}/{nr}/price — ein Request pro Item-Farbe UND Block, im
              Tagesbudget der Shop-Keys (BrickLink: 5000/Tag, darüber wird der Key
              gesperrt). Reicht nicht für alles an einem Tag, deshalb Rotation: das eigene
              Sortiment alle paar Tage mit allen vier Blöcken, der Rest des Katalogs reihum
              mit den Verkaufsblöcken. Das ist der Normalweg.
  affiliate   POST …/affiliate/v1/price_guide_batch — 500 Item-Farben pro Request, alle vier
              Blöcke in einer Antwort; damit passte der ganze Katalog in einen Tag. Nur aktiv
              mit einem Key, den BrickLink UNS ausgestellt hat (BRICKLINK_AFFILIATE_APIKEY).
              Ein öffentliches Programm dafür gibt es nicht (Stand 2026-11-28, Anfrage über
              apisupport@bricklink.com); BrickStores Key ist dessen Credential und wird
              nicht benutzt.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from datetime import date, timedelta
from typing import Any, Callable, Iterator

import requests
from bricklink_mcp.store import BrickLinkError, StoreApi

from .context import Context
from .settings import BLOCKS
from .state import Quota

log = logging.getLogger("bricklink-data.priceguide")

Key = tuple[str, str, int]

API_TYPES = {
    "B": "BOOK",
    "C": "CATALOG",
    "G": "GEAR",
    "I": "INSTRUCTION",
    "M": "MINIFIG",
    "O": "ORIGINAL_BOX",
    "P": "PART",
    "S": "SET",
}
FROM_API = {v: k for k, v in API_TYPES.items()}

# Block → (guide_type, new_or_used) der Store API bzw. Schlüssel der Affiliate-Antwort.
STORE_PARAMS = {
    "inv_new": ("stock", "N"),
    "inv_used": ("stock", "U"),
    "ord_new": ("sold", "N"),
    "ord_used": ("sold", "U"),
}
AFFILIATE_KEYS = {
    "inv_new": "inventory_new",
    "inv_used": "inventory_used",
    "ord_new": "ordered_new",
    "ord_used": "ordered_used",
}
FIELDS = ("lots", "units", "min", "max", "avg", "qty_avg")
# Verkäufe pro Monat (nur Store API: dort hängt jede Antwort die Einzelverkäufe an).
MONTHLY = ("ord_new", "ord_used")

COLUMNS = {
    "item_type": "VARCHAR",
    "item_no": "VARCHAR",
    "color_id": "INTEGER",
    "source": "VARCHAR",
    "currency": "VARCHAR",
    "fetched_at": "BIGINT",
    **{
        f"{block}_{field}": "BIGINT" if field in ("lots", "units") else "DOUBLE"
        for block in BLOCKS
        for field in FIELDS
    },
    # JSON-Liste [{"month": "2026-10", "times": 3, "qty": 12, "revenue": 1.44}, …]
    **{f"{block}_monthly": "VARCHAR" for block in MONTHLY},
}


def _f(value: Any) -> float | None:
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def universe(ctx: Context) -> list[tuple[Key, int]]:
    """Alle Item-Farben mit Rang (0 = eigenes Sortiment, 1 = Rest des Katalogs).

    Teile: jede Farbe mit Part-Color-Code plus die Bildfarbe. Alles andere hat Farbe 0.
    Ohne Katalog-Snapshot (Web-Token abgelaufen) bleibt das eigene Sortiment.
    """
    parts: list[str] = []
    catalog_day = ctx.state.get("snapshot:catalog")
    if catalog_day:
        items = ctx.lake.glob("catalog/items", catalog_day)
        parts += [
            f"SELECT item_type, item_no, 0 AS color_id, 1 AS tier FROM read_parquet('{items}') WHERE item_type <> 'P'",
            f"SELECT 'P', item_no, image_color, 1 FROM read_parquet('{items}') WHERE item_type = 'P' AND image_color > 0",
        ]
        if catalog_day in ctx.lake.days("catalog/part_colors"):
            codes = ctx.lake.glob("catalog/part_colors", catalog_day)
            parts.append(f"SELECT 'P', item_no, color_id, 1 FROM read_parquet('{codes}') WHERE item_type = 'P'")
    shop_day = ctx.state.get("snapshot:shop")
    for dataset in ("shop/inventory", "shop/order_items"):
        if shop_day and shop_day in ctx.lake.days(dataset):
            parts.append(
                f"SELECT item_type, item_no, color_id, 0 AS tier FROM read_parquet('{ctx.lake.glob(dataset, shop_day)}') "
                "WHERE item_type IS NOT NULL AND item_no IS NOT NULL"
            )
    if not parts:
        raise RuntimeError("Weder Katalog- noch Shop-Snapshot — es gibt nichts, wofür ein Preis-Guide zu holen wäre.")
    con = ctx.lake.con()
    try:
        rows = con.execute(
            "SELECT item_type, item_no, coalesce(color_id, 0), min(tier) FROM (" + " UNION ALL ".join(parts) + ") "
            "WHERE item_type IN ('B','C','G','I','M','O','P','S') GROUP BY ALL"
        ).fetchall()
    finally:
        con.close()
    out = {(t, no, int(c)): tier for t, no, c, tier in rows}
    # Entdeckte Kombinationen (discover.py, Tageslauf): bleiben drin, solange sie im letzten
    # `combo_keep_days` Angebot oder Verkäufe hatten.
    since = (date.today() - timedelta(days=ctx.settings.combo_keep_days)).isoformat()
    for key in ctx.state.active_combos(since):
        out.setdefault(key, 1)
    return list(out.items())


def own_weights(ctx: Context) -> dict[Key, float]:
    """Gewicht je eigener Item-Farbe: verkaufte Stückzahl im eigenen Shop, bei Gleichstand der
    Lagerwert. Damit kommen die Teile zuerst dran, die im Shop tatsächlich laufen."""
    shop_day = ctx.state.get("snapshot:shop")
    parts = []
    for dataset, weight in (("shop/order_items", "qty * 1000.0"), ("shop/inventory", "qty * coalesce(price, 0)")):
        if shop_day and shop_day in ctx.lake.days(dataset):
            parts.append(
                f"SELECT item_type, item_no, color_id, {weight} AS w FROM read_parquet('{ctx.lake.glob(dataset, shop_day)}')"
            )
    if not parts:
        return {}
    con = ctx.lake.con()
    try:
        rows = con.execute(
            "SELECT item_type, item_no, coalesce(color_id, 0), sum(w) FROM (" + " UNION ALL ".join(parts) + ") "
            "WHERE item_type IS NOT NULL AND item_no IS NOT NULL GROUP BY ALL"
        ).fetchall()
    finally:
        con.close()
    return {(t, no, int(c)): float(w or 0) for t, no, c, w in rows}


def queue(ctx: Context, day: str, everything: list[tuple[Key, int]]) -> list[tuple[Key, int]]:
    """Reihenfolge für heute.

    Zuerst das eigene Sortiment, aber nur, was älter als `own_refresh_days` ist — sonst fräße
    es jeden Tag das ganze Budget und der Rest des Katalogs käme nie dran. Darin das am
    längsten nicht Gesehene zuerst, bei Gleichstand das im Shop Meistverkaufte. Danach alles
    Übrige, das am längsten nicht Gesehene zuerst. Was heute schon dran war, fällt raus: ein
    zweiter Lauf am selben Tag setzt fort.
    """
    seen = ctx.state.seen()
    stale = (date.fromisoformat(day) - timedelta(days=ctx.settings.own_refresh_days)).isoformat()
    # Nicht bepreisbare Kombinationen nur wöchentlich erneut versuchen.
    skip = ctx.state.unpriced((date.fromisoformat(day) - timedelta(days=7)).isoformat())
    weights = own_weights(ctx)
    own: list[tuple[str, float, Key]] = []
    rest: list[tuple[str, Key, int]] = []
    for key, tier in everything:
        last = seen.get(key, "")
        if last == day or key in skip:
            continue
        if tier == 0 and last <= stale:
            own.append((last, -weights.get(key, 0.0), key))
        else:
            rest.append((last, key, tier))
    own.sort()
    rest.sort()
    return [(key, 0) for _last, _weight, key in own] + [(key, tier) for _last, key, tier in rest]


def _row(key: Key, source: str, currency: str, blocks: dict[str, dict[str, Any]]) -> tuple:
    out: list[Any] = [key[0], key[1], key[2], source, currency, int(time.time())]
    for block in BLOCKS:
        data = blocks.get(block) or {}
        out.extend(data.get(field) for field in FIELDS)
    for block in MONTHLY:
        monthly = (blocks.get(block) or {}).get("monthly")
        out.append(json.dumps(monthly, separators=(",", ":")) if monthly else None)
    return tuple(out)


# ── Store API ───────────────────────────────────────────────────────────────


def background_caps(s: Any, reserve: int = 0) -> dict[str, int]:
    """Deckel für Hintergrund-Jobs: eigenes Budget (abzüglich `reserve` für spätere Jobs
    desselben Tages), Gesamtdeckel, und was für interaktive Calls frei bleibt."""
    return {"class_cap": max(0, s.api_budget - reserve), "total_cap": s.api_cap, "keep_free": s.interactive_reserve}


class _Budget:
    """Was StoreApi als Zustand erwartet, mit dem Budget DIESES Dienstes. Kein Cache: jeder
    Abruf landet ohnehin im Snapshot."""

    def __init__(self, ctx: Context) -> None:
        self._ctx = ctx

    def spend(self, store: str, n: int = 1) -> None:
        self._ctx.state.acquire(store, n, "background", **background_caps(self._ctx.settings))

    def cached(self, _key: str, _ttl: int) -> None:
        return None

    def store(self, _key: str, _value: Any) -> None:
        return None


def _monthly(details: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Verkäufe je Monat aus price_detail. `revenue` = Σ Menge × Preis (für den Qty-Avg),
    `unit_price_sum` = Σ Einzelpreis je Verkauf (für BrickLinks ungewichteten Avg pro Verkauf)."""
    months: dict[str, list[float]] = {}
    for sale in details or []:
        month = str(sale.get("date_ordered") or "")[:7]
        if len(month) != 7:
            continue
        qty = int(sale.get("quantity") or 0)
        price = _f(sale.get("unit_price")) or 0.0
        bucket = months.setdefault(month, [0, 0, 0.0, 0.0])
        bucket[0] += 1
        bucket[1] += qty
        bucket[2] += qty * price
        bucket[3] += price
    return [
        {"month": m, "times": int(v[0]), "qty": int(v[1]), "revenue": round(v[2], 4), "unit_price_sum": round(v[3], 4)}
        for m, v in sorted(months.items())
    ]


def _store_block(data: dict[str, Any]) -> dict[str, Any]:
    # Store API: unit_quantity = Anzahl Lots/Verkäufe, total_quantity = Stückzahl.
    return {
        "lots": int(data.get("unit_quantity") or 0),
        "units": int(data.get("total_quantity") or 0),
        "min": _f(data.get("min_price")),
        "max": _f(data.get("max_price")),
        "avg": _f(data.get("avg_price")),
        "qty_avg": _f(data.get("qty_avg_price")),
        "monthly": _monthly(data.get("price_detail") or []),
    }


class _Exhausted(Exception):
    pass


def _store_api(ctx: Context, todo: list[tuple[Key, int]], done: list[Key], stats: dict[str, Any]) -> Iterator[tuple]:
    s = ctx.settings
    apis = [StoreApi(s.bl, _Budget(ctx), store) for store in s.bl.stores if store.usable]
    if not apis:
        raise RuntimeError("Kein Shop mit API-Credentials — Preis-Guide nicht abrufbar.")
    turn = 0
    streak = 0
    # Items ohne jede Antwort, solange unklar ist, ob das Item kaputt ist oder der Zugang.
    unclear: list[Key] = []

    def block_for(key: Key, block: str) -> dict[str, Any] | None:
        nonlocal turn, streak
        guide, condition = STORE_PARAMS[block]
        while apis:
            api = apis[turn % len(apis)]
            try:
                data = api.price_guide(API_TYPES[key[0]], key[1], key[2], guide, condition, currency_code=s.currency)
            except Quota:
                stats.setdefault("exhausted", []).append(api.store.slug)
                apis.remove(api)
                continue
            except (BrickLinkError, requests.RequestException) as exc:
                stats["requests"] = stats.get("requests", 0) + 1
                stats["errors"] = stats.get("errors", 0) + 1
                stats["last_error"] = f"{key}: {exc}"[:300]
                turn += 1
                streak += 1
                return None
            stats["requests"] = stats.get("requests", 0) + 1
            turn += 1
            streak = 0
            return _store_block(data or {})
        raise _Exhausted

    for key, tier in todo:
        blocks: dict[str, dict[str, Any]] = {}
        try:
            # Eigenes Sortiment: alle vier Blöcke (Angebot zeigt die Konkurrenz). Rest: nur
            # die eingestellten, damit das Budget weiter reicht.
            for block in BLOCKS if tier == 0 else s.api_blocks:
                data = block_for(key, block)
                if data is not None:
                    blocks[block] = data
        except _Exhausted:
            break  # Budget mitten im Item aus: es gilt nicht als gesehen und kommt morgen dran
        # Viele Fehler in Folge sind kein kaputtes Item, sondern ein gesperrter Key oder
        # BrickLinks eigenes Limit. Weiterfeuern verbrennt nur Budget, und die Items dieser
        # Serie gelten NICHT als gesehen.
        if streak >= 20:
            stats["aborted"] = True
            return
        if blocks:
            done.append(key)
            yield _row(key, "store_api", s.currency, blocks)
        else:
            unclear.append(key)
        if streak == 0:
            # Einzelne Ablehnungen zwischen Erfolgen: das Item gilt als gesehen, sonst
            # blockiert es die Spitze der Warteschlange für immer.
            done.extend(unclear)
            unclear.clear()
        time.sleep(s.api_pause)
    done.extend(unclear)


# ── Affiliate-Batch ─────────────────────────────────────────────────────────


def _affiliate_block(obj: dict[str, Any]) -> dict[str, Any]:
    # Benennung wie BrickStore sie auswertet (priceguide.cpp): unit_quantity = Stückzahl,
    # total_quantity = Anzahl Lots; die Summenfelder teilen sich entsprechend.
    units = int(obj.get("unit_quantity") or 0)
    lots = int(obj.get("total_quantity") or 0)
    total = _f(obj.get("total_price")) or 0.0
    qty_total = _f(obj.get("total_qty_price")) or 0.0
    return {
        "lots": lots,
        "units": units,
        "min": _f(obj.get("min_price")),
        "max": _f(obj.get("max_price")),
        "avg": round(total / lots, 4) if lots else None,
        "qty_avg": round(qty_total / units, 4) if units else None,
    }


def _entry(key: Key) -> dict[str, Any]:
    t, no, c = key
    return {"color_id": c, "item": {"no": no, "type": API_TYPES[t]}}


def _batches(keys: list[Key], max_count: int, max_body: int) -> Iterator[list[Key]]:
    """Batches nach Body-Größe: BrickLinks nginx lehnt ab 1 MiB mit 413 ab, eine Zähl-Grenze
    gibt es nicht. Gemessen wird das serialisierte JSON, nicht geschätzt."""
    batch: list[Key] = []
    size = 2  # die eckigen Klammern
    for key in keys:
        n = len(json.dumps(_entry(key), separators=(",", ":"))) + 1
        if batch and (len(batch) >= max_count or size + n > max_body):
            yield batch
            batch, size = [], 2
        batch.append(key)
        size += n
    if batch:
        yield batch


class _Pacer:
    """Mindestabstand zwischen zwei Request-STARTS (Mauritius: höchstens ein großer Request pro
    5 s). Zählt ab Start, nicht ab Antwort. Eine Instanz pro Prozess, damit auch zwei Jobs
    hintereinander (Tageslauf, dann Entdeckung) den Abstand einhalten."""

    def __init__(self) -> None:
        self._next = 0.0
        self._lock = threading.Lock()

    def wait(self, gap: float) -> None:
        # Gesperrt: ein Sofortabruf aus dem HTTP-Thread (api.market_item) und der laufende Job
        # teilen sich den Abstand.
        with self._lock:
            delay = self._next - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self._next = time.monotonic() + gap


_PACER = _Pacer()


def key_hash(key: str) -> str:
    return "aff:" + hashlib.sha256(key.encode()).hexdigest()[:12]


def affiliate_stream(
    ctx: Context,
    batches: Iterator[list[Key]],
    stats: dict[str, Any],
    budget_left: Callable[[str], bool] | None = None,
) -> Iterator[tuple[list[Key], dict[str, Any]]]:
    """Gemeinsame Request-Schleife für alle Affiliate-Abrufe: rotiert die EIGENEN Keys, bucht
    jeden Request im gleitenden 24-h-Fenster je Key, hält 5 s Abstand, teilt bei 413. Liefert
    (Batch, Antwort) je erfolgreichem Request. `budget_left(hash)` darf einen Key vorzeitig
    ausschließen (Reserve für den nächsten Tageslauf)."""
    s = ctx.settings
    session = requests.Session()
    session.headers["User-Agent"] = s.bl.user_agent
    api_keys = list(s.affiliate_keys)
    stats["keys"] = len(api_keys)
    cap = s.affiliate_daily_requests
    max_body = s.affiliate_max_body
    pending: list[list[Key]] = []
    turn = 0
    failures = 0
    while True:
        if not pending:
            nxt = next(batches, None)
            if nxt is None:
                return
            pending.append(nxt)
        if not api_keys:
            return  # Rest bleibt für den nächsten Lauf
        batch = pending[0]
        slot = turn % len(api_keys)
        key = api_keys[slot]
        kh = key_hash(key)
        if budget_left is not None and not budget_left(kh):
            stats["reserved_keys"] = stats.get("reserved_keys", 0) + 1
            api_keys.pop(slot)
            continue
        if cap > 0:
            try:
                ctx.state.spend_window(kh, cap)
            except Quota:
                stats["capped_keys"] = stats.get("capped_keys", 0) + 1
                api_keys.pop(slot)
                continue
        body = json.dumps([_entry(k) for k in batch], separators=(",", ":")).encode()
        if len(body) > max_body and len(batch) > 1:
            half = len(batch) // 2
            pending[0:1] = [batch[:half], batch[half:]]
            continue
        _PACER.wait(s.affiliate_pause)
        try:
            resp = session.post(
                f"{s.affiliate_base}/price_guide_batch",
                params={"currency_code": s.currency, "precision": "4", "vat_type": "0", "api_key": key},
                data=body,
                headers={"Content-Type": "application/json"},
                timeout=300,
            )
            if resp.status_code == 413:
                # nginx lehnt den Body ab, bevor die App ihn sieht: halbieren, Grenze senken.
                stats["split_413"] = stats.get("split_413", 0) + 1
                max_body = max(64 * 1024, len(body) // 2)
                if len(batch) > 1:
                    half = len(batch) // 2
                    pending[0:1] = [batch[:half], batch[half:]]
                else:
                    pending.pop(0)
                continue
            payload = resp.json()
            meta = payload.get("meta") or {}
            if resp.status_code != 200 or meta.get("code") != 200:
                raise RuntimeError(f"HTTP {resp.status_code}, meta {meta}")
        except Exception as exc:  # noqa: BLE001
            text = str(exc)
            if any(c in text for c in ("HTTP 401", "HTTP 403", "HTTP 429", "'code': 401", "'code': 403", "'code': 429")):
                stats["exhausted_keys"] = stats.get("exhausted_keys", 0) + 1
                api_keys.pop(slot)
                log.warning("Affiliate-Key ausgeschöpft/abgelehnt, %s verbleiben: %s", len(api_keys), text[:160])
                continue
            failures += 1
            stats["errors"] = stats.get("errors", 0) + 1
            stats["last_error"] = f"{type(exc).__name__}: {exc}"[:300]
            log.warning("Affiliate-Batch (%s Einträge) fehlgeschlagen: %s", len(batch), exc)
            if failures >= 3:
                stats["aborted"] = True
                return
            continue
        failures = 0
        turn += 1
        pending.pop(0)
        stats["requests"] = stats.get("requests", 0) + 1
        stats["max_batch"] = max(stats.get("max_batch", 0), len(batch))
        yield batch, payload


def affiliate_rows(batch: list[Key], payload: dict[str, Any], currency: str) -> Iterator[tuple[Key, tuple, bool]]:
    """(Key, Snapshot-Zeile, aktiv) je Antwort-Eintrag. Aktiv = Angebot oder Verkäufe."""
    wanted = set(batch)
    for entry in payload.get("data") or []:
        item = entry.get("item") or {}
        k = (FROM_API.get(item.get("type"), ""), item.get("no"), int(entry.get("color_id") or 0))
        if k not in wanted:
            continue
        blocks = {b: _affiliate_block(entry.get(name) or {}) for b, name in AFFILIATE_KEYS.items()}
        yield k, _row(k, "affiliate", currency, blocks), any(v["units"] for v in blocks.values())


def _affiliate(ctx: Context, todo: list[tuple[Key, int]], done: list[Key], stats: dict[str, Any]) -> Iterator[tuple]:
    s = ctx.settings
    batches = _batches([key for key, _tier in todo], s.affiliate_batch, s.affiliate_max_body)
    day = date.today().isoformat()
    for batch, payload in affiliate_stream(ctx, batches, stats):
        active: list[Key] = []
        returned: set[Key] = set()
        for k, row, is_active in affiliate_rows(batch, payload, s.currency):
            done.append(k)
            returned.add(k)
            if is_active:
                active.append(k)
            yield row
        ctx.state.mark_active(active, day)
        # Was BrickLink trotz 200 OK weglässt, ist dort nicht bepreisbar (Katalog kennt es, die
        # Preisdatenbank nicht). Vermerken, damit es nicht täglich als „fehlt" auftaucht.
        missing = [k for k in batch if k not in returned]
        if missing:
            ctx.state.mark_unpriced(missing, day)
            stats["unpriced"] = stats.get("unpriced", 0) + len(missing)


def run(ctx: Context, day: str) -> dict[str, Any]:
    everything = universe(ctx)
    todo = queue(ctx, day, everything)
    backend = "affiliate" if ctx.settings.affiliate_keys else "store_api"
    done: list[Key] = []
    stats: dict[str, Any] = {
        "backend": backend,
        # Ohne Katalog ist das „Universum" nur das eigene Sortiment.
        "catalog": bool(ctx.state.get("snapshot:catalog")),
        "universe": len(everything),
        "own": sum(1 for _key, tier in everything if tier == 0),
        "queued": len(todo),
    }
    fetch = _affiliate if backend == "affiliate" else _store_api
    # Teil pro Lauf: ein zweiter Lauf am selben Tag ergänzt, statt zu überschreiben.
    part = f"{backend}-{time.time_ns()}"
    stats["rows"] = ctx.lake.write("priceguide", day, COLUMNS, fetch(ctx, todo, done, stats), part=part)
    ctx.state.mark_seen(done, day)
    if stats["rows"]:
        ctx.state.set("snapshot:priceguide", day)
    stats["fetched"] = len(done)
    stats["remaining"] = len(todo) - len(done)
    # Abdeckung gemessen am Bepreisbaren: was BrickLink nicht liefert, zählt nicht als Lücke.
    unpriced = len(ctx.state.unpriced((date.fromisoformat(day) - timedelta(days=7)).isoformat()) & set(k for k, _t in everything))
    stats["unpriced_known"] = unpriced
    stats["coverage"] = ctx.state.seen_counts(len(everything) - unpriced)
    ctx.state.set("priceguide:coverage", stats["coverage"])
    if stats.get("aborted"):
        raise RuntimeError(f"Preis-Guide-Abruf nach wiederholten Fehlern abgebrochen: {stats}")
    # Nichts abgerufen ist nur dann ein Fehler, wenn auch keine Antwort kam: Hat BrickLink die
    # angefragten Kombinationen bewusst weggelassen (nicht bepreisbar), lief alles richtig.
    if todo and not done and not stats.get("unpriced"):
        raise RuntimeError(f"Kein einziger Preis-Guide abgerufen: {stats}")
    return stats

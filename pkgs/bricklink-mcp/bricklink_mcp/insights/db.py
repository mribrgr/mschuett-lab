"""Insights-Datenbank: eigene Verkäufe, Lager und Marktdaten pro Teil.

Eine SQLite-Datei im PVC (`/data/insights/insights.db`), getrennt von `state.db`
(Kontingent/Cache) und `catalog.db` (wird beim Refresh komplett ersetzt).

Zwei Prozesse greifen zu: der MCP-Server (schreibt: Sync, Marktabruf, Scores) und die
Insights-API für die Browser-Erweiterung (liest, schreibt nur in `fetch_queue`). WAL +
busy_timeout reicht dafür; beide laufen im selben Pod auf demselben Volume.

⚠️ Datenschutz: Aus Bestellungen landen NUR Item, Menge, Preis, Datum und Status
hier — keine Käufernamen, Adressen oder E-Mails. Die braucht keine Auswertung, und
die API-ToU erlauben personenbezogene Daten anderer Mitglieder nur mit Erlaubnis.
"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from typing import Iterator

# Item-Typ-Kürzel (Export/URL) ↔ API-Name. Die DB speichert IMMER das Kürzel.
TYPE_TO_API = {
    "P": "PART",
    "S": "SET",
    "M": "MINIFIG",
    "B": "BOOK",
    "G": "GEAR",
    "C": "CATALOG",
    "I": "INSTRUCTION",
    "O": "ORIGINAL_BOX",
    "U": "UNSORTED_LOT",
}
API_TO_TYPE = {v: k for k, v in TYPE_TO_API.items()}

# Statuswerte, die als VERKAUF zählen. Nicht dabei: CANCELLED, NPB/NPX (Käufer zahlt
# nicht), NRS/NSS (nicht erhalten/versendet — Streitfall), OCR (Stornowunsch) und
# PURGED (BrickLink hat die Positionen gelöscht; die Kopfzeile allein ist kein
# auswertbarer Verkauf).
SALE_STATUSES = (
    "PENDING",
    "UPDATED",
    "PROCESSING",
    "READY",
    "PAID",
    "PACKED",
    "SHIPPED",
    "RECEIVED",
    "COMPLETED",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS orders (
    store       TEXT NOT NULL,
    order_id    TEXT NOT NULL,
    order_date  TEXT NOT NULL,          -- ISO-Datum (UTC)
    status      TEXT NOT NULL,
    lots        INTEGER,
    items       INTEGER,
    subtotal    REAL,                   -- Warenwert in Shop-Währung
    currency    TEXT,
    source      TEXT NOT NULL,          -- api | export
    items_state TEXT NOT NULL,          -- ok | missing | purged
    updated_at  INTEGER NOT NULL,
    PRIMARY KEY (store, order_id)
);
CREATE INDEX IF NOT EXISTS orders_by_date ON orders (store, order_date);

CREATE TABLE IF NOT EXISTS order_items (
    store      TEXT NOT NULL,
    order_id   TEXT NOT NULL,
    line       INTEGER NOT NULL,
    item_type  TEXT NOT NULL,
    item_no    TEXT NOT NULL,
    color_id   INTEGER NOT NULL,
    cond       TEXT NOT NULL,           -- N | U
    qty        INTEGER NOT NULL,
    unit_price REAL NOT NULL,           -- Shop-Währung, ohne Versand
    PRIMARY KEY (store, order_id, line)
);
CREATE INDEX IF NOT EXISTS order_items_by_item ON order_items (item_type, item_no, color_id, cond);

-- Aktueller Lagerstand (wird pro Sync komplett ersetzt).
CREATE TABLE IF NOT EXISTS inventory (
    store          TEXT NOT NULL,
    lot_id         TEXT NOT NULL,
    item_type      TEXT NOT NULL,
    item_no        TEXT NOT NULL,
    color_id       INTEGER NOT NULL,
    cond           TEXT NOT NULL,
    qty            INTEGER NOT NULL,
    price          REAL,
    date_added     TEXT,
    date_last_sold TEXT,                -- nur aus dem Web-Export
    stockroom      TEXT,                -- '' = im Verkauf, sonst A/B/C
    remarks        TEXT,                -- Lagerplatz-Bemerkung (Max' eigenes Ordnungssystem)
    PRIMARY KEY (store, lot_id)
);
CREATE INDEX IF NOT EXISTS inventory_by_item ON inventory (item_type, item_no, color_id, cond);

-- Tagesverlauf des Lagers pro Item (für „seit wann leer", Abverkaufsverlauf).
CREATE TABLE IF NOT EXISTS inventory_daily (
    store     TEXT NOT NULL,
    day       TEXT NOT NULL,
    item_type TEXT NOT NULL,
    item_no   TEXT NOT NULL,
    color_id  INTEGER NOT NULL,
    cond      TEXT NOT NULL,
    qty       INTEGER NOT NULL,
    lots      INTEGER NOT NULL,
    PRIMARY KEY (store, day, item_type, item_no, color_id, cond)
);

-- Markt (BrickLink-Preis-Guide), shop-unabhängig. sold = letzte 6 Monate,
-- stock = aktuell im Angebot. Preise in EUR ohne MwSt.
CREATE TABLE IF NOT EXISTS market (
    item_type     TEXT NOT NULL,
    item_no       TEXT NOT NULL,
    color_id      INTEGER NOT NULL,
    cond          TEXT NOT NULL,
    fetched_at    INTEGER NOT NULL,
    sold_times    INTEGER NOT NULL,     -- Anzahl Verkäufe (Transaktionen)
    sold_qty      INTEGER NOT NULL,     -- verkaufte Stück
    sold_qty_avg  REAL,                 -- stückgewichteter Ø-Preis
    sold_min      REAL,
    sold_max      REAL,
    sold_eu_times INTEGER,              -- Käufer in der EU (NULL = unbekannt, z.B. aus dem Feed)
    sold_de_times INTEGER,              -- Verkäufer in DE
    stock_lots    INTEGER,              -- NULL = Angebot nicht abgerufen (Feed holt es nur
    stock_qty     INTEGER,              --        fürs eigene Sortiment), NICHT 0
    stock_qty_avg REAL,
    stock_min     REAL,
    source        TEXT,                 -- ondemand | feed
    sold_avg      REAL,                 -- Ø pro VERKAUF (BrickLinks „Avg Price"), 6 Monate —
                                        -- DER Marktpreis für Vergleiche; sold_qty_avg ist „Qty Avg"
    sold_fx       TEXT,                 -- per_sale = je Verkauf zum Tageskurs umgerechnet (wie die
                                        -- BL-Webseite); spot = Summe zum heutigen Kurs (Affiliate,
                                        -- bei gefallenem Euro einige % zu hoch)
    PRIMARY KEY (item_type, item_no, color_id, cond)
);

CREATE TABLE IF NOT EXISTS market_monthly (
    item_type TEXT NOT NULL,
    item_no   TEXT NOT NULL,
    color_id  INTEGER NOT NULL,
    cond      TEXT NOT NULL,
    month     TEXT NOT NULL,            -- YYYY-MM
    times     INTEGER NOT NULL,
    qty       INTEGER NOT NULL,
    revenue   REAL NOT NULL,
    PRIMARY KEY (item_type, item_no, color_id, cond, month)
);

-- Warteschlange für Marktabrufe. priority: höher = früher.
CREATE TABLE IF NOT EXISTS fetch_queue (
    item_type    TEXT NOT NULL,
    item_no      TEXT NOT NULL,
    color_id     INTEGER NOT NULL,
    cond         TEXT NOT NULL,
    priority     INTEGER NOT NULL,
    requested_at INTEGER NOT NULL,
    reason       TEXT,
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_error   TEXT,
    PRIMARY KEY (item_type, item_no, color_id, cond)
);

-- Materialisierte Kennzahlen + Score pro Shop und Item/Farbe/Zustand.
CREATE TABLE IF NOT EXISTS item_stats (
    store          TEXT NOT NULL,
    item_type      TEXT NOT NULL,
    item_no        TEXT NOT NULL,
    color_id       INTEGER NOT NULL,
    cond           TEXT NOT NULL,
    qty_30         INTEGER NOT NULL DEFAULT 0,
    qty_90         INTEGER NOT NULL DEFAULT 0,
    qty_365        INTEGER NOT NULL DEFAULT 0,
    qty_all        INTEGER NOT NULL DEFAULT 0,
    orders_30      INTEGER NOT NULL DEFAULT 0,
    orders_90      INTEGER NOT NULL DEFAULT 0,
    orders_365     INTEGER NOT NULL DEFAULT 0,
    orders_all     INTEGER NOT NULL DEFAULT 0,
    revenue_365    REAL NOT NULL DEFAULT 0,
    revenue_all    REAL NOT NULL DEFAULT 0,
    avg_price_365  REAL,
    first_sold     TEXT,
    last_sold      TEXT,
    velocity       REAL NOT NULL DEFAULT 0,   -- zeitgewichtete Bestellzeilen
    stock_qty      INTEGER NOT NULL DEFAULT 0,
    stock_lots     INTEGER NOT NULL DEFAULT 0,
    stock_price    REAL,
    stock_since    TEXT,
    coverage_days  REAL,                      -- Lager / Tagesabsatz (365 Tage)
    own_score      REAL,
    market_score   REAL,
    score          REAL,
    score_basis    TEXT,                      -- both | own | market
    flags          TEXT,                      -- komma-getrennt
    computed_at    INTEGER NOT NULL,
    PRIMARY KEY (store, item_type, item_no, color_id, cond)
);
CREATE INDEX IF NOT EXISTS item_stats_score ON item_stats (store, score DESC);
CREATE INDEX IF NOT EXISTS item_stats_item ON item_stats (item_type, item_no);

CREATE TABLE IF NOT EXISTS sync_log (
    ts      INTEGER NOT NULL,
    store   TEXT NOT NULL,
    kind    TEXT NOT NULL,
    ok      INTEGER NOT NULL,
    detail  TEXT
);
"""


def default_path(data_dir: str) -> str:
    return os.path.join(data_dir, "insights", "insights.db")


def connect(path: str, readonly: bool = False) -> sqlite3.Connection:
    """Neue Verbindung. Pro Thread eine — sqlite3-Verbindungen sind nicht threadsicher."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    db = sqlite3.connect(path, timeout=30, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=30000")
    if not readonly:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(SCHEMA)
        _migrate(db)
        db.commit()
    db.execute("PRAGMA foreign_keys=OFF")
    return db


def _migrate(db: sqlite3.Connection) -> None:
    """Spalten nachziehen. ⚠️ CREATE TABLE IF NOT EXISTS migriert nichts, und die DB liegt im
    PVC und überlebt jeden Deploy (dieselbe Falle wie bei state.db/quota im August)."""
    cols = {r[1] for r in db.execute("PRAGMA table_info(market)")}
    if "sold_avg" not in cols:
        db.execute("ALTER TABLE market ADD COLUMN sold_avg REAL")
    if "sold_fx" not in cols:
        db.execute("ALTER TABLE market ADD COLUMN sold_fx TEXT")
    # Einmalig (2026-11-29): Affiliate-Zeilen (Preise in USD, als EUR markiert) hatten genauere
    # store_api-Zeilen überschrieben; deren Monatsdaten (EUR) sind noch da → Werte daraus neu.
    if not db.execute("SELECT 1 FROM meta WHERE key='repair_affiliate_overwrite_v1'").fetchone():
        db.execute(
            """UPDATE market SET
                 sold_times = (SELECT SUM(times) FROM market_monthly mm WHERE mm.item_type=market.item_type
                               AND mm.item_no=market.item_no AND mm.color_id=market.color_id AND mm.cond=market.cond),
                 sold_qty   = (SELECT SUM(qty) FROM market_monthly mm WHERE mm.item_type=market.item_type
                               AND mm.item_no=market.item_no AND mm.color_id=market.color_id AND mm.cond=market.cond),
                 sold_qty_avg = (SELECT SUM(revenue) / NULLIF(SUM(qty), 0) FROM market_monthly mm WHERE mm.item_type=market.item_type
                               AND mm.item_no=market.item_no AND mm.color_id=market.color_id AND mm.cond=market.cond),
                 sold_avg = NULL,
                 fetched_at = 0          -- veraltet: beim nächsten Ansehen/Feed exakt neu
               WHERE source = 'feed' AND EXISTS (SELECT 1 FROM market_monthly mm WHERE mm.item_type=market.item_type
                     AND mm.item_no=market.item_no AND mm.color_id=market.color_id AND mm.cond=market.cond)"""
        )
        db.execute("INSERT INTO meta(key, value) VALUES('repair_affiliate_overwrite_v1', '1')")


MARKET_COLS = (
    "item_type", "item_no", "color_id", "cond", "fetched_at", "sold_times", "sold_qty",
    "sold_qty_avg", "sold_min", "sold_max", "sold_eu_times", "sold_de_times", "stock_lots",
    "stock_qty", "stock_qty_avg", "stock_min", "source", "sold_avg", "sold_fx",
)


def upsert_market(db: sqlite3.Connection, row: dict) -> None:
    """Marktzeile mit BENANNTEN Spalten schreiben (positionsbasiert ging schon einmal schief)."""
    db.execute(
        f"INSERT OR REPLACE INTO market ({', '.join(MARKET_COLS)}) VALUES ({', '.join('?' * len(MARKET_COLS))})",
        tuple(row.get(c) for c in MARKET_COLS),
    )


@contextmanager
def tx(db: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise


def meta_get(db: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def meta_set(db: sqlite3.Connection, key: str, value: str) -> None:
    db.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def log_sync(db: sqlite3.Connection, store: str, kind: str, ok: bool, detail: str = "") -> None:
    db.execute(
        "INSERT INTO sync_log(ts, store, kind, ok, detail) VALUES(?,?,?,?,?)",
        (int(time.time()), store, kind, 1 if ok else 0, detail[:2000]),
    )
    # Nicht kürzen (Vorgabe 2026-11-29: vorerst alles aufheben).


def enqueue(
    db: sqlite3.Connection,
    item_type: str,
    item_no: str,
    color_id: int,
    cond: str,
    priority: int,
    reason: str,
) -> None:
    """Marktabruf anfordern. Bestehende Einträge behalten die HÖHERE Priorität."""
    db.execute(
        """
        INSERT INTO fetch_queue(item_type, item_no, color_id, cond, priority, requested_at, reason)
        VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(item_type, item_no, color_id, cond) DO UPDATE SET
            priority = MAX(priority, excluded.priority),
            reason = CASE WHEN excluded.priority > priority THEN excluded.reason ELSE reason END
        """,
        (item_type, item_no, int(color_id), cond, priority, int(time.time()), reason),
    )

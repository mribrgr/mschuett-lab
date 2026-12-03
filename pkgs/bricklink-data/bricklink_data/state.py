"""Betriebszustand in SQLite: Läufe, API-Kontingent, wann welche Item-Farbe zuletzt einen
Preis-Guide bekam. Die Daten selbst liegen als Parquet im Lake, nicht hier."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job TEXT NOT NULL, day TEXT NOT NULL,
    started REAL NOT NULL, finished REAL, ok INTEGER, detail TEXT
);
CREATE INDEX IF NOT EXISTS runs_by_job ON runs (job, id);
CREATE TABLE IF NOT EXISTS quota (day TEXT, store TEXT, n INTEGER NOT NULL, PRIMARY KEY (day, store));
CREATE TABLE IF NOT EXISTS pg_seen (
    item_type TEXT, item_no TEXT, color_id INTEGER, day TEXT NOT NULL,
    PRIMARY KEY (item_type, item_no, color_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS window_req (key TEXT NOT NULL, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS sales_cursor (
    item_type TEXT, item_no TEXT, color_id INTEGER, cond TEXT, value TEXT NOT NULL,
    PRIMARY KEY (item_type, item_no, color_id, cond)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS pg_unpriced (
    item_type TEXT, item_no TEXT, color_id INTEGER, day TEXT NOT NULL,
    PRIMARY KEY (item_type, item_no, color_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS combo_active (
    item_type TEXT, item_no TEXT, color_id INTEGER, first_seen TEXT NOT NULL, last_active TEXT NOT NULL,
    PRIMARY KEY (item_type, item_no, color_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS window_req_by_key ON window_req (key, ts);
CREATE TABLE IF NOT EXISTS quota_class (
    day TEXT, store TEXT, class TEXT, n INTEGER NOT NULL, PRIMARY KEY (day, store, class)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS shop_order_seen (
    store TEXT, order_id INTEGER, digest TEXT NOT NULL, changed_at REAL NOT NULL,
    PRIMARY KEY (store, order_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sales_seen (
    item_type TEXT, item_no TEXT, color_id INTEGER, cond TEXT, hashes BLOB NOT NULL,
    PRIMARY KEY (item_type, item_no, color_id, cond)
) WITHOUT ROWID;
-- Händler-Sync (sellers.py): letzter Stand je Shop und Änderungen, bis sie in den Lake gehen.
CREATE TABLE IF NOT EXISTS seller_qty (
    username TEXT PRIMARY KEY, country TEXT NOT NULL, name TEXT, qty INTEGER, at REAL NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS seller_change (
    country TEXT NOT NULL, username TEXT NOT NULL, name TEXT, t0 REAL, t1 REAL NOT NULL,
    qty_before INTEGER, qty_after INTEGER
);
"""


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def quota_day() -> str:
    """BrickLink setzt das Kontingent um Mitternacht US Central zurück (06:00 UTC, im Sommer
    05:00). Fester Versatz von sechs Stunden: nie zu früh, höchstens eine Stunde zu spät."""
    return (datetime.now(timezone.utc) - timedelta(hours=6)).date().isoformat()


class Quota(Exception):
    pass


class State:
    def __init__(self, path: str) -> None:
        self._path = path
        with closing(self._db()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    def _db(self) -> sqlite3.Connection:
        db = sqlite3.connect(self._path, timeout=60)
        db.row_factory = sqlite3.Row
        # WAL + NORMAL: kein fsync je Commit (die Kontingent-Freigabe soll < 50 ms bleiben, auch
        # wenn der Knoten unter I/O-Last steht). Ein Stromausfall kann die letzten Commits
        # kosten, die Datenbank bleibt konsistent.
        db.execute("PRAGMA synchronous=NORMAL")
        return db

    # ── Läufe ──────────────────────────────────────────────────────────────
    def run_start(self, job: str, day: str) -> int:
        with closing(self._db()) as db, db:
            cur = db.execute(
                "INSERT INTO runs (job, day, started) VALUES (?,?,?)", (job, day, time.time())
            )
            return int(cur.lastrowid)

    def run_finish(self, run_id: int, ok: bool, detail: dict[str, Any]) -> None:
        with closing(self._db()) as db, db:
            db.execute(
                "UPDATE runs SET finished=?, ok=?, detail=? WHERE id=?",
                (time.time(), int(ok), json.dumps(detail, default=str), run_id),
            )

    @staticmethod
    def _run(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        out = dict(row)
        out["detail"] = json.loads(out["detail"]) if out.get("detail") else {}
        return out

    def last_run(self, job: str, ok_only: bool = False) -> dict[str, Any] | None:
        where = "job=? AND finished IS NOT NULL" + (" AND ok=1" if ok_only else "")
        with closing(self._db()) as db:
            return self._run(
                db.execute(f"SELECT * FROM runs WHERE {where} ORDER BY id DESC LIMIT 1", (job,)).fetchone()
            )

    def ok_on(self, job: str, day: str) -> bool:
        with closing(self._db()) as db:
            return (
                db.execute("SELECT 1 FROM runs WHERE job=? AND day=? AND ok=1 LIMIT 1", (job, day)).fetchone()
                is not None
            )

    def recent_runs(self, limit: int = 40) -> list[dict[str, Any]]:
        with closing(self._db()) as db:
            return [self._run(r) for r in db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))]

    # ── Store-API-Kontingent ───────────────────────────────────────────────
    def spend(self, store: str, budget: int, n: int = 1) -> None:
        """Bucht VOR dem Request. Über Budget → Quota, es geht kein Request raus."""
        self.acquire(store, n, "background", class_cap=budget, total_cap=budget, keep_free=0)

    def acquire(self, store: str, n: int, cls: str, *, class_cap: int, total_cap: int, keep_free: int) -> dict[str, int]:
        """Ein Kontingent je Shop und BrickLink-Tag für alle Verbraucher (Hintergrund-Jobs
        dieses Dienstes, interaktive Calls des MCP). Bucht VOR dem Request, atomar.

        - `class_cap`: Deckel für diese Klasse,
        - `total_cap`: Deckel für alle Klassen zusammen,
        - `keep_free`: so viele Calls bleiben für `interactive` frei, abzüglich dessen, was
          interactive heute schon verbraucht hat. Interactive selbst prüft nur die Deckel.
        Über einem Deckel → Quota, nichts wird gebucht."""
        day = quota_day()
        db = self._db()
        try:
            db.execute("BEGIN IMMEDIATE")
            total = db.execute("SELECT n FROM quota WHERE day=? AND store=?", (day, store)).fetchone()
            total = int(total["n"]) if total else 0
            used = {
                r["class"]: int(r["n"])
                for r in db.execute("SELECT class, n FROM quota_class WHERE day=? AND store=?", (day, store))
            }
            mine = used.get(cls, 0)
            # Vor Einführung der Klassen gebuchte Calls zählen als Hintergrund.
            if cls == "background":
                mine = max(mine, total - sum(v for k, v in used.items() if k != "background"))
            reserve = 0 if cls == "interactive" else max(0, keep_free - used.get("interactive", 0))
            if mine + n > class_cap or total + n + reserve > total_cap:
                db.rollback()
                raise Quota(
                    f"Tageskontingent für {store} erreicht ({cls}: {mine}/{class_cap}, gesamt {total}/{total_cap}"
                    + (f", {reserve} für interactive frei" if reserve else "") + ")"
                )
            db.execute(
                "INSERT INTO quota (day, store, n) VALUES (?,?,?) "
                "ON CONFLICT (day, store) DO UPDATE SET n = n + excluded.n",
                (day, store, n),
            )
            db.execute(
                "INSERT INTO quota_class (day, store, class, n) VALUES (?,?,?,?) "
                "ON CONFLICT (day, store, class) DO UPDATE SET n = n + excluded.n",
                (day, store, cls, n),
            )
            db.commit()
            return {"used": total + n, "class_used": mine + n, "remaining": total_cap - total - n - reserve,
                    "remaining_total": total_cap - total - n}
        finally:
            db.close()

    def quota_history(self, days: int = 14) -> list[dict[str, Any]]:
        """Verbrauch je BrickLink-Tag und Shop, getrennt nach Klasse. Vor Einführung der Klassen
        gebuchte Calls zählen als Hintergrund."""
        with closing(self._db()) as db:
            totals = db.execute(
                "SELECT day, store, n FROM quota WHERE day >= date(?, ?) ORDER BY day", (quota_day(), f"-{days - 1} days")
            ).fetchall()
            classes: dict[tuple[str, str], dict[str, int]] = {}
            for r in db.execute("SELECT day, store, class, n FROM quota_class WHERE day >= date(?, ?)", (quota_day(), f"-{days - 1} days")):
                classes.setdefault((r["day"], r["store"]), {})[r["class"]] = int(r["n"])
        out = []
        for r in totals:
            cls = classes.get((r["day"], r["store"]), {})
            inter = cls.get("interactive", 0)
            out.append({"day": r["day"], "store": r["store"], "total": int(r["n"]),
                        "interactive": inter, "background": int(r["n"]) - inter})
        return out

    def job_history(self, job: str, limit: int = 60) -> list[dict[str, Any]]:
        """Erfolgreiche Läufe eines Jobs, ältester zuerst (für Verlaufsgrafiken)."""
        with closing(self._db()) as db:
            rows = db.execute(
                "SELECT * FROM runs WHERE job=? AND ok=1 ORDER BY id DESC LIMIT ?", (job, limit)
            ).fetchall()
        return [self._run(r) for r in reversed(rows)]

    def quota_detail(self, store: str) -> dict[str, Any]:
        day = quota_day()
        with closing(self._db()) as db:
            total = db.execute("SELECT n FROM quota WHERE day=? AND store=?", (day, store)).fetchone()
            classes = {
                r["class"]: int(r["n"])
                for r in db.execute("SELECT class, n FROM quota_class WHERE day=? AND store=?", (day, store))
            }
        return {"day": day, "used": int(total["n"]) if total else 0, "classes": classes}

    def spend_window(self, key: str, cap: int, window: float = 86400.0) -> None:
        """Gleitendes Fenster: höchstens `cap` Requests in den letzten `window` Sekunden. Bucht
        VOR dem Request; über dem Deckel → Quota, es geht nichts raus."""
        now = time.time()
        with closing(self._db()) as db, db:
            db.execute("DELETE FROM window_req WHERE ts < ?", (now - window,))
            n = db.execute("SELECT count(*) AS n FROM window_req WHERE key=?", (key,)).fetchone()["n"]
            if n >= cap:
                raise Quota(f"{cap} Requests in {window / 3600:.0f} h für {key} erreicht")
            db.execute("INSERT INTO window_req (key, ts) VALUES (?, ?)", (key, now))

    def window_used(self, key: str, window: float = 86400.0) -> int:
        with closing(self._db()) as db:
            row = db.execute(
                "SELECT count(*) AS n FROM window_req WHERE key=? AND ts >= ?", (key, time.time() - window)
            ).fetchone()
            return int(row["n"])

    def used(self, store: str) -> int:
        with closing(self._db()) as db:
            row = db.execute("SELECT n FROM quota WHERE day=? AND store=?", (quota_day(), store)).fetchone()
            return int(row["n"]) if row else 0

    # ── Preis-Guide-Rotation ───────────────────────────────────────────────
    def seen(self) -> dict[tuple[str, str, int], str]:
        with closing(self._db()) as db:
            return {
                (r["item_type"], r["item_no"], r["color_id"]): r["day"]
                for r in db.execute("SELECT * FROM pg_seen")
            }

    def mark_seen(self, keys: Iterable[tuple[str, str, int]], day: str) -> None:
        with closing(self._db()) as db, db:
            db.executemany(
                "INSERT INTO pg_seen (item_type, item_no, color_id, day) VALUES (?,?,?,?) "
                "ON CONFLICT (item_type, item_no, color_id) DO UPDATE SET day = excluded.day",
                [(t, no, c, day) for t, no, c in keys],
            )

    def mark_active(self, keys: Iterable[tuple[str, str, int]], day: str) -> None:
        """Kombinationen mit Angebot oder Verkäufen (Entdeckung und Tageslauf)."""
        with closing(self._db()) as db, db:
            db.executemany(
                "INSERT INTO combo_active (item_type, item_no, color_id, first_seen, last_active) VALUES (?,?,?,?,?) "
                "ON CONFLICT (item_type, item_no, color_id) DO UPDATE SET last_active = excluded.last_active",
                [(t, no, c, day, day) for t, no, c in keys],
            )

    def active_combos(self, since: str) -> list[tuple[str, str, int]]:
        with closing(self._db()) as db:
            return [
                (r["item_type"], r["item_no"], r["color_id"])
                for r in db.execute("SELECT item_type, item_no, color_id FROM combo_active WHERE last_active >= ?", (since,))
            ]

    def mark_unpriced(self, keys: Iterable[tuple[str, str, int]], day: str) -> None:
        """Kombinationen, für die BrickLinks Preisdatenbank nichts zurückgibt (Katalog kennt
        sie, price_guide_batch lässt sie weg)."""
        with closing(self._db()) as db, db:
            db.executemany(
                "INSERT INTO pg_unpriced (item_type, item_no, color_id, day) VALUES (?,?,?,?) "
                "ON CONFLICT (item_type, item_no, color_id) DO UPDATE SET day = excluded.day",
                [(t, no, c, day) for t, no, c in keys],
            )

    def unpriced(self, since: str) -> set[tuple[str, str, int]]:
        with closing(self._db()) as db:
            return {
                (r["item_type"], r["item_no"], r["color_id"])
                for r in db.execute("SELECT item_type, item_no, color_id FROM pg_unpriced WHERE day >= ?", (since,))
            }

    def sales_cursors(self) -> dict[tuple[str, str, int, str], dict[str, Any]]:
        with closing(self._db()) as db:
            return {
                (r["item_type"], r["item_no"], r["color_id"], r["cond"]): json.loads(r["value"])
                for r in db.execute("SELECT * FROM sales_cursor")
            }

    def set_sales_cursors(self, cursors: dict[tuple[str, str, int, str], dict[str, Any]]) -> None:
        with closing(self._db()) as db, db:
            db.executemany(
                "INSERT INTO sales_cursor (item_type, item_no, color_id, cond, value) VALUES (?,?,?,?,?) "
                "ON CONFLICT (item_type, item_no, color_id, cond) DO UPDATE SET value = excluded.value",
                [(t, no, c, cond, json.dumps(v)) for (t, no, c, cond), v in cursors.items()],
            )

    def sales_cursors_for(self, t: str, no: str, c: int, cond: str) -> dict[str, Any] | None:
        with closing(self._db()) as db:
            row = db.execute(
                "SELECT value FROM sales_cursor WHERE item_type=? AND item_no=? AND color_id=? AND cond=?", (t, no, c, cond)
            ).fetchone()
            return json.loads(row["value"]) if row else None

    def active_colors(self, t: str, no: str) -> list[int]:
        with closing(self._db()) as db:
            return [
                int(r["color_id"])
                for r in db.execute("SELECT color_id FROM combo_active WHERE item_type=? AND item_no=?", (t, no))
            ]

    # ── Bestellungen: wann hat sich welche zuletzt geändert ─────────────────
    def track_orders(self, store: str, digests: dict[int, str]) -> int:
        """Merkt je Bestellung einen Fingerabdruck (Kopf + Positionen). Neu oder anders →
        changed_at = jetzt. Rückgabe: Zahl geänderter Bestellungen."""
        now = time.time()
        with closing(self._db()) as db, db:
            before = db.total_changes
            db.executemany(
                "INSERT INTO shop_order_seen (store, order_id, digest, changed_at) VALUES (?,?,?,?) "
                "ON CONFLICT (store, order_id) DO UPDATE SET digest = excluded.digest, changed_at = excluded.changed_at "
                "WHERE shop_order_seen.digest != excluded.digest",
                [(store, int(oid), d, now) for oid, d in digests.items()],
            )
            return db.total_changes - before

    def orders_changed(self, store: str, since: float) -> dict[int, float]:
        with closing(self._db()) as db:
            return {
                int(r["order_id"]): float(r["changed_at"])
                for r in db.execute("SELECT order_id, changed_at FROM shop_order_seen WHERE store=? AND changed_at > ?", (store, since))
            }

    def sales_seen(self, tgt: tuple[str, str, int, str]) -> bytes | None:
        with closing(self._db()) as db:
            row = db.execute(
                "SELECT hashes FROM sales_seen WHERE item_type=? AND item_no=? AND color_id=? AND cond=?", tgt
            ).fetchone()
            return bytes(row["hashes"]) if row else None

    def set_sales_seen(self, seen: dict[tuple[str, str, int, str], bytes]) -> None:
        with closing(self._db()) as db, db:
            db.executemany(
                "INSERT INTO sales_seen (item_type, item_no, color_id, cond, hashes) VALUES (?,?,?,?,?) "
                "ON CONFLICT (item_type, item_no, color_id, cond) DO UPDATE SET hashes = excluded.hashes",
                [(*tgt, blob) for tgt, blob in seen.items()],
            )

    def active_count(self) -> int:
        with closing(self._db()) as db:
            return int(db.execute("SELECT count(*) AS n FROM combo_active").fetchone()["n"])

    def seen_counts(self, universe: int) -> dict[str, Any]:
        """Abdeckung: wie viele Item-Farben haben einen Preis-Guide jünger als n Tage."""
        with closing(self._db()) as db:
            out: dict[str, Any] = {"universe": universe}
            for days in (1, 7, 30):
                row = db.execute(
                    "SELECT count(*) AS n FROM pg_seen WHERE julianday(?) - julianday(day) < ?",
                    (today(), days),
                ).fetchone()
                out[f"fresh_{days}d"] = int(row["n"])
            return out

    # ── Sicherung ──────────────────────────────────────────────────────────
    def snapshot(self, target: str) -> int:
        """Konsistente Kopie der Datenbank (VACUUM INTO), atomar ersetzt. Velero sichert die
        PVC per Dateikopie im laufenden Betrieb — die live-Datei samt WAL kann dabei einen
        halben Stand erwischen, diese Kopie nicht. Rückgabe: Bytes."""
        os.makedirs(os.path.dirname(target), exist_ok=True)
        tmp = f"{target}.tmp"
        if os.path.exists(tmp):
            os.remove(tmp)
        with closing(sqlite3.connect(self._path, timeout=60)) as db:
            db.execute("VACUUM INTO ?", (tmp,))
        os.replace(tmp, target)
        return os.path.getsize(target)

    # ── Händler-Sync ───────────────────────────────────────────────────────
    def seller_qty(self, country: str) -> dict[str, tuple[str, int | None, float]]:
        with closing(self._db()) as db:
            return {r["username"]: (r["name"], r["qty"], r["at"])
                    for r in db.execute("SELECT * FROM seller_qty WHERE country=?", (country,))}

    def seller_find(self, username: str) -> tuple[str, str | None, int | None, float] | None:
        """Land, Name, Stückzahl (None = gerade nicht im Verzeichnis) und Zeitpunkt des letzten Stands eines Shops."""
        with closing(self._db()) as db:
            r = db.execute("SELECT country, name, qty, at FROM seller_qty WHERE username=?", (username,)).fetchone()
            return (r["country"], r["name"], r["qty"], r["at"]) if r else None

    def seller_update(self, country: str, at: float, stores: list[tuple[str, str, int]], changes: list[tuple]) -> None:
        """Neuer Stand eines Landes + Änderungen (Puffer) in einer Transaktion. Verschwundene Shops
        (geschlossen, Urlaub) bleiben mit qty NULL stehen, damit ihre Rückkehr als neu erkannt wird."""
        with closing(self._db()) as db, db:
            seen = [u for u, _n, _q in stores]
            db.execute(
                f"UPDATE seller_qty SET qty=NULL, at=? WHERE country=? AND qty IS NOT NULL "
                f"AND username NOT IN ({','.join('?' * len(seen)) or 'NULL'})",
                (at, country, *seen),
            )
            db.executemany(
                "INSERT INTO seller_qty (username, country, name, qty, at) VALUES (?,?,?,?,?) "
                "ON CONFLICT (username) DO UPDATE SET country=excluded.country, name=excluded.name, qty=excluded.qty, at=excluded.at",
                [(u, country, n, q, at) for u, n, q in stores],
            )
            db.executemany("INSERT INTO seller_change VALUES (?,?,?,?,?,?,?)", changes)

    def seller_changes(self) -> list[tuple]:
        with closing(self._db()) as db:
            return [tuple(r) for r in db.execute("SELECT * FROM seller_change ORDER BY t1")]

    def seller_changes_clear(self, upto: float) -> None:
        with closing(self._db()) as db, db:
            db.execute("DELETE FROM seller_change WHERE t1 <= ?", (upto,))

    def seller_counts(self) -> dict[str, Any]:
        with closing(self._db()) as db:
            row = db.execute("SELECT count(*) FILTER (WHERE qty IS NOT NULL), count(DISTINCT country), "
                             "(SELECT count(*) FROM seller_change) FROM seller_qty").fetchone()
            return {"stores": row[0], "countries": row[1], "buffered_changes": row[2]}

    # ── Schlüssel/Wert ─────────────────────────────────────────────────────
    def get(self, key: str, default: Any = None) -> Any:
        with closing(self._db()) as db:
            row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return json.loads(row["value"]) if row else default

    def set(self, key: str, value: Any) -> None:
        with closing(self._db()) as db, db:
            db.execute(
                "INSERT INTO kv (key, value) VALUES (?,?) ON CONFLICT (key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, default=str)),
            )

"""Händler-Index: Bestellungen aus dem Verkaufs-Ledger den Shops zugeordnet (Händler-Sync), vorberechnet.

Die Zuordnung ändert sich nur mit neuen Daten — der Ledger 1–2× am Tag (Tageslauf, Nachlauf), die
Stückzahl-Änderungen stündlich (Puffer → Lake). Also wird sie je Datenstand EINMAL im Hintergrund
gerechnet und als Build-Verzeichnis abgelegt; ein Zeiger in state.db schaltet atomar um, der alte
Stand antwortet so lange. Seiten lesen nur noch über Indizes (Land, Zeit / Shop) — Millisekunden.

Bis 2026-12-14 rechnete jeder Seitenaufruf selbst: mehrere Scans über 23 Mio Ledger-Zeilen und eine
Paar-Tabelle Bestellung × Shop mit 2,8 Mio Zeilen (US allein 2 Mio: stündliche Fenster, viele Shops)
— DuckDB lief am 384-MB-Limit in OutOfMemory. Hier entstehen die Paare nie als Tabelle, sondern je
Fenster in Python (ein Fenster hat höchstens einige hundert Abgänge).

Build-Verzeichnis <data_dir>/haendler/<id>/:
  index.db           SQLite: Bestellungen mit Zuordnung, Abgänge je Fenster, Shop-Bewegung je Stunde, Verlauf,
                     Vollständigkeit je Land und Tag (wie viel der Abgänge zugeordnete Bestellungen erklären)
  lines/<Land>.parquet  die Ledger-Positionen dieser Bestellungen, nach Zeit sortiert — für die Bestellseite
Zeiten sind ganzzahlige Mikrosekunden seit 1970 (UTC), damit Fenster und Schlüssel exakt vergleichbar bleiben.
"""

from __future__ import annotations

import bisect
import html
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any

from . import sellers, worker
from .context import Context
from .reports import IMG, connect

log = logging.getLogger("bricklink-data.haendler")

FORMAT = 3  # Aufbau des Index; erhöhen erzwingt beim nächsten Aufruf einen Neubau
STATUS = {"eindeutig": "eindeutig", "wahrscheinlich": "wahrscheinlich", "unsicher": "unsicher", "moeglich": "möglich",
          "keiner": "kein Treffer"}
SURE = ("eindeutig", "wahrscheinlich", "unsicher")  # „mindestens unsicher“: der Shop passt genau
DAY = 86_400_000_000
COUNTRY = re.compile(r"[A-Z]{2}")  # Ländercode = Dateiname der Positionsdatei
EPOCH = datetime(1970, 1, 1)

SCHEMA = """
PRAGMA journal_mode=OFF;
PRAGMA synchronous=OFF;
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE orders (
    country TEXT, t INTEGER, buyer TEXT, key TEXT, ts TEXT, lots INTEGER, units INTEGER, value REAL, w INTEGER,
    status TEXT, shop TEXT, shop_user TEXT, n_cands INTEGER, candidates TEXT,
    q TEXT,  -- Suchtext: Shop, Käuferland, Kandidaten in Kleinbuchstaben (Suche ohne Python-Funktion je Zeile)
    PRIMARY KEY (country, t, buyer)
) WITHOUT ROWID;
-- Bildstreifen-JSON getrennt: in `orders` verdoppelte es die Zeilenbreite, die jede Zählung mitlesen müsste.
CREATE TABLE tops (key TEXT PRIMARY KEY, top TEXT) WITHOUT ROWID;
-- Ein Eintrag je Abruf mit Abgängen: frühester Abgangsbeginn — Zeitraum und Fensterzahl ohne Scan über `drops`.
CREATE TABLE win (country TEXT, t1 INTEGER, t0 INTEGER, PRIMARY KEY (country, t1)) WITHOUT ROWID;
CREATE TABLE exact (username TEXT, country TEXT, t INTEGER, buyer TEXT);
CREATE TABLE drops (country TEXT, t1 INTEGER, username TEXT, name TEXT, t0 INTEGER, drop_ INTEGER);
CREATE TABLE shop_day (
    country TEXT, day INTEGER, username TEXT, name TEXT, sold INTEGER, drops INTEGER, added INTEGER,
    PRIMARY KEY (country, day, username)
) WITHOUT ROWID;
CREATE TABLE hist (username TEXT, t1 INTEGER, qty INTEGER);
-- Vollständigkeit je Land und Tag (Tag des Abrufs): Abgänge je Klasse (COVER), Stück, davon durch zugeordnete Bestellungen erklärt.
CREATE TABLE cover_day (
    country TEXT, day INTEGER, full INTEGER, likely INTEGER, partial INTEGER, unsure INTEGER, none_ INTEGER,
    units INTEGER, explained INTEGER, PRIMARY KEY (country, day)
) WITHOUT ROWID;
"""
INDEXES = """
CREATE INDEX orders_key ON orders (key);
-- Zählung, Facetten und Zahlenfilter lesen nur diesen schmalen Index statt der Zeilen mit Kandidatentext.
CREATE INDEX orders_facets ON orders (country, t, status, buyer, lots, units, value, n_cands);
CREATE INDEX orders_w ON orders (country, w);
CREATE INDEX orders_shop ON orders (shop_user, country, t);
CREATE INDEX exact_u ON exact (username, country, t);
CREATE INDEX drops_w ON drops (country, t1, t0);
CREATE INDEX shop_day_u ON shop_day (username, day);
CREATE INDEX hist_u ON hist (username, t1);
PRAGMA analysis_limit = 1000;
ANALYZE;
"""


def us(dt: datetime) -> int:
    """Naive UTC-Zeit → Mikrosekunden (exakt, ohne Float)."""
    d = dt - EPOCH
    return (d.days * 86400 + d.seconds) * 1_000_000 + d.microseconds


def dt(v: int) -> datetime:
    return EPOCH + timedelta(microseconds=v)


def since_us(days: int, now: float | None = None) -> int:
    return us((datetime.fromtimestamp(now or time.time(), timezone.utc) - timedelta(days=days)).replace(tzinfo=None, microsecond=0))


def _count(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def _img(t: str, no: str, color: int) -> str:
    """Vorschaubild wie in reports.IMG: Teile mit Farbe, alles andere mit Farbe 0."""
    return f"https://img.bricklink.com/ItemImage/{t}T/{color if t == 'P' else 0}/{no}.t1.png"


# ── Zuordnung ────────────────────────────────────────────────────────────────


def resolve(orders: list[dict[str, Any]]) -> None:
    """Zuordnung je Bestellung (in place). Eingang je Bestellung: units, w (Fenster), cands = Shops, die im
    Fenster um mindestens `units` fielen (u, drop). Ergebnis: status, shop, live (Kandidaten mit Rest),
    out (ausgeschlossen).

      eindeutig      — nur EIN Shop kommt in Frage;
      wahrscheinlich — genau ein Shop fiel um genau die Stückzahl, andere fielen um mehr;
      unsicher       — mehrere Shops fielen um genau diese Zahl (oder mehrere Bestellungen teilen sie);
      möglich        — nur Shops, die mehr verloren (weitere Bestellungen im Fenster, oder die Bestellung
                       ist im Ledger noch unvollständig);
      kein Treffer.

    Ausschluss: Ist der Abgang eines Shops schon von eindeutig zugeordneten Bestellungen desselben Fensters
    aufgebraucht, kommt er für die übrigen nicht mehr in Frage (Rest = Abgang − deren Stückzahl). Das
    wiederholt sich, bis nichts mehr eindeutig wird. Den letzten Kandidaten nimmt der Ausschluss nie weg:
    Abgänge sind Nettowerte, ein Shop, der im Fenster auch einstellte, verlor sichtbar weniger.
    Bestellungen verschiedener Fenster beeinflussen sich nicht — der Index rechnet je Fenster."""
    used: dict[tuple[str, Any], dict[int, int]] = {}  # (Shop, Fenster) → Bestellung → Stückzahl
    total: dict[tuple[str, Any], int] = {}  # Summe je (Shop, Fenster): Rest in O(1) statt Summe je Kandidat
    sole: dict[int, dict[str, Any]] = {}

    def rest(i: int, o: dict[str, Any], c: dict[str, Any]) -> int:
        k = (c["u"], o["w"])
        return c["drop"] - total.get(k, 0) + used.get(k, {}).get(i, 0)

    def live(i: int, o: dict[str, Any]) -> list[dict[str, Any]]:
        return [{**c, "rest": r} for c in o["cands"] if (r := rest(i, o, c)) >= o["units"]]

    changed = True
    while changed:
        changed = False
        for i, o in enumerate(orders):
            if i in sole or not o["cands"]:
                continue
            # Nur zählen, ob genau ein Kandidat übrig ist — Kopien erst für den einen (die alte Fassung kopierte
            # je Runde alle Kandidaten aller Bestellungen: 68 s für die 2 Mio US-Paare).
            pick, n = None, 0
            for c in o["cands"]:
                r = rest(i, o, c)
                if r >= o["units"]:
                    n += 1
                    if n > 1:
                        break
                    pick = {**c, "rest": r}
            if n == 0 and len(o["cands"]) == 1:
                pick = o["cands"][0]
            elif n != 1:
                continue
            sole[i] = pick
            k = (pick["u"], o["w"])
            used.setdefault(k, {})[i] = o["units"]
            total[k] = total.get(k, 0) + o["units"]
            changed = True
    for i, o in enumerate(orders):
        lv = [{**sole[i], "rest": sole[i].get("rest", sole[i]["drop"])}] if i in sole else (live(i, o) or [{**c, "rest": c["drop"]} for c in o["cands"]])
        o["live"] = lv
        keep = {x["u"] for x in lv}
        o["out"] = [c for c in o["cands"] if c["u"] not in keep]
    share: dict[tuple[str, Any], int] = {}
    for i, o in enumerate(orders):
        for c in o["live"]:
            c["exact"] = c["rest"] == o["units"]
            if c["exact"] and i not in sole:
                share[(c["u"], o["w"])] = share.get((c["u"], o["w"]), 0) + 1
    for i, o in enumerate(orders):
        for c in o["live"]:
            c["share"] = share.get((c["u"], o["w"]), 0) if c["exact"] else 0
        exact = [c for c in o["live"] if c["exact"]]
        if i in sole:
            o["status"], o["shop"] = "eindeutig", o["live"][0]
        elif len(exact) == 1 and exact[0]["share"] == 1:
            o["status"], o["shop"] = "wahrscheinlich", exact[0]
        elif exact:
            o["status"], o["shop"] = "unsicher", None
        else:
            o["status"], o["shop"] = ("moeglich" if o["live"] else "keiner"), None


def _window(orders: list[dict[str, Any]], drops: list[tuple[str, str | None, int, int]]) -> None:
    """Ein Fenster: Kandidaten je Bestellung (Abgang ≥ Stückzahl, Abgang begann vor der Bestellung), dann
    `resolve`. drops: (username, name, t0, drop), nach Abgang sortiert."""
    for o in orders:
        o["cands"] = [{"u": u, "n": n, "drop": d, "t0": t0} for u, n, t0, d in drops if t0 < o["t"] and d >= o["units"]]
    resolve(orders)


COVER = ("full", "likely", "partial", "unsure", "none_")


def _cover(cover: dict[int, list[int]], w: int, drops: list[tuple[str, str | None, int, int]], orders: list[dict[str, Any]]) -> None:
    """Abgänge eines Fensters nach Vollständigkeit zählen (in `cover[Tag]`: COVER…, Stück, erklärte Stück).

      full    — eindeutig zugeordnete Bestellungen des Shops ergeben zusammen mindestens den Abgang;
      likely  — erst mit den wahrscheinlich zugeordneten;
      partial — zugeordnete Bestellungen erklären nur einen Teil;
      unsure  — keine zugeordnet, aber der Shop passt genau zu einer „unsicheren“ Bestellung;
      none_   — keine Bestellung im Ledger, die zu diesem Abgang passt.
    „Mindestens“, weil Abgänge Nettowerte sind: ein Shop, der im Fenster auch einstellte, fiel sichtbar weniger."""
    sure: dict[str, int] = defaultdict(int)
    prob: dict[str, int] = defaultdict(int)
    unsure: set[str] = set()
    for o in orders:
        if o["shop"] is not None:
            prob[o["shop"]["u"]] += o["units"]
            if o["status"] == "eindeutig":
                sure[o["shop"]["u"]] += o["units"]
        elif o["status"] == "unsicher":
            unsure.update(c["u"] for c in o["live"] if c["exact"])
    row = cover.setdefault(w // DAY * DAY, [0] * (len(COVER) + 2))
    for u, _n, _t0, d in drops:
        row[0 if sure[u] >= d else 1 if prob[u] >= d else 2 if prob[u] else 3 if u in unsure else 4] += 1
        row[5] += d
        row[6] += min(prob[u], d)


def _shown(o: dict[str, Any]) -> tuple[str | None, str]:
    live, shop = o["live"], o["shop"]
    exact = [c for c in live if c["exact"]]
    shown = [shop] if shop else (exact or live[:3])
    label = (shop["n"] or shop["u"]) if shop else (f"{len(exact)} Shops gleich" if len(exact) > 1 else None)
    text = (" · ".join(f"{c['n'] or c['u']} (−{_count(c['drop'])})" for c in shown)
            + (f" · +{len(live) - len(shown)} weitere" if len(live) > len(shown) else "")
            + (f" · {len(o['out'])} ausgeschlossen" if o["out"] else ""))
    return label, text


# ── Bau ──────────────────────────────────────────────────────────────────────


def _ts(v: float) -> str:
    return datetime.fromtimestamp(v, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def changes(ctx: Context, con: Any) -> None:
    """Temp-Tabelle `ch`: alle Stückzahl-Änderungen aus Lake und Puffer, Zeiten in µs. DISTINCT: dieselbe
    Änderung zählt nur einmal (Lake-Datei doppelt geschrieben, oder Puffer und Lake überlappen nach einem
    Abbruch zwischen Schreiben und Leeren)."""
    parts = []
    if ctx.lake.days(sellers.DATASET):
        parts.append(f"SELECT country, username, name, t0, t1, qty_before, qty_after FROM read_parquet("
                     f"'{ctx.lake.glob(sellers.DATASET)}', hive_partitioning=true, union_by_name=true)")
    buf = [(c, u, n, _ts(t0) if t0 else None, _ts(t1), b, a) for c, u, n, t0, t1, b, a in ctx.state.seller_changes()]
    ctx.lake.temp_table(con, "chbuf", sellers.COLUMNS, buf)
    parts.append("SELECT * FROM chbuf")
    con.execute(f"""CREATE TEMP TABLE ch AS SELECT country, username, name, epoch_us(t0) AS t0, epoch_us(t1) AS t1,
                           qty_before AS b, qty_after AS a FROM (SELECT DISTINCT * FROM ({' UNION ALL '.join(parts)}))""")


def _copy(con: Any, db: sqlite3.Connection, table: str, sql: str, args: list[Any] | None = None) -> int:
    cur = con.execute(sql, args or [])
    n = 0
    while chunk := cur.fetchmany(20_000):
        db.executemany(f"INSERT INTO {table} VALUES ({','.join('?' * len(chunk[0]))})", chunk)
        n += len(chunk)
    return n


def build(ctx: Context, version: list[Any]) -> str:
    """Neuen Index bauen; Rückgabe: Name des Build-Verzeichnisses (noch nicht aktiv)."""
    started = time.time()
    root = os.path.join(ctx.settings.data_dir, "haendler")
    name = f"{int(started)}-{uuid.uuid4().hex[:6]}"
    tmp = os.path.join(root, f".{name}")
    os.makedirs(tmp, exist_ok=True)
    stats: dict[str, Any] = {}
    secs: dict[str, float] = {}
    mark = [time.time()]

    def lap(step: str) -> None:
        secs[step] = round(time.time() - mark[0], 1)
        mark[0] = time.time()

    db = sqlite3.connect(os.path.join(tmp, "index.db"))
    con, have = connect(ctx)
    try:
        db.executescript(SCHEMA)
        changes(ctx, con)
        stats["changes"] = con.execute("SELECT count(*) FROM ch").fetchone()[0]
        lap("changes")
        con.execute("""CREATE TEMP TABLE d AS SELECT country, t1, username, name, t0, b - a AS drop_ FROM ch
                       WHERE b IS NOT NULL AND a IS NOT NULL AND a < b AND t0 IS NOT NULL""")
        stats["drops"] = _copy(con, db, "drops", "SELECT * FROM d ORDER BY country, t1, drop_, username")
        _copy(con, db, "win", "SELECT country, t1, min(t0) FROM d GROUP BY ALL ORDER BY ALL")
        _copy(con, db, "hist", "SELECT username, t1, a FROM ch WHERE a IS NOT NULL ORDER BY username, t1")
        # Bewegung je Shop und Tag: die Liste „Aktivste Shops“ summiert nur noch Tage (taggenau statt sekundengenau).
        _copy(con, db, "shop_day", f"""
            SELECT country, t1 // {DAY} * {DAY} AS day, username, arg_max(name, t1),
                   coalesce(sum(b - a) FILTER (WHERE a < b), 0), count(*) FILTER (WHERE a < b), coalesce(sum(a - b) FILTER (WHERE a > b), 0)
            FROM ch WHERE b IS NOT NULL AND a IS NOT NULL GROUP BY ALL""")
        lap("shops")
        start = con.execute("SELECT min(t0) FROM d").fetchone()[0]
        stats["orders"] = stats["lines"] = 0
        if start is not None and "sales" in have:
            stats["lines"] = _lines(con, have, start, os.path.join(tmp, "lines"))
            lap("lines")
            stats["orders"] = _orders(con, db, os.path.join(tmp, "lines"))
            lap("orders")
        db.executescript(INDEXES)
        lap("indexes")
        stats["secs"] = secs
        db.execute("INSERT INTO meta VALUES ('version', ?), ('built_at', ?), ('stats', ?)",
                   (json.dumps(version, default=str), str(time.time()), json.dumps(stats)))
        db.commit()
    except BaseException:
        db.close()
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    finally:
        con.close()
    db.close()
    os.rename(tmp, os.path.join(root, name))
    log.info("Händler-Index %s in %.1fs: %s", name, time.time() - started, stats)
    return name


def _lines(con: Any, have: dict[str, str], start: int, out: str) -> int:
    """Positionen seit Beginn des Händler-Syncs aus Ländern mit Shopdaten, je Land eine nach Zeit sortierte
    Datei mit Katalognamen (kleine Row-Groups: die Bestellseite liest eine). Erst ein schmaler Auszug in
    EINEM Ledger-Scan, ohne Sortierung (streamt), dann je Land sortieren — eine Sortierung aller 1,1 Mio
    Positionen mit Namen sprengte das DuckDB-Limit."""
    os.makedirs(out, exist_ok=True)
    raw = os.path.join(out, "_raw.parquet")
    con.execute(f"""COPY (
        SELECT seller_country AS country, date_ordered AS t, buyer_country AS buyer, item_type, item_no, color_id, cond,
               quantity AS qty, unit_price AS price
        FROM sales WHERE date_ordered > make_timestamp(?) AND seller_country IN (SELECT DISTINCT country FROM d)
    ) TO '{raw}' (FORMAT parquet, COMPRESSION zstd)""", [start])
    # Namen einmal für die vorkommenden Teile nachschlagen (nicht je Land den ganzen Katalog lesen).
    name = "i.name" if "items" in have else "NULL"
    cat = "k.name" if {"items", "categories"} <= set(have) else "NULL"
    con.execute(f"""CREATE TEMP TABLE nm AS SELECT l.item_type, l.item_no, CAST({name} AS VARCHAR) AS name, CAST({cat} AS VARCHAR) AS category
        FROM (SELECT DISTINCT item_type, item_no FROM read_parquet('{raw}')) l
        {"LEFT JOIN items i ON i.item_type = l.item_type AND i.item_no = l.item_no" if "items" in have else ""}
        {"LEFT JOIN categories k ON k.category_id = i.category_id" if {"items", "categories"} <= set(have) else ""}""")
    color = "coalesce(c.name, CAST(l.color_id AS VARCHAR))" if "colors" in have else "CAST(l.color_id AS VARCHAR)"
    joins = "LEFT JOIN nm ON nm.item_type = l.item_type AND nm.item_no = l.item_no " + \
            ("LEFT JOIN colors c ON c.color_id = l.color_id" if "colors" in have else "")
    total = 0
    countries = con.execute(f"SELECT DISTINCT country FROM read_parquet('{raw}')").fetchall()
    # Ein Thread: mehrere stapeln beim sortierten Schreiben fertige Row-Groups, die DuckDB nicht auslagern kann,
    # und füllen damit jedes Limit (OutOfMemory je nach Last). Einzeln reichen für denselben Stand 100 MB.
    threads = con.execute("SELECT current_setting('threads')").fetchone()[0]
    con.execute("SET threads=1")
    for (country,) in countries:
        if not COUNTRY.fullmatch(country or ""):
            continue
        path = os.path.join(out, f"{country}.parquet")
        con.execute(f"""COPY (
            SELECT l.*, nm.name, CAST({color} AS VARCHAR) AS color, nm.category
            FROM read_parquet('{raw}') l {joins} WHERE l.country = ? ORDER BY l.t, l.buyer
        ) TO '{path}' (FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 8192)""", [country])
        total += con.execute(f"SELECT count(*) FROM read_parquet('{path}')").fetchone()[0]
    con.execute(f"SET threads={threads}")
    os.remove(raw)
    return total


def _orders(con: Any, db: sqlite3.Connection, lines: str) -> int:
    """Bestellungen aus den Positionen (je Zeitpunkt und Länderpaar), je Land und Fenster zugeordnet."""
    total = 0
    for (country,) in con.execute("SELECT DISTINCT country FROM d ORDER BY 1").fetchall():
        path = os.path.join(lines, f"{country}.parquet")
        wins = [t1 for (t1,) in con.execute("SELECT DISTINCT t1 FROM ch WHERE country = ? ORDER BY 1", [country]).fetchall()]
        by_w: dict[int, list[tuple[str, str | None, int, int]]] = defaultdict(list)
        first = None
        for t1, u, n, t0, d in con.execute(
                "SELECT t1, username, name, t0, drop_ FROM d WHERE country = ? ORDER BY t1, drop_, username", [country]).fetchall():
            by_w[t1].append((u, n, t0, d))
            first = t0 if first is None else min(first, t0)
        # Eine Bestellung gehört ins Fenster des ersten Abrufs danach; vor dem ersten Abgang des Landes und
        # nach dem letzten Abruf gibt es keins.
        # Ohne Positionsdatei (kein Ledger-Verkauf aus dem Land) bleiben alle Abgänge unerklärt — zählen aber mit.
        rows = con.execute(f"""
            SELECT epoch_us(t) AS t, buyer, count(*), sum(qty), round(sum(qty * price), 2),
                   to_json(max_by([item_type, item_no, CAST(color_id AS VARCHAR), CAST(qty AS VARCHAR), name], qty * price, 5))
            FROM read_parquet('{path}') WHERE t > make_timestamp(?) GROUP BY t, buyer ORDER BY t, buyer""", [first]).fetchall() \
            if os.path.isfile(path) else []
        groups: dict[int, list[dict[str, Any]]] = defaultdict(list)
        for t, buyer, lots, units, value, top in rows:
            i = bisect.bisect_left(wins, t)
            if i < len(wins):
                groups[wins[i]].append({"t": t, "buyer": buyer, "lots": lots, "units": units, "value": value, "w": wins[i], "top": top})
        out, exact, tops = [], [], []
        cover: dict[int, list[int]] = {}
        for w in sorted(groups.keys() | by_w.keys()):
            orders = groups.pop(w, [])  # nach dem Fenster freigeben: US hat ~2 Mio Kandidaten über alle Fenster
            _window(orders, by_w.get(w, []))
            _cover(cover, w, by_w.get(w, []), orders)
            for o in orders:
                label, text = _shown(o)
                shop = o["shop"]
                out.append((country, o["t"], o["buyer"], f"{o['t'] // 1000}-{o['buyer']}", dt(o["t"]).strftime("%Y-%m-%d %H:%M:%S") + " UTC",
                            o["lots"], o["units"], o["value"], w, STATUS[o["status"]], label, shop["u"] if shop else None,
                            len(o["live"]), text, f"{label or ''} {o['buyer'] or ''} {text or ''}".lower()))
                tops.append((out[-1][3], o["top"]))
                if o["status"] == "unsicher":
                    exact += [(c["u"], country, o["t"], o["buyer"]) for c in o["live"] if c["exact"]]
        db.executemany(f"INSERT INTO orders VALUES ({','.join('?' * 15)})", out)
        db.executemany("INSERT INTO tops VALUES (?,?)", tops)
        db.executemany("INSERT INTO exact VALUES (?,?,?,?)", exact)
        db.executemany(f"INSERT INTO cover_day VALUES ({','.join('?' * (len(COVER) + 4))})",
                       [(country, day, *v) for day, v in sorted(cover.items())])
        total += len(out)
    return total


# ── Aktueller Stand ──────────────────────────────────────────────────────────

_lock = threading.Lock()
_building: dict[str, threading.Thread] = {}


_seen: dict[str, tuple[float, list[Any]]] = {}


def _version(ctx: Context, fresh: bool = False) -> list[Any]:
    """Datenstand, aus dem der Index gerechnet wird. Für Seitenaufrufe 10 s gepuffert (vier state.db-Lesungen und
    ein Verzeichnislisting je Aufruf kosten auf dem Knoten ~10 ms)."""
    hit = _seen.get(ctx.settings.data_dir)
    if not fresh and hit and time.time() - hit[0] < 10:
        return hit[1]
    v = [FORMAT, ctx.state.get("snapshot:sales"), ctx.lake.latest("sales/lines"), ctx.state.get("sellers:version"),
         ctx.state.get("snapshot:catalog")]
    _seen[ctx.settings.data_dir] = (time.time(), v)
    return v


class Index:
    def __init__(self, path: str, info: dict[str, Any]) -> None:
        self.path = path
        self.info = info
        self.lines = os.path.join(path, "lines")

    def db(self) -> closing[sqlite3.Connection]:
        db = sqlite3.connect(f"file:{os.path.join(self.path, 'index.db')}?mode=ro", uri=True)
        db.execute("PRAGMA mmap_size = 268435456")  # Seiten direkt aus dem Dateicache statt je Abfrage kopiert
        db.row_factory = sqlite3.Row
        return closing(db)


def _active(ctx: Context) -> Index | None:
    info = ctx.state.get("haendler:index") or {}
    path = os.path.join(ctx.settings.data_dir, "haendler", info.get("name") or "-")
    return Index(path, info) if info.get("name") and os.path.isfile(os.path.join(path, "index.db")) else None


def _activate(ctx: Context, name: str, version: list[Any]) -> None:
    prev = (ctx.state.get("haendler:index") or {}).get("name")
    ctx.state.set("haendler:index", {"name": name, "version": version, "at": time.time()})
    # Den Vorgänger behalten (eine Anfrage kann ihn gerade lesen), ältere und Reste abgebrochener Läufe weg.
    root = os.path.join(ctx.settings.data_dir, "haendler")
    for entry in os.listdir(root):
        path = os.path.join(root, entry)
        if entry not in (name, prev) and (not entry.startswith(".") or time.time() - os.path.getmtime(path) > 3600):
            shutil.rmtree(path, ignore_errors=True)


def refresh(ctx: Context) -> Index | None:
    """Sofort neu bauen (blockierend), egal wie alt der Stand ist."""
    version = _version(ctx, fresh=True)
    _activate(ctx, worker.run(ctx, build, version), version)
    return _active(ctx)


def _job_running(ctx: Context) -> bool:
    from .jobs import Busy, _Lock  # spät importiert: jobs → tools → haendler
    try:
        with _Lock(ctx):
            return False
    except Busy:
        return True


def building(ctx: Context) -> bool:
    with _lock:
        th = _building.get(ctx.settings.data_dir)
    return th is not None and th.is_alive()


def busy(ctx: Context) -> bool:
    """Läuft gerade etwas Speicherhungriges (Datenjob oder Index-Bau), neben dem nichts Großes starten soll?"""
    return building(ctx) or _job_running(ctx)


def current(ctx: Context, wait: float = 20.0) -> Index | None:
    """Aktiver Index. Ist er veraltet, baut ein Hintergrund-Thread neu und der alte antwortet so lange;
    nur ohne jeden Index wird (bis `wait` Sekunden) gewartet."""
    version = _version(ctx)
    idx = _active(ctx)
    if idx is not None and idx.info.get("version") == json.loads(json.dumps(version, default=str)):
        return idx
    if idx is not None and _job_running(ctx):
        return idx  # nie neben einem Datenjob rechnen (Speicher: der Tageslauf allein kam ans 2-GiB-Limit) — danach neu
    key = ctx.settings.data_dir
    with _lock:
        th = _building.get(key)
        if th is None or not th.is_alive():
            def run() -> None:
                try:
                    _activate(ctx, worker.run(ctx, build, version), version)
                except Exception:  # noqa: BLE001 - der alte Stand antwortet weiter
                    log.exception("Händler-Index fehlgeschlagen")
            th = threading.Thread(target=run, name="haendler-index", daemon=True)
            _building[key] = th
            th.start()
    if idx is None and wait > 0:
        th.join(wait)
        idx = _active(ctx)
    return idx


# ── Abfragen ─────────────────────────────────────────────────────────────────

ORDER_COLS = "key, t, ts, buyer, lots, units, value, status, shop, shop_user, n_cands, candidates"
_NAMES = [c.strip() for c in ORDER_COLS.split(",")]


def span(idx: Index, country: str, since: int) -> tuple[int | None, int | None, int]:
    """Erster Abgangsbeginn, letzter Abruf und Zahl der Fenster mit Abgängen seit `since` (wie bisher je Seite)."""
    with idx.db() as db:
        first, last, windows = db.execute(
            "SELECT min(t0), max(t1), count(*) FROM win WHERE country = ? AND t1 >= ?", (country, since)).fetchone()
    return first, last, windows or 0


def _rows(cur: sqlite3.Cursor) -> list[dict[str, Any]]:
    """Zeilen als Dicts mit t = Anzeigezeit, t_us = Zeit in µs (ohne sqlite3.Row: 12.000 Zeilen in ~10 ms)."""
    names = [d[0] for d in cur.description]
    out = []
    for r in cur.fetchall():
        o = dict(zip(names, r))
        o["t_us"], o["t"] = o["t"], o.pop("ts")
        out.append(o)
    return out


def page_rows(cur: sqlite3.Cursor, idx: Index) -> list[dict[str, Any]]:
    """Zeilen einer Listenabfrage (ORDER_COLS), markiert für `thumbs`."""
    rows = _rows(cur)
    for r in rows:
        r["_idx"] = idx
    return rows


def orders(idx: Index, country: str, since: int) -> tuple[list[dict[str, Any]], tuple[int | None, int | None, int]]:
    first, last, windows = sp = span(idx, country, since)
    if first is None:
        return [], sp
    with idx.db() as db:
        rows = _rows(db.execute(f"SELECT {ORDER_COLS} FROM orders WHERE country = ? AND t > ? AND t <= ? ORDER BY t, buyer",
                                (country, first, last)))
    for r in rows:
        r["_idx"] = idx  # für `thumbs`: Bildstreifen erst für die gezeigten Zeilen nachladen
    return rows, sp


def shop_orders(idx: Index, country: str, u: str, since: int) -> list[dict[str, Any]]:
    """Bestellungen, für die Shop u mindestens „unsicher“ in Frage kommt: zugeordnet, oder er fiel genau um ihre Zahl."""
    first, last, _w = span(idx, country, since)
    if first is None:
        return []
    with idx.db() as db:
        rows = db.execute(f"""
            SELECT {ORDER_COLS} FROM orders WHERE shop_user = ? AND country = ? AND t > ? AND t <= ? AND status IN (?, ?)
            UNION ALL
            SELECT {', '.join('o.' + c for c in _NAMES)} FROM exact e
              JOIN orders o ON o.country = e.country AND o.t = e.t AND o.buyer = e.buyer
            WHERE e.username = ? AND e.country = ? AND e.t > ? AND e.t <= ?
            ORDER BY t, buyer""", (u, country, first, last, STATUS["eindeutig"], STATUS["wahrscheinlich"], u, country, first, last))
        out = _rows(rows)
    for r in out:
        r["_idx"] = idx
    return out


def shops(idx: Index, country: str, since: int, user: str | None = None) -> list[dict[str, Any]]:
    """Bewegung je Shop seit dem Tag von `since` plus eindeutig zugeordnete Bestellungen."""
    first, last, _w = span(idx, country, since)
    day = since // DAY * DAY
    extra = " AND username = ?" if user else ""
    with idx.db() as db:
        moved = db.execute(f"""SELECT username, name, max(day), sum(sold), sum(drops), sum(added) FROM shop_day
                               WHERE country = ? AND day >= ?{extra} GROUP BY username""", (country, day, *([user] if user else []))).fetchall()
        matched = {} if first is None else {u: (n, v) for u, n, v in db.execute(
            "SELECT shop_user, count(*), round(sum(coalesce(value, 0)), 2) FROM orders WHERE country = ? AND t > ? AND t <= ? AND status = ? "
            "GROUP BY shop_user", (country, first, last, STATUS["eindeutig"]))}
    return [{"username": u, "name": n, "sold": sold or 0, "drops": drops or 0, "added": added or 0,
             "orders_matched": matched.get(u, (0, 0))[0], "value_matched": matched.get(u, (0, 0.0))[1]}
            for u, n, _h, sold, drops, added in moved if (sold or 0) > 0 or (added or 0) > 0]


def coverage(idx: Index, country: str, since: int) -> list[dict[str, Any]]:
    """Vollständigkeit je Tag seit dem Tag von `since`: Abgänge je Klasse (COVER), Stück, davon erklärt."""
    with idx.db() as db:
        rows = db.execute(f"SELECT day, {', '.join(COVER)}, units, explained FROM cover_day WHERE country = ? AND day >= ? ORDER BY day",
                          (country, since // DAY * DAY)).fetchall()
    return [{"day": dt(r[0]).strftime("%Y-%m-%d"), **dict(zip(COVER, r[1:6])), "units": r[6], "explained": r[7]} for r in rows]


def history(idx: Index, u: str, since: int) -> list[list[Any]]:
    """Stückzahl des Shops über die Zeit (jede Änderung), Millisekunden für die Verlaufslinie."""
    with idx.db() as db:
        return [[t1 // 1000, q] for t1, q in db.execute("SELECT t1, qty FROM hist WHERE username = ? AND t1 >= ? ORDER BY t1", (u, since))]


def order(idx: Index, country: str, key: str) -> dict[str, Any] | None:
    """Eine Bestellung mit allen Kandidaten ihres Fensters — das Fenster wird dafür neu zugeordnet (Millisekunden)."""
    with idx.db() as db:
        row = db.execute(f"SELECT {ORDER_COLS}, w FROM orders WHERE key = ? AND country = ?", (key, country)).fetchone()
        if row is None:
            return None
        w = row["w"]
        group = [{"t": t, "buyer": b, "units": n, "w": w} for t, b, n in
                 db.execute("SELECT t, buyer, units FROM orders WHERE country = ? AND w = ? ORDER BY t, buyer", (country, w))]
        drops = [tuple(r) for r in db.execute("SELECT username, name, t0, drop_ FROM drops WHERE country = ? AND t1 = ? "
                                              "ORDER BY drop_, username", (country, w))]
    _window(group, drops)
    me = next(o for o in group if o["t"] == row["t"] and o["buyer"] == row["buyer"])
    out = {**dict(row), "w": w}
    out["t_us"], out["t"] = out["t"], out.pop("ts")
    out["cands"] = [{"u": c["u"], "n": c["n"], "drop": c["drop"], "rest": c.get("rest", c["drop"]), "exact": c.get("exact", False),
                     "share": c.get("share", 0), "excluded": c in me["out"], "t0": dt(c["t0"]).strftime("%Y-%m-%d %H:%M"),
                     "t1": dt(w).strftime("%H:%M")} for c in me["live"] + me["out"]]
    return out


def lines(ctx: Context, idx: Index, country: str, buyer: str, t: int) -> list[dict[str, Any]]:
    """Positionen einer Bestellung aus der sortierten Positionsdatei ihres Landes (liest eine Row-Group)."""
    path = os.path.join(idx.lines, f"{country}.parquet")
    if not COUNTRY.fullmatch(country) or not os.path.isfile(path):
        return []
    con = ctx.lake.con()
    try:
        cur = con.execute(
            f"""SELECT item_type, item_no, color_id, cond, name, color, {IMG.format(t='l')} AS img, qty, price,
                       round(qty * price, 2) AS value, category
                FROM read_parquet('{path}') l WHERE t = make_timestamp(?) AND buyer = ?""", [t, buyer])
        cols = [d[0] for d in cur.description]
        out = [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        con.close()
    for r in out:
        if isinstance(r.get("name"), str):
            r["name"] = html.unescape(r["name"])  # BrickLink-Namen kommen teils mit Entities
    return out


def thumbs(rows: list[dict[str, Any]]) -> None:
    """Vorschaubilder der wertvollsten Positionen — nur für die gezeigten Zeilen (eine Abfrage je Index)."""
    by: dict[str, list[dict[str, Any]]] = {}
    keep: dict[str, Index] = {}
    for r in rows:
        idx = r.pop("_idx", None)
        if idx is not None:
            by.setdefault(idx.path, []).append(r)
            keep[idx.path] = idx
    for path, rs in by.items():
        with keep[path].db() as db:
            top: dict[str, str] = {}
            for i in range(0, len(rs), 500):
                part = rs[i:i + 500]
                top.update(db.execute(f"SELECT key, top FROM tops WHERE key IN ({','.join('?' * len(part))})", [r["key"] for r in part]).fetchall())
        for r in rs:
            r["thumbs"] = [{"img": _img(t, no, int(c)), "title": f"{no}" + (f" · {html.unescape(n)}" if n else "") + f" ×{q}"}
                           for t, no, c, q, n in json.loads(top.get(r["key"]) or "[]")]


def status(ctx: Context) -> dict[str, Any]:
    idx = _active(ctx)
    if idx is None:
        return {}
    try:
        with idx.db() as db:
            meta = dict(db.execute("SELECT key, value FROM meta").fetchall())
        return {"built_at": float(meta["built_at"]), "stats": json.loads(meta["stats"]), "current": idx.info.get("version") == _version(ctx)}
    except (sqlite3.Error, KeyError, ValueError):
        return {}

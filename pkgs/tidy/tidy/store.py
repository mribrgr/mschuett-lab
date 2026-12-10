"""Datenhaltung: SQLite-Schema, Index-Import, Vorschauen, Entscheidungen.

Speicher-Budget: der Dienst läuft mit 256 MiB. Darum wird der Index Zeile für
Zeile gelesen und in Blöcken eingefügt; alle Ordner-Aggregate (Anzahl, Bytes,
Arten, Zeitspanne) rechnet SQLite per ``UPDATE … FROM`` Ebene für Ebene aus.
Python hält während des Imports nur die Abbildung Ordnerpfad → ID.

Jede Sammlung hat zwei eigene Tabellen ``d_<cid>`` (Ordner) und ``f_<cid>``
(Dateien). Ein Import ersetzt beide in EINER Transaktion (DROP + CREATE +
INSERT); Leser im WAL-Modus sehen bis zum COMMIT den alten Stand.
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import IO, Iterable, Iterator

from . import kinds

ID_RE = re.compile(r"^[0-9a-f]{24}$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
EFFECTIVE = ("keep", "delete", "archive", "private")  # private: nur NAS, nie iCloud (Foto-Wurzeln mit up="private")
UP_ACTIONS = ("archive", "private")  # „nach oben“ je Wurzel
MARKERS = ("later", "split")
ACTIONS = EFFECTIVE + MARKERS
TYPES = ("folder", "pile", "file")
NK = len(kinds.KINDS)

BIG_BYTES = 200 * 1000 * 1000  # „> 200 MB“
SQLITE_SOFT_HEAP = 48 * 1024 * 1024
CHUNK = 5000
MAX_LINE = 1 << 20
MAX_PREVIEW = 2 << 20  # 2 MiB je Vorschau (640 px WebP sind ~40–150 KB)
MAX_CLIP = 48 << 20  # 48 MiB je Videoclip (720p30, ≤ 20 s, meist 1–8 MB)
COPY_CHUNK = 1 << 20
RESERVED_NAMES = ("clips",)  # Unterordner im Vorschau-Verzeichnis


class HttpError(Exception):
    """Fehler mit HTTP-Status und deutscher Meldung."""

    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_epoch(s: str) -> int:
    try:
        return int(datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
    except (ValueError, TypeError):
        return 2**62  # unlesbar → gilt als „sehr jung“, schließt nichts aus


def ancestors(path: str) -> Iterator[str]:
    """Echte Vorfahren eines Pfads bis zur Wurzel '' (ohne den Pfad selbst)."""
    while path:
        i = path.rfind("/")
        path = path[:i] if i >= 0 else ""
        yield path


def split_path(p: str) -> tuple[str, str]:
    i = p.rfind("/")
    return (p[:i], p[i + 1 :]) if i >= 0 else ("", p)


def is_big(s: int, dir_bytes: int) -> bool:
    return s > BIG_BYTES and s * 4 > dir_bytes


def valid_relpath(p) -> bool:
    if not isinstance(p, str) or not p or len(p) > 4096:
        return False
    if p.startswith("/") or p.endswith("/") or "\x00" in p:
        return False
    for seg in p.split("/"):
        if seg in ("", ".", ".."):
            return False
    return True


# ── Config ────────────────────────────────────────────────────────────────────


@dataclass
class Collection:
    id: str
    owner: str
    label: str
    users: list[str]


@dataclass
class Config:
    public_url: str = ""
    collections: dict[str, Collection] = field(default_factory=dict)
    display_names: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | None) -> "Config":
        if not path:
            return cls()
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict) -> "Config":
        cols = {}
        for cid, c in (raw.get("collections") or {}).items():
            if not NAME_RE.match(cid) or cid in RESERVED_NAMES:
                raise ValueError(f"ungültiger Sammlungsname: {cid!r}")
            users = [str(u) for u in c.get("users") or []]
            owner = str(c.get("owner") or "")
            if owner and owner not in users:
                users.append(owner)
            cols[cid] = Collection(cid, owner, str(c.get("label") or cid), users)
        return cls(
            public_url=str(raw.get("public_url") or ""),
            collections=cols,
            display_names={str(k): str(v) for k, v in (raw.get("display_names") or {}).items()},
        )

    def visible(self, user: str) -> list[Collection]:
        return [c for c in self.collections.values() if user in c.users]

    def label_for(self, c: Collection, user: str) -> str:
        return "Meine Dateien" if c.owner == user else c.label


# ── Zeilen ────────────────────────────────────────────────────────────────────


class Row:
    """Eine gespeicherte Entscheidung/Markierung/Notiz."""

    __slots__ = ("id", "root", "path", "type", "kind", "action", "note", "by", "at", "suggested", "at_epoch")

    def __init__(self, id, root, path, item_type, kind, action, note, by, at, suggested):
        # Wiederkehrende Werte internieren: bei 50.000 Regeln spart das viele MiB
        self.id = id
        self.root = sys.intern(root)
        self.path = path
        self.type = sys.intern(item_type)
        self.kind = sys.intern(kind or "")
        self.action = sys.intern(action) if action is not None else None
        self.note = note
        self.by = sys.intern(by)
        self.at = sys.intern(at)
        self.suggested = int(suggested or 0)
        self.at_epoch = iso_epoch(at)

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.root, self.path, self.type, self.kind)

    @property
    def effective(self) -> bool:
        return self.action in EFFECTIVE

    def as_dict(self) -> dict:
        return {
            "action": self.action,
            "note": self.note,
            "by": self.by,
            "at": self.at,
            "suggested": bool(self.suggested),
        }

    def snap(self) -> dict:
        return {
            "action": self.action,
            "note": self.note,
            "by": self.by,
            "at": self.at,
            "suggested": self.suggested,
        }


ROW_COLS = "id, root, path, type, kind, action, note, by_user, at, suggested"


# ── Store ─────────────────────────────────────────────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS collections(
  name TEXT PRIMARY KEY,
  cid INTEGER UNIQUE NOT NULL,
  generated TEXT,
  imported TEXT,
  roots TEXT NOT NULL DEFAULT '[]',
  files INTEGER NOT NULL DEFAULT 0,
  bytes INTEGER NOT NULL DEFAULT 0,
  folders INTEGER NOT NULL DEFAULT 0,
  gen INTEGER NOT NULL DEFAULT 0,
  icloud_as_of TEXT
);
CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY,
  collection TEXT NOT NULL,
  root TEXT NOT NULL,
  path TEXT NOT NULL,
  type TEXT NOT NULL CHECK (type IN ('folder','pile','file')),
  kind TEXT NOT NULL DEFAULT '',
  action TEXT CHECK (action IS NULL OR action IN ('keep','delete','archive','private','later','split')),
  note TEXT,
  by_user TEXT NOT NULL,
  at TEXT NOT NULL,
  suggested INTEGER NOT NULL DEFAULT 0,
  UNIQUE(collection, root, path, type, kind)
);
CREATE TABLE IF NOT EXISTS undo_batches(
  id INTEGER PRIMARY KEY,
  collection TEXT NOT NULL,
  user TEXT NOT NULL,
  at TEXT NOT NULL,
  title TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS undo_batches_idx ON undo_batches(collection, user, id);
CREATE TABLE IF NOT EXISTS undo_entries(
  batch INTEGER NOT NULL,
  root TEXT NOT NULL,
  path TEXT NOT NULL,
  type TEXT NOT NULL,
  kind TEXT NOT NULL,
  old_state TEXT,
  new_state TEXT
);
CREATE INDEX IF NOT EXISTS undo_entries_idx ON undo_entries(batch);
-- Spiel: Append-only-Verlauf (im selben Schritt wie jede Entscheidung geschrieben)
CREATE TABLE IF NOT EXISTS journal(
  id INTEGER PRIMARY KEY,
  collection TEXT NOT NULL,
  user TEXT NOT NULL,
  ts INTEGER NOT NULL,
  day TEXT NOT NULL,
  action TEXT NOT NULL,
  counted INTEGER NOT NULL DEFAULT 0,
  n INTEGER NOT NULL DEFAULT 0,
  b INTEGER NOT NULL DEFAULT 0,
  type TEXT, root TEXT, path TEXT, kind TEXT,
  mmin INTEGER,
  batch INTEGER,
  undone INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS journal_user ON journal(collection, user, day);
CREATE INDEX IF NOT EXISTS journal_batch ON journal(batch) WHERE batch IS NOT NULL;
CREATE TABLE IF NOT EXISTS badges(
  collection TEXT NOT NULL,
  user TEXT NOT NULL,
  id TEXT NOT NULL,
  at TEXT NOT NULL,
  detail TEXT,
  PRIMARY KEY(collection, user, id)
);
-- Vorschläge: Ausschlüsse je Gruppe (Eintrag, Ordner, Dateiname) und Notiz/ausgeblendet je Gruppe
CREATE TABLE IF NOT EXISTS sugg_excludes(
  collection TEXT NOT NULL,
  grp TEXT NOT NULL,
  scope TEXT NOT NULL CHECK (scope IN ('item','folder','name')),
  root TEXT NOT NULL DEFAULT '',
  path TEXT NOT NULL,
  by_user TEXT NOT NULL,
  at TEXT NOT NULL,
  PRIMARY KEY(collection, grp, scope, root, path)
);
CREATE TABLE IF NOT EXISTS sugg_groups(
  collection TEXT NOT NULL,
  grp TEXT NOT NULL,
  note TEXT,
  hidden INTEGER NOT NULL DEFAULT 0,
  by_user TEXT NOT NULL,
  at TEXT NOT NULL,
  PRIMARY KEY(collection, grp)
);
CREATE TABLE IF NOT EXISTS game_values(
  collection TEXT NOT NULL,
  k TEXT NOT NULL,
  v INTEGER NOT NULL,
  PRIMARY KEY(collection, k)
);
"""

UNDO_KEEP = 200


@dataclass
class Info:
    name: str
    cid: int
    generated: str | None
    imported: str | None
    roots: list[dict]
    files: int
    bytes: int
    folders: int
    gen: int
    icloud_as_of: str | None = None

    def up_of(self, root: str) -> str:
        """Aktion für „nach oben“ in dieser Wurzel: archive (Standard) oder private."""
        for r in self.roots:
            if r["id"] == root:
                return r.get("up", "archive")
        return "archive"

    @property
    def f(self) -> str:
        return f"f_{self.cid}"

    @property
    def d(self) -> str:
        return f"d_{self.cid}"

    def root_index(self, root: str) -> int | None:
        for i, w in enumerate(self.roots):
            if w["id"] == root:
                return i
        return None

    def root_id(self, i: int) -> str:
        return self.roots[i]["id"]

    def root_label(self, i_or_id) -> str:
        if isinstance(i_or_id, int):
            return self.roots[i_or_id].get("label") or self.roots[i_or_id]["id"]
        for w in self.roots:
            if w["id"] == i_or_id:
                return w.get("label") or w["id"]
        return str(i_or_id)


class Store:
    def __init__(self, data_dir: str, config: Config, preview_dir: str | None = None):
        self.data_dir = data_dir
        self.config = config
        os.makedirs(data_dir, exist_ok=True)
        self.db_path = os.path.join(data_dir, "tidy.db")
        # Vorschauen + Clips: eigenes Volume in Produktion (ohne Backup) —
        # dort liegt NUR <c>/<id[:2]>/<id>.webp und clips/<c>/<id[:2]>/<id>.mp4.
        self.preview_root = preview_dir or os.path.join(data_dir, "previews")
        self.clip_root = os.path.join(self.preview_root, "clips")
        os.makedirs(self.preview_root, exist_ok=True)
        self.write_lock = threading.RLock()
        self._pool: queue.LifoQueue[sqlite3.Connection] = queue.LifoQueue()
        self._info_cache: dict[str, Info | None] = {}
        self._info_lock = threading.Lock()
        # Wird von cards.py genutzt: je Sammlung ein Lock + ein Kontext-Cache
        self.locks: dict[str, threading.RLock] = {c: threading.RLock() for c in config.collections}
        self.ctx_cache: dict[str, object] = {}
        self.sugg_gen: dict[str, int] = {}  # zählt Änderungen an Ausschlüssen/Gruppen (Cache-Schlüssel)
        from . import places  # spät importiert: places.py nutzt Hilfen aus diesem Modul

        with self.db() as c:
            c.executescript(SCHEMA)
            c.executescript(places.SCHEMA)
            _migrate(c)
            self._migrate(c)

    # Spalten, die nach dem ersten Release in die Index-Tabellen kamen. Ein Index-Import legt die
    # Tabellen neu an; ältere Tabellen (vor dem nächsten Sync) bekommen die Spalte hier nachgezogen,
    # sonst antwortet jede Abfrage mit "no such column" (so am 2026-11-27 nach dem Clip-Update).
    LATE_COLUMNS = {"f_": [("v", "INTEGER")]}

    def _migrate(self, c: sqlite3.Connection) -> None:
        tables = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        for prefix, cols in self.LATE_COLUMNS.items():
            for t in tables:
                if not (t.startswith(prefix) and t[len(prefix):].isdigit()):
                    continue
                have = {r[1] for r in c.execute(f"PRAGMA table_info({t})")}
                for col, typ in cols:
                    if col not in have:
                        c.execute(f"ALTER TABLE {t} ADD COLUMN {col} {typ}")

    # ── Verbindungen ─────────────────────────────────────────────────────────
    def _connect(self, cache_kib: int = 4000) -> sqlite3.Connection:
        c = sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=False, timeout=60)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA busy_timeout=60000")
        c.execute(f"PRAGMA cache_size=-{int(cache_kib)}")
        c.execute("PRAGMA temp_store=FILE")
        # Prozessweit: SQLite gibt Seiten-Caches frei, sobald es über diese Grenze
        # kommt (256-MiB-Limit des Pods; Python braucht den Rest).
        c.execute(f"PRAGMA soft_heap_limit={SQLITE_SOFT_HEAP}")
        return c

    @contextmanager
    def db(self) -> Iterator[sqlite3.Connection]:
        try:
            c = self._pool.get_nowait()
        except queue.Empty:
            c = self._connect()
        try:
            yield c
        finally:
            if c.in_transaction:
                c.rollback()
            if self._pool.qsize() < 4:
                self._pool.put(c)
            else:
                c.close()

    def close(self) -> None:
        while True:
            try:
                self._pool.get_nowait().close()
            except queue.Empty:
                return

    def lock_for(self, collection: str) -> threading.RLock:
        lk = self.locks.get(collection)
        if lk is None:
            lk = self.locks.setdefault(collection, threading.RLock())
        return lk

    # ── Sammlungs-Info ───────────────────────────────────────────────────────
    def info(self, collection: str) -> Info | None:
        with self._info_lock:
            if collection in self._info_cache:
                return self._info_cache[collection]
        with self.db() as c:
            r = c.execute(
                "SELECT name, cid, generated, imported, roots, files, bytes, folders, gen, icloud_as_of FROM collections WHERE name=?",
                (collection,),
            ).fetchone()
        inf = None
        if r and r[3]:
            inf = Info(r[0], r[1], r[2], r[3], json.loads(r[4]), r[5], r[6], r[7], r[8], r[9])
        with self._info_lock:
            self._info_cache[collection] = inf
        return inf

    def _invalidate(self, collection: str) -> None:
        with self._info_lock:
            self._info_cache.pop(collection, None)
        self.ctx_cache.pop(collection, None)

    # ── Import ───────────────────────────────────────────────────────────────
    def ingest(self, collection: str, lines: Iterable[bytes]) -> dict:
        """Index (NDJSON, schon entpackt) importieren. Ersetzt den alten Stand atomar."""
        if collection not in self.config.collections:
            raise HttpError(404, "unknown collection")
        t0 = time.monotonic()
        it = iter(lines)
        try:
            head_raw = next(it)
        except StopIteration:
            raise HttpError(400, "empty index")
        try:
            head = json.loads(head_raw)
        except ValueError:
            raise HttpError(400, "line 1: not JSON")
        if not isinstance(head, dict) or head.get("v") != 1:
            raise HttpError(400, "line 1: header with v=1 expected")
        if head.get("collection") != collection:
            raise HttpError(400, "line 1: collection does not match the URL")
        generated = head.get("generated")
        if not isinstance(generated, str) or len(generated) > 40:
            raise HttpError(400, "line 1: 'generated' missing")
        roots = head.get("roots")
        if not isinstance(roots, list) or not roots or len(roots) > 32:
            raise HttpError(400, "line 1: 'roots' missing")
        rl = []
        ridx: dict[str, int] = {}
        for w in roots:
            if not isinstance(w, dict) or not isinstance(w.get("id"), str) or not NAME_RE.match(w["id"]):
                raise HttpError(400, "line 1: invalid root")
            if w["id"] in ridx:
                raise HttpError(400, "line 1: duplicate root")
            up = w.get("up", "archive")
            if up not in UP_ACTIONS:
                raise HttpError(400, "line 1: root 'up' must be 'archive' or 'private'")
            ridx[w["id"]] = len(rl)
            rl.append({"id": w["id"], "label": str(w.get("label") or w["id"])[:80], "path": str(w.get("path") or "")[:512], "up": up})
        icloud_as_of = head.get("icloudAsOf")
        if icloud_as_of is not None and (not isinstance(icloud_as_of, str) or len(icloud_as_of) > 40):
            raise HttpError(400, "line 1: 'icloudAsOf' must be an ISO date string")

        # Sammlungs-Lock: kein Kartenaufbau während des Imports; den Entscheidungs-
        # Kontext vorher freigeben (er wird danach aus der DB neu aufgebaut).
        with self.lock_for(collection), self.write_lock:
            self.ctx_cache.pop(collection, None)
            c = self._connect(cache_kib=16000)
            try:
                stats = self._ingest_tx(c, collection, generated, rl, ridx, it, icloud_as_of)
            finally:
                c.close()
            self._invalidate(collection)
        removed = self.cleanup_previews(collection)
        stats["previews_removed"] = removed
        stats["clips_removed"] = self.cleanup_clips(collection)
        stats["duration_s"] = round(time.monotonic() - t0, 2)
        return stats

    def _ingest_tx(self, c, collection, generated, rl, ridx, it, icloud_as_of=None) -> dict:
        c.execute("BEGIN IMMEDIATE")
        try:
            r = c.execute("SELECT cid FROM collections WHERE name=?", (collection,)).fetchone()
            if r:
                cid = r[0]
            else:
                cid = (c.execute("SELECT coalesce(max(cid),0)+1 FROM collections").fetchone()[0])
                c.execute("INSERT INTO collections(name, cid) VALUES (?,?)", (collection, cid))
            from . import places

            D, F, G = f"d_{cid}", f"f_{cid}", f"g_{cid}"
            c.execute(f"DROP TABLE IF EXISTS {F}")
            c.execute(f"DROP TABLE IF EXISTS {D}")
            c.execute(f"DROP TABLE IF EXISTS {G}")
            c.execute(places.g_table_sql(G))
            gbuf: list[tuple] = []
            kcols = ", ".join(f"kn{i} INTEGER NOT NULL DEFAULT 0, kb{i} INTEGER NOT NULL DEFAULT 0" for i in range(NK))
            c.execute(
                f"""CREATE TABLE {D}(
                  id INTEGER PRIMARY KEY, w INTEGER NOT NULL, parent INTEGER, path TEXT NOT NULL,
                  name TEXT NOT NULL, depth INTEGER NOT NULL, empty INTEGER NOT NULL DEFAULT 0,
                  dm INTEGER, nsub INTEGER NOT NULL DEFAULT 0,
                  nd INTEGER NOT NULL DEFAULT 0, bd INTEGER NOT NULL DEFAULT 0,
                  n INTEGER NOT NULL DEFAULT 0, b INTEGER NOT NULL DEFAULT 0,
                  mmin INTEGER, mmax INTEGER, has_empty INTEGER NOT NULL DEFAULT 0,
                  {kcols}, samples TEXT,
                  ni INTEGER NOT NULL DEFAULT 0, ndi INTEGER NOT NULL DEFAULT 0)"""
            )
            c.execute(
                f"""CREATE TABLE {F}(
                  id INTEGER PRIMARY KEY, dir INTEGER NOT NULL, name TEXT NOT NULL,
                  s INTEGER NOT NULL, m INTEGER NOT NULL, k INTEGER NOT NULL,
                  t TEXT, x TEXT, dk INTEGER, v INTEGER, i INTEGER)"""
            )
            c.execute(f"CREATE UNIQUE INDEX {F}_dir ON {F}(dir, name)")

            dirs: dict[str, int] = {}
            dir_buf: list[tuple] = []
            empty_ids: list[tuple[int, int]] = []
            next_dir = [0]

            def ensure_dir(w: int, path: str) -> int:
                key = f"{w}\x00{path}"
                did = dirs.get(key)
                if did is not None:
                    return did
                if path:
                    par_path, name = split_path(path)
                    parent = ensure_dir(w, par_path)
                    depth = path.count("/") + 1
                else:
                    parent, name, depth = None, "", 0
                next_dir[0] += 1
                did = next_dir[0]
                dirs[key] = did
                dir_buf.append((did, w, parent, path, name, depth))
                if len(dir_buf) >= CHUNK:
                    flush_dirs()
                return did

            def flush_dirs():
                c.executemany(f"INSERT INTO {D}(id, w, parent, path, name, depth) VALUES (?,?,?,?,?,?)", dir_buf)
                dir_buf.clear()

            for i in range(len(rl)):
                ensure_dir(i, "")

            buf: list[tuple] = []

            def insert_files(rows: list[tuple]) -> None:
                try:
                    c.executemany(ins, rows)
                except sqlite3.IntegrityError:
                    raise HttpError(400, "duplicate path in index")
                rows.clear()

            n_files = 0
            n_bytes = 0
            fid = 0
            classify = kinds.classify
            kidx = kinds.KIND_INDEX
            sys_k = kidx["system"]
            loads = json.loads
            blake = hashlib.blake2b
            ins = f"INSERT INTO {F}(id, dir, name, s, m, k, t, x, dk, v, i) VALUES (?,?,?,?,?,?,?,?,?,?,?)"
            lineno = 1
            for raw in it:
                lineno += 1
                if len(raw) > MAX_LINE:
                    raise HttpError(400, f"line {lineno}: too long")
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    o = loads(raw)
                except ValueError:
                    raise HttpError(400, f"line {lineno}: not JSON")
                if not isinstance(o, dict):
                    raise HttpError(400, f"line {lineno}: object expected")
                w = ridx.get(o.get("r"))
                if w is None:
                    raise HttpError(400, f"line {lineno}: unknown root")
                p = o.get("p")
                if not valid_relpath(p):
                    raise HttpError(400, f"line {lineno}: invalid path")
                m = o.get("m", 0)
                if not isinstance(m, int) or isinstance(m, bool):
                    raise HttpError(400, f"line {lineno}: 'm' must be an integer")
                if o.get("d") == 1:
                    did = ensure_dir(w, p)
                    empty_ids.append((m, did))
                    continue
                s = o.get("s")
                if not isinstance(s, int) or isinstance(s, bool) or s < 0:
                    raise HttpError(400, f"line {lineno}: 's' missing")
                t = o.get("t")
                if t is not None and (not isinstance(t, str) or not ID_RE.match(t)):
                    raise HttpError(400, f"line {lineno}: invalid preview id")
                v = o.get("v")
                if v is not None:
                    if v != 1 or isinstance(v, bool):
                        raise HttpError(400, f"line {lineno}: 'v' must be 1")
                    if t is None:
                        raise HttpError(400, f"line {lineno}: 'v' requires 't'")
                ic = o.get("i")  # 1 = in der iCloud-Mediathek, 2 = in einem geteilten Album
                if ic is not None and (ic not in (1, 2) or isinstance(ic, bool)):
                    raise HttpError(400, f"line {lineno}: 'i' must be 1 or 2")
                x = o.get("x")
                if x is not None:
                    if not isinstance(x, str):
                        raise HttpError(400, f"line {lineno}: 'x' must be a string")
                    x = x[:400]
                dpath, name = split_path(p)
                did = ensure_dir(w, dpath)
                k = kidx[classify(name)]
                dk = None
                if s > 0 and k != sys_k:
                    h = blake(f"{name.lower()}\x00{s}".encode("utf-8", "surrogatepass"), digest_size=8).digest()
                    dk = int.from_bytes(h, "big", signed=True)
                fid += 1
                buf.append((fid, did, name, s, m, k, t, x, dk, v, ic))
                if "g" in o:  # Ort/Zeit (Orte ergänzen); Unbrauchbares fällt still weg
                    grow = places.parse_g(fid, o["g"])
                    if grow:
                        gbuf.append(grow)
                n_files += 1
                n_bytes += s
                if len(buf) >= CHUNK:
                    insert_files(buf)
                if len(gbuf) >= CHUNK:
                    c.executemany(f"INSERT INTO {G}({places.G_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", gbuf)
                    gbuf.clear()
            if buf:
                insert_files(buf)
            if gbuf:
                c.executemany(f"INSERT INTO {G}({places.G_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", gbuf)
                gbuf.clear()
            c.execute(f"CREATE INDEX {G}_a ON {G}(a)")
            if dir_buf:
                flush_dirs()
            n_dirs = len(dirs)
            dirs.clear()
            if empty_ids:
                c.executemany(f"UPDATE {D} SET empty=1, dm=? WHERE id=?", empty_ids)
            empty_ids.clear()

            self._aggregate(c, D, F)
            clash = c.execute(
                f"SELECT d.path FROM {D} d JOIN {F} f ON f.dir = d.parent AND f.name = d.name LIMIT 1"
            ).fetchone()
            if clash:
                raise HttpError(400, "path is both a file and a folder")

            c.execute(
                "UPDATE collections SET generated=?, imported=?, roots=?, files=?, bytes=?, folders=?, gen=gen+1, icloud_as_of=? WHERE name=?",
                (generated, now_iso(), json.dumps(rl, ensure_ascii=False), n_files, n_bytes, n_dirs, icloud_as_of, collection),
            )
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
        try:
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        return {"ok": True, "files": n_files, "bytes": n_bytes, "folders": n_dirs}

    def _aggregate(self, c, D: str, F: str) -> None:
        # Indizes für die Abfragen der Oberfläche
        c.execute(f"CREATE UNIQUE INDEX {D}_path ON {D}(w, path)")
        c.execute(f"CREATE INDEX {D}_parent ON {D}(parent, b)")
        c.execute(f"CREATE INDEX {F}_t ON {F}(t) WHERE t IS NOT NULL")
        c.execute(f"CREATE INDEX {F}_sys ON {F}(dir) WHERE k = {kinds.KIND_INDEX['system']}")
        c.execute(f"CREATE INDEX {F}_inst ON {F}(dir) WHERE k = {kinds.KIND_INDEX['installer']}")
        c.execute(f"CREATE INDEX {F}_null ON {F}(dir) WHERE s = 0")
        # Duplikat-Schlüssel: nur Gruppen mit ≥ 2 Mitgliedern behalten
        c.execute(f"CREATE INDEX {F}_dk ON {F}(dk) WHERE dk IS NOT NULL")
        c.execute("DROP TABLE IF EXISTS temp.dupk")
        c.execute(f"CREATE TEMP TABLE dupk AS SELECT dk FROM {F} WHERE dk IS NOT NULL GROUP BY dk HAVING count(*) > 1")
        c.execute("CREATE UNIQUE INDEX temp.dupk_i ON dupk(dk)")
        c.execute(f"UPDATE {F} SET dk = NULL WHERE dk IS NOT NULL AND dk NOT IN (SELECT dk FROM temp.dupk)")
        c.execute("DROP TABLE temp.dupk")

        # direkte Aggregate
        ksel = ", ".join(
            f"sum(k={i}) AS kn{i}, sum(CASE WHEN k={i} THEN s ELSE 0 END) AS kb{i}" for i in range(NK)
        )
        kset = ", ".join(f"kn{i}=a.kn{i}, kb{i}=a.kb{i}" for i in range(NK))
        c.execute(
            f"""UPDATE {D} SET nd=a.n, bd=a.b, n=a.n, b=a.b, mmin=a.mi, mmax=a.ma, has_empty=a.z, ndi=a.ni, ni=a.ni, {kset}
                FROM (SELECT dir, count(*) AS n, sum(s) AS b, min(m) AS mi, max(m) AS ma, max(s=0) AS z,
                             sum(i IS NOT NULL) AS ni, {ksel}
                      FROM {F} GROUP BY dir) AS a
                WHERE {D}.id = a.dir"""
        )
        c.execute(
            f"""UPDATE {D} SET nsub=a.c FROM (SELECT parent, count(*) AS c FROM {D}
                WHERE parent IS NOT NULL GROUP BY parent) AS a WHERE {D}.id = a.parent"""
        )
        # „leer“ nur, wenn wirklich nichts darin liegt
        c.execute(f"UPDATE {D} SET empty=0 WHERE empty=1 AND (nd > 0 OR nsub > 0)")
        c.execute(f"UPDATE {D} SET has_empty=1 WHERE empty=1")
        c.execute(f"UPDATE {D} SET mmin=dm, mmax=dm WHERE empty=1 AND dm IS NOT NULL")
        c.execute(f"CREATE INDEX {D}_leer ON {D}(id) WHERE empty = 1")
        c.execute(f"CREATE INDEX {D}_depth ON {D}(depth)")

        maxd = c.execute(f"SELECT coalesce(max(depth),0) FROM {D}").fetchone()[0]
        ksum = ", ".join(f"sum(kn{i}) AS kn{i}, sum(kb{i}) AS kb{i}" for i in range(NK))
        kadd = ", ".join(f"kn{i}={D}.kn{i}+a.kn{i}, kb{i}={D}.kb{i}+a.kb{i}" for i in range(NK))
        for depth in range(maxd, 0, -1):
            c.execute(
                f"""UPDATE {D} SET n={D}.n+a.n, b={D}.b+a.b, ni={D}.ni+a.ni,
                      mmin=min(coalesce({D}.mmin, a.mi), coalesce(a.mi, {D}.mmin)),
                      mmax=max(coalesce({D}.mmax, a.ma), coalesce(a.ma, {D}.mmax)),
                      has_empty=max({D}.has_empty, a.z), {kadd}
                    FROM (SELECT parent, sum(n) AS n, sum(b) AS b, sum(ni) AS ni, min(mmin) AS mi, max(mmax) AS ma,
                                 max(has_empty) AS z, {ksum}
                          FROM {D} WHERE depth=? GROUP BY parent) AS a
                    WHERE {D}.id = a.parent""",
                (depth,),
            )
        self._samples(c, D, F, maxd)

    def _samples(self, c, D: str, F: str, maxd: int) -> None:
        """Bis zu 9 Vorschau-IDs je Ordner, verteilt über Kinder (größte zuerst)."""
        direct: dict[int, list[str]] = {}
        cur_dir = None
        cur: list[str] = []

        def take(lst: list[str], k: int = 9) -> list[str]:
            if len(lst) <= k:
                return list(lst)
            step = len(lst) / k
            return [lst[int(i * step)] for i in range(k)]

        for did, t in c.execute(f"SELECT dir, t FROM {F} WHERE t IS NOT NULL ORDER BY dir, m, name"):
            if did != cur_dir:
                if cur:
                    direct[cur_dir] = take(cur)
                cur_dir, cur = did, []
            cur.append(t)
        if cur:
            direct[cur_dir] = take(cur)
        del cur

        done: dict[int, list[str]] = {}
        out: list[tuple[str, int]] = []

        def merge(parent: int, kids: list[list[str]]) -> list[str]:
            own = direct.get(parent)
            lists = ([own] if own else []) + [k for k in kids if k]
            res: list[str] = []
            i = 0
            while len(res) < 9:
                added = False
                for lst in lists:
                    if i < len(lst):
                        res.append(lst[i])
                        added = True
                        if len(res) >= 9:
                            break
                if not added:
                    break
                i += 1
            return res

        for depth in range(maxd, -1, -1):
            level: dict[int, list[str]] = {}
            # Kinder dieser Ebene, je Elternteil nach Größe absteigend
            rows = c.execute(f"SELECT id, parent FROM {D} WHERE depth=? ORDER BY parent, b DESC", (depth,))
            groups: dict[int | None, list[int]] = {}
            for did, parent in rows:
                groups.setdefault(parent, []).append(did)
            for parent, kids in groups.items():
                for did in kids:
                    s = done.pop(did, None)
                    if s is None:
                        s = direct.get(did, [])
                        if len(s) > 9:
                            s = s[:9]
                    if s:
                        out.append((",".join(s), did))
                    if parent is not None:
                        level.setdefault(parent, []).append(s)
            groups.clear()
            for parent, kid_lists in level.items():
                done[parent] = merge(parent, kid_lists)
            if len(out) >= CHUNK:
                c.executemany(f"UPDATE {D} SET samples=? WHERE id=?", out)
                out.clear()
        if out:
            c.executemany(f"UPDATE {D} SET samples=? WHERE id=?", out)

    # ── Vorschauen ───────────────────────────────────────────────────────────
    def preview_dir(self, collection: str) -> str:
        if collection not in self.config.collections:
            raise HttpError(404, "unknown collection")
        return os.path.join(self.preview_root, collection)

    def preview_path(self, collection: str, pid: str) -> str | None:
        if not ID_RE.match(pid or ""):
            return None
        return os.path.join(self.preview_dir(collection), pid[:2], pid + ".webp")

    def list_previews(self, collection: str) -> Iterator[str]:
        return _list_ids(self.preview_dir(collection), ".webp")

    def _known_ids(self, collection: str, ids: list[str], clips: bool = False) -> set[str]:
        """IDs aus ``ids``, die im aktuellen Index als Vorschau (bzw. mit Clip, v=1) vorkommen."""
        inf = self.info(collection)
        if not inf or not ids:
            return set()
        known: set[str] = set()
        extra = " AND v=1" if clips else ""
        with self.db() as c:
            for i in range(0, len(ids), 500):
                part = ids[i : i + 500]
                q = f"SELECT DISTINCT t FROM {inf.f} WHERE t IN ({','.join('?' * len(part))}){extra}"
                known.update(r[0] for r in c.execute(q, part))
        return known

    def cleanup_previews(self, collection: str) -> int:
        """Vorschauen löschen, deren ID im aktuellen Index nicht mehr vorkommt."""
        return self._cleanup(collection, self.preview_dir(collection), ".webp", clips=False)

    def _cleanup(self, collection: str, base: str, ext: str, clips: bool) -> int:
        removed = 0
        batch: list[str] = []

        def flush():
            nonlocal removed
            known = self._known_ids(collection, batch, clips=clips)
            for pid in batch:
                if pid not in known:
                    try:
                        os.remove(os.path.join(base, pid[:2], pid + ext))
                        removed += 1
                    except FileNotFoundError:
                        pass
            batch.clear()

        # erst vollständig auflisten, dann löschen (kein Löschen während listdir)
        for pid in list(_list_ids(base, ext)):
            batch.append(pid)
            if len(batch) >= 2000:
                flush()
        if batch:
            flush()
        # leere Unterordner aufräumen
        if os.path.isdir(base):
            for sub in os.listdir(base):
                p = os.path.join(base, sub)
                if len(sub) == 2 and os.path.isdir(p) and not os.listdir(p):
                    try:
                        os.rmdir(p)
                    except OSError:
                        pass
        return removed

    # ── Videoclips ───────────────────────────────────────────────────────────
    def clip_dir(self, collection: str) -> str:
        if collection not in self.config.collections:
            raise HttpError(404, "unknown collection")
        return os.path.join(self.clip_root, collection)

    def clip_path(self, collection: str, cid: str) -> str | None:
        if not ID_RE.match(cid or ""):
            return None
        return os.path.join(self.clip_dir(collection), cid[:2], cid + ".mp4")

    def list_clips(self, collection: str) -> Iterator[str]:
        return _list_ids(self.clip_dir(collection), ".mp4")

    def cleanup_clips(self, collection: str) -> int:
        """Clips löschen, deren ID im aktuellen Index nicht (mehr) mit v=1 vorkommt."""
        return self._cleanup(collection, self.clip_dir(collection), ".mp4", clips=True)

    def add_clips_tar(self, collection: str, fileobj: IO[bytes]) -> int:
        """Tar mit Einträgen ``<id>.mp4`` übernehmen — alles oder nichts.

        Jeder Eintrag wird in 1-MiB-Stücken auf die Platte gestreamt (nie ganz im
        Speicher); geprüft werden Name, Größe (≤ 48 MiB) und die MP4-Signatur
        (``ftyp`` ab Byte 4). Erst wenn alle IDs im Index mit v=1 stehen, werden
        die Dateien an ihren Platz verschoben.
        """
        base = self.clip_dir(collection)
        if not self.info(collection):
            raise HttpError(409, "no index for this collection yet")
        os.makedirs(base, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix=".upload-", dir=base)
        staged: list[str] = []
        try:
            try:
                tf = tarfile.open(fileobj=fileobj, mode="r|")
            except tarfile.TarError:
                raise HttpError(400, "not a valid tar")
            with tf:
                try:
                    for ti in tf:
                        name = ti.name
                        if name.startswith("./"):
                            name = name[2:]
                        if not ti.isfile():
                            raise HttpError(400, f"only regular files allowed: {name[:80]!r}")
                        if not name.endswith(".mp4") or not ID_RE.match(name[:-4]):
                            raise HttpError(400, f"invalid name: {name[:80]!r}")
                        if ti.size > MAX_CLIP:
                            raise HttpError(400, f"too large: {name}")
                        cid = name[:-4]
                        fh = tf.extractfile(ti)
                        head = fh.read(12) if fh else b""
                        if len(head) < 12 or head[4:8] != b"ftyp":
                            raise HttpError(400, f"not an MP4: {name}")
                        size = len(head)
                        with open(os.path.join(tmp, cid), "wb") as out:
                            out.write(head)
                            while True:
                                chunk = fh.read(COPY_CHUNK)
                                if not chunk:
                                    break
                                size += len(chunk)
                                if size > MAX_CLIP:
                                    raise HttpError(400, f"too large: {name}")
                                out.write(chunk)
                        staged.append(cid)
                except tarfile.TarError:
                    raise HttpError(400, "tar is corrupt")
            if staged:
                known = self._known_ids(collection, staged, clips=True)
                unknown = [p for p in staged if p not in known]
                if unknown:
                    raise HttpError(400, f"{len(unknown)} clip id(s) not in the index with v:1, e.g. {unknown[0]}")
            for cid in staged:
                d = os.path.join(base, cid[:2])
                os.makedirs(d, exist_ok=True)
                os.replace(os.path.join(tmp, cid), os.path.join(d, cid + ".mp4"))
            return len(staged)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def add_previews_tar(self, collection: str, fileobj: IO[bytes]) -> int:
        """Tar mit Einträgen ``<id>.webp`` übernehmen — alles oder nichts."""
        base = self.preview_dir(collection)
        if not self.info(collection):
            raise HttpError(409, "no index for this collection yet")
        os.makedirs(base, exist_ok=True)
        tmp = tempfile.mkdtemp(prefix=".upload-", dir=base)
        staged: list[str] = []
        try:
            try:
                tf = tarfile.open(fileobj=fileobj, mode="r|")
            except tarfile.TarError:
                raise HttpError(400, "not a valid tar")
            with tf:
                try:
                    for ti in tf:
                        name = ti.name
                        if name.startswith("./"):
                            name = name[2:]
                        if not ti.isfile():
                            raise HttpError(400, f"only regular files allowed: {name[:80]!r}")
                        if not name.endswith(".webp") or not ID_RE.match(name[:-5]):
                            raise HttpError(400, f"invalid name: {name[:80]!r}")
                        if ti.size > MAX_PREVIEW:
                            raise HttpError(400, f"too large: {name}")
                        fh = tf.extractfile(ti)
                        data = fh.read(MAX_PREVIEW + 1) if fh else b""
                        if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
                            raise HttpError(400, f"not a WebP: {name}")
                        pid = name[:-5]
                        with open(os.path.join(tmp, pid), "wb") as out:
                            out.write(data)
                        staged.append(pid)
                except tarfile.TarError:
                    raise HttpError(400, "tar is corrupt")
            if staged:
                known = self._known_ids(collection, staged)
                unknown = [p for p in staged if p not in known]
                if unknown:
                    raise HttpError(400, f"{len(unknown)} unknown preview id(s), e.g. {unknown[0]}")
            for pid in staged:
                d = os.path.join(base, pid[:2])
                os.makedirs(d, exist_ok=True)
                os.replace(os.path.join(tmp, pid), os.path.join(d, pid + ".webp"))
            return len(staged)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # ── Abfragen auf dem Index ───────────────────────────────────────────────
    DIR_COLS = "id, w, parent, path, name, depth, empty, nsub, nd, bd, n, b, mmin, mmax, has_empty, samples, ni, ndi"

    def dir_by_path(self, c, inf: Info, w: int, path: str):
        return c.execute(f"SELECT {self.DIR_COLS} FROM {inf.d} WHERE w=? AND path=?", (w, path)).fetchone()

    def dir_by_id(self, c, inf: Info, did: int):
        return c.execute(f"SELECT {self.DIR_COLS} FROM {inf.d} WHERE id=?", (did,)).fetchone()

    def children(self, c, inf: Info, did: int) -> list:
        return c.execute(
            f"SELECT {self.DIR_COLS} FROM {inf.d} WHERE parent=? ORDER BY b DESC, name", (did,)
        ).fetchall()

    def kinds_of(self, c, inf: Info, did: int) -> list[tuple[str, int, int]]:
        cols = ", ".join(f"kn{i}, kb{i}" for i in range(NK))
        r = c.execute(f"SELECT {cols} FROM {inf.d} WHERE id=?", (did,)).fetchone()
        out = []
        if r:
            for i in range(NK):
                if r[2 * i]:
                    out.append((kinds.KINDS[i], r[2 * i], r[2 * i + 1]))
        out.sort(key=lambda x: -x[2])
        return out

    FILE_COLS = "id, dir, name, s, m, k, t, v, i"

    def direct_files(self, c, inf: Info, did: int) -> list:
        return c.execute(f"SELECT {self.FILE_COLS} FROM {inf.f} WHERE dir=?", (did,)).fetchall()

    def file_by_path(self, c, inf: Info, w: int, path: str):
        dpath, name = split_path(path)
        d = self.dir_by_path(c, inf, w, dpath)
        if not d:
            return None, None
        f = c.execute(f"SELECT {self.FILE_COLS}, x FROM {inf.f} WHERE dir=? AND name=?", (d[0], name)).fetchone()
        return d, f

    # ── Entscheidungen ───────────────────────────────────────────────────────
    def load_rows(self, collection: str) -> list[Row]:
        with self.db() as c:
            return [Row(*r) for r in c.execute(f"SELECT {ROW_COLS} FROM decisions WHERE collection=?", (collection,))]

    def get_row(self, c, collection: str, key) -> Row | None:
        r = c.execute(
            f"SELECT {ROW_COLS} FROM decisions WHERE collection=? AND root=? AND path=? AND type=? AND kind=?",
            (collection, *key),
        ).fetchone()
        return Row(*r) if r else None

    @staticmethod
    def _row_for(key, new: dict | None) -> Row | None:
        if new is None or (new.get("action") is None and not new.get("note")):
            return None
        return Row(0, *key, new.get("action"), new.get("note"), new["by"], new["at"], int(new.get("suggested") or 0))

    _UPSERT = """INSERT INTO decisions(collection, root, path, type, kind, action, note, by_user, at, suggested)
                 VALUES (?,?,?,?,?,?,?,?,?,?)
                 ON CONFLICT(collection, root, path, type, kind) DO UPDATE SET
                   action=excluded.action, note=excluded.note, by_user=excluded.by_user, at=excluded.at,
                   suggested=excluded.suggested"""
    _DELETE = "DELETE FROM decisions WHERE collection=? AND root=? AND path=? AND type=? AND kind=?"

    def _apply_rows(self, c, collection: str, pairs: list[tuple[tuple, Row | None]]) -> None:
        ups, dels = [], []
        for key, row in pairs:
            if row is None:
                dels.append((collection, *key))
            else:
                ups.append((collection, *key, row.action, row.note, row.by, row.at, row.suggested))
        if dels:
            c.executemany(self._DELETE, dels)
        if ups:
            c.executemany(self._UPSERT, ups)

    def write_changes(self, collection: str, user: str, changes: Iterable[tuple[tuple, dict | None]],
                      title: str | None, old_of=None, on_chunk=None, after=None) -> tuple[int, int | None, list]:
        """Zeilen setzen/löschen, blockweise (1000) in EINER Transaktion.

        ``changes``: Iterable von (key, neu-dict oder None) — darf ein Generator
        sein, damit „Alle übernehmen“ mit 50.000 Regeln nicht alles auf einmal
        im Speicher hält. ``old_of(key)`` liefert den alten Stand (Standard:
        aus der DB), ``on_chunk([(alt, neu)])`` wird je Block aufgerufen (der
        Kontext führt sich so after). Mit ``titel`` entsteht EIN Rückgängig-
        Eintrag für alles. Rückgabe: (Anzahl, Rückgängig-ID, Paare des letzten Blocks).
        """
        n = 0
        uid = None
        last: list = []
        with self.write_lock, self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                if title is not None:
                    uid = c.execute(
                        "INSERT INTO undo_batches(collection, user, at, title) VALUES (?,?,?,?)",
                        (collection, user, now_iso(), title),
                    ).lastrowid
                buf: list = []

                def flush():
                    nonlocal last
                    pairs, writes, entries = [], [], []
                    for key, new in buf:
                        old = old_of(key) if old_of else self.get_row(c, collection, key)
                        row = self._row_for(key, new)
                        writes.append((key, row))
                        pairs.append((old, row))
                        if uid is not None:
                            entries.append((uid, *key, _dump(old), _dump(row)))
                    self._apply_rows(c, collection, writes)
                    if entries:
                        c.executemany(
                            "INSERT INTO undo_entries(batch, root, path, type, kind, old_state, new_state) VALUES (?,?,?,?,?,?,?)",
                            entries,
                        )
                    if on_chunk:
                        on_chunk(pairs)
                    last = pairs
                    buf.clear()

                for item in changes:
                    buf.append(item)
                    n += 1
                    if len(buf) >= 1000:
                        flush()
                if buf:
                    flush()
                if after is not None and n:
                    after(c, uid)  # z. B. Verlauf-Zeile — gleiche Transaktion
                if uid is not None:
                    if n == 0:
                        c.execute("DELETE FROM undo_batches WHERE id=?", (uid,))
                        uid = None
                    else:
                        _prune_undo(c, collection, user)
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                self.ctx_cache.pop(collection, None)  # Kontext evtl. halb nachgeführt → neu laden
                raise
        return n, uid, last

    # ── Vorschläge: Ausschlüsse, Notiz, ausgeblendet ─────────────────────────
    def sugg_state(self, collection: str) -> dict:
        """Ausschlüsse und Gruppen-Zustand einer Sammlung (kleine Tabellen)."""
        with self.db() as c:
            ex = [
                {"grp": g, "scope": sc, "root": r, "path": p, "by": b, "at": a}
                for g, sc, r, p, b, a in c.execute(
                    "SELECT grp, scope, root, path, by_user, at FROM sugg_excludes WHERE collection=? ORDER BY at, rowid", (collection,)
                )
            ]
            groups = {
                g: {"note": n, "hidden": bool(h), "by": b, "at": a}
                for g, n, h, b, a in c.execute("SELECT grp, note, hidden, by_user, at FROM sugg_groups WHERE collection=?", (collection,))
            }
        return {"excludes": ex, "groups": groups, "gen": self.sugg_gen.get(collection, 0)}

    def sugg_change(self, collection: str, user: str, ops: list[tuple], title: str | None) -> int:
        """Ausschlüsse setzen/aufheben bzw. Gruppen-Zustand ändern — in EINER
        Transaktion; mit ``title`` als EIN Rückgängig-Schritt.

        ops: ("exclude", grp, scope, root, path, on) | ("group", grp, {"note"?: …, "hidden"?: …})
        """
        n = 0
        with self.write_lock, self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                uid = None
                if title is not None:
                    uid = c.execute(
                        "INSERT INTO undo_batches(collection, user, at, title) VALUES (?,?,?,?)", (collection, user, now_iso(), title)
                    ).lastrowid
                for op in ops:
                    if op[0] == "exclude":
                        _, grp, scope, root, path, on = op
                        had = c.execute(
                            "SELECT 1 FROM sugg_excludes WHERE collection=? AND grp=? AND scope=? AND root=? AND path=?",
                            (collection, grp, scope, root, path),
                        ).fetchone() is not None
                        if on == had:
                            continue
                        _set_exclude(c, collection, grp, scope, root, path, on, user)
                        if uid is not None:
                            c.execute(
                                "INSERT INTO undo_entries(batch, root, path, type, kind, old_state, new_state) VALUES (?,?,?,?,?,?,?)",
                                (uid, root, path, "sx", f"{grp}\x1f{scope}", "1" if had else None, "1" if on else None),
                            )
                    else:
                        _, grp, fields = op
                        old = _group_row(c, collection, grp)
                        new = dict(old or {"note": None, "hidden": False})
                        new.update(fields)
                        if old is not None and old["note"] == new["note"] and old["hidden"] == new["hidden"]:
                            continue
                        _set_group(c, collection, grp, new, user)
                        if uid is not None:
                            c.execute(
                                "INSERT INTO undo_entries(batch, root, path, type, kind, old_state, new_state) VALUES (?,?,?,?,?,?,?)",
                                (uid, "", grp, "sg", "", json.dumps(old) if old else None, json.dumps(new)),
                            )
                    n += 1
                if uid is not None:
                    if n == 0:
                        c.execute("DELETE FROM undo_batches WHERE id=?", (uid,))
                    else:
                        _prune_undo(c, collection, user)
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        if n:
            self.sugg_gen[collection] = self.sugg_gen.get(collection, 0) + 1
        return n

    def undo_depth(self, collection: str, user: str) -> int:
        with self.db() as c:
            return c.execute("SELECT count(*) FROM undo_batches WHERE collection=? AND user=?", (collection, user)).fetchone()[0]

    def pop_undo(self, collection: str, user: str, old_of=None, on_chunk=None) -> tuple[str, int, list] | None:
        """Letzten Stapel des Nutzers zurücknehmen (blockweise). Zeilen, die
        inzwischen jemand anderes geändert hat, bleiben unangetastet. Notizen
        bleiben immer erhalten. Rückgabe: (Titel, Anzahl, bis zu 50 Schlüssel)."""
        with self.write_lock, self.db() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                r = c.execute(
                    "SELECT id, title FROM undo_batches WHERE collection=? AND user=? ORDER BY id DESC LIMIT 1",
                    (collection, user),
                ).fetchone()
                if not r:
                    c.execute("ROLLBACK")
                    return None
                uid, title = r
                n = 0
                special = 0
                keys: list = []
                cur = c.cursor()
                cur.execute(
                    "SELECT root, path, type, kind, old_state, new_state FROM undo_entries WHERE batch=? ORDER BY rowid DESC", (uid,)
                )
                while True:
                    chunk = cur.fetchmany(1000)
                    if not chunk:
                        break
                    pairs, writes = [], []
                    for w, p, item_type, kind, before_s, after_s in chunk:
                        if item_type == "sx":  # Ausschluss eines Vorschlags
                            grp, scope = kind.split("\x1f", 1)
                            _set_exclude(c, collection, grp, scope, w, p, bool(before_s), user)
                            special += 1
                            continue
                        if item_type == "sg":  # Gruppen-Zustand (ausgeblendet)
                            before = json.loads(before_s) if before_s else {"note": None, "hidden": False}
                            now_g = _group_row(c, collection, p)
                            if now_g is not None:
                                before["note"] = now_g["note"]  # Notizen bleiben (wie bei Entscheidungen)
                            _set_group(c, collection, p, before, user)
                            special += 1
                            continue
                        key = (w, p, item_type, kind)
                        now = old_of(key) if old_of else self.get_row(c, collection, key)
                        after = json.loads(after_s) if after_s else None
                        if not _same_decision(now, after):
                            continue
                        before = json.loads(before_s) if before_s else None
                        if before is None:
                            new = None
                            if now is not None and now.note:
                                new = {"action": None, "note": now.note, "by": now.by, "at": now.at}
                        else:
                            new = dict(before)
                            new["note"] = now.note if now is not None else before.get("note")
                        row = self._row_for(key, new)
                        writes.append((key, row))
                        pairs.append((now, row))
                        if len(keys) < 50:
                            keys.append(list(key))
                    self._apply_rows(c, collection, writes)
                    n += len(writes)
                    if on_chunk and pairs:
                        on_chunk(pairs)
                n += special
                c.execute("DELETE FROM undo_entries WHERE batch=?", (uid,))
                c.execute("DELETE FROM undo_batches WHERE id=?", (uid,))
                # Verlauf: die Zählung dieses Schritts zurücknehmen (Zeile bleibt, append-only)
                c.execute("UPDATE journal SET undone=1 WHERE batch=?", (uid,))
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                self.ctx_cache.pop(collection, None)
                raise
        if special:
            self.sugg_gen[collection] = self.sugg_gen.get(collection, 0) + 1
        return title, n, keys


def _dump(row: Row | None) -> str | None:
    return json.dumps(row.snap(), ensure_ascii=False, separators=(",", ":")) if row is not None else None


def _same_decision(cur: Row | None, snap: dict | None) -> bool:
    if snap is None or snap.get("action") is None:
        return cur is None or cur.action is None
    if cur is None:
        return False
    return cur.action == snap.get("action") and cur.at == snap.get("at") and cur.by == snap.get("by")


def _list_ids(base: str, ext: str) -> Iterator[str]:
    """IDs aus ``<base>/<id[:2]>/<id><ext>`` (sortiert)."""
    if not os.path.isdir(base):
        return
    n = len(ext)
    for sub in sorted(os.listdir(base)):
        p = os.path.join(base, sub)
        if len(sub) != 2 or not os.path.isdir(p):
            continue
        for fn in sorted(os.listdir(p)):
            if fn.endswith(ext) and ID_RE.match(fn[:-n]) and fn.startswith(sub):
                yield fn[:-n]


def _prune_undo(c, collection: str, user: str) -> None:
    """Nur die letzten UNDO_KEEP Rückgängig-Schritte je Nutzer behalten."""
    old_ids = [r[0] for r in c.execute(
        "SELECT id FROM undo_batches WHERE collection=? AND user=? ORDER BY id DESC LIMIT -1 OFFSET ?",
        (collection, user, UNDO_KEEP),
    )]
    for oid in old_ids:
        c.execute("DELETE FROM undo_entries WHERE batch=?", (oid,))
        c.execute("DELETE FROM undo_batches WHERE id=?", (oid,))


def _set_exclude(c, collection: str, grp: str, scope: str, root: str, path: str, on: bool, user: str) -> None:
    if on:
        c.execute(
            "INSERT OR IGNORE INTO sugg_excludes(collection, grp, scope, root, path, by_user, at) VALUES (?,?,?,?,?,?,?)",
            (collection, grp, scope, root, path, user, now_iso()),
        )
    else:
        c.execute(
            "DELETE FROM sugg_excludes WHERE collection=? AND grp=? AND scope=? AND root=? AND path=?",
            (collection, grp, scope, root, path),
        )


def _group_row(c, collection: str, grp: str) -> dict | None:
    r = c.execute("SELECT note, hidden FROM sugg_groups WHERE collection=? AND grp=?", (collection, grp)).fetchone()
    return {"note": r[0], "hidden": bool(r[1])} if r else None


def _set_group(c, collection: str, grp: str, state: dict, user: str) -> None:
    if not state.get("note") and not state.get("hidden"):
        c.execute("DELETE FROM sugg_groups WHERE collection=? AND grp=?", (collection, grp))
        return
    c.execute(
        """INSERT INTO sugg_groups(collection, grp, note, hidden, by_user, at) VALUES (?,?,?,?,?,?)
           ON CONFLICT(collection, grp) DO UPDATE SET note=excluded.note, hidden=excluded.hidden,
             by_user=excluded.by_user, at=excluded.at""",
        (collection, grp, state.get("note") or None, 1 if state.get("hidden") else 0, user, now_iso()),
    )


def _migrate(c) -> None:
    """Bestehende Datenbanken nachziehen (CREATE IF NOT EXISTS ändert nichts)."""
    cols = {r[1] for r in c.execute("PRAGMA table_info(collections)")}
    if "icloud_as_of" not in cols:
        c.execute("ALTER TABLE collections ADD COLUMN icloud_as_of TEXT")
    sql = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone()[0]
    if "'private'" not in sql:
        # CHECK-Constraint lässt sich nicht ändern: Tabelle neu bauen (gleiche Spalten, gleiche IDs)
        new_sql = sql.replace("'archive','later'", "'archive','private','later'").replace(
            "CREATE TABLE decisions", "CREATE TABLE decisions_new", 1)
        c.execute("BEGIN IMMEDIATE")
        try:
            c.execute(new_sql)
            c.execute("INSERT INTO decisions_new SELECT * FROM decisions")
            c.execute("DROP TABLE decisions")
            c.execute("ALTER TABLE decisions_new RENAME TO decisions")
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise

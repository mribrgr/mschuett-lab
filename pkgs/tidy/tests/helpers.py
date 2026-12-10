"""Hilfen für die Tests: Store in einem Temp-Verzeichnis, Index-Bau."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import shutil
import tempfile
import unittest

from tidy import cards, suggest
from tidy.store import Config, Store, now_iso

CONFIG = {
    "public_url": "https://tidy.example.invalid",
    "collections": {
        "alpha": {"owner": "anna", "label": "Annas Dateien", "users": ["anna", "admin"]},
        "beta": {"owner": "admin", "label": "Admins Dateien", "users": ["admin"]},
    },
    "display_names": {"anna": "Anna", "admin": "Admin"},
}

ROOTS = [
    {"id": "users", "label": "Dateien", "path": "/srv/users/x"},
    {"id": "photos", "label": "Fotos & Videos", "path": "/srv/photos/x"},
]

T0 = 1_600_000_000  # 2020-09-13


def pid(r: str, p: str, s: int, m: int) -> str:
    return hashlib.sha1(f"{r}/{p}\0{s}\0{m}".encode()).hexdigest()[:24]


def index_lines(collection: str, files: list, empty: list = (), generated: str = "2026-11-27T10:00:00Z", roots=None,
                head_extra: dict | None = None) -> list[bytes]:
    """files: (r, p, s[, m[, t[, x[, v]]]][, {extra}]) — t=True erzeugt die Spec-ID, v=1 meldet einen Clip,
    ein dict am Ende ergänzt beliebige Felder (z. B. {"i": 1})."""
    head = {"v": 1, "collection": collection, "generated": generated, "roots": roots or ROOTS, **(head_extra or {})}
    out = [json.dumps(head).encode()]
    for f in files:
        extra = f[-1] if f and isinstance(f[-1], dict) else None
        if extra is not None:
            f = f[:-1]
        r, p, s = f[0], f[1], f[2]
        m = f[3] if len(f) > 3 else T0
        o = {"r": r, "p": p, "s": s, "m": m}
        if len(f) > 4 and f[4]:
            o["t"] = f[4] if isinstance(f[4], str) else pid(r, p, s, m)
        if len(f) > 5 and f[5] is not None:
            o["x"] = f[5]
        if len(f) > 6 and f[6] is not None:
            o["v"] = f[6]
        if extra:
            o.update(extra)
        out.append(json.dumps(o, ensure_ascii=False).encode())
    for r, p in empty:
        out.append(json.dumps({"r": r, "p": p, "d": 1, "m": T0}).encode())
    return out


def gz(lines: list[bytes]) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as g:
        for line in lines:
            g.write(line + b"\n")
    return buf.getvalue()


class StoreCase(unittest.TestCase):
    """Basisklasse: frischer Store je Test."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tidy-test-")
        self.store = Store(self.tmp, Config.from_dict(CONFIG))

    def tearDown(self):
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def ingest(self, files, empty=(), collection="alpha", **kw):
        return self.store.ingest(collection, iter(index_lines(collection, files, empty, **kw)))

    def ctx(self, collection="alpha"):
        return cards.get_ctx(self.store, collection)

    def decide(self, item_type, root, path, action, kind="", user="anna", at=None, suggested=0, note=None, collection="alpha"):
        key = (root, path, item_type, kind)
        new = {"action": action, "note": note, "by": user, "at": at or now_iso(), "suggested": suggested}
        ctx = self.ctx(collection)
        _n, _uid, last = self.store.write_changes(collection, user, [(key, new)], f"{action}: {path}",
                                                  old_of=ctx.rows.get, on_chunk=ctx.apply)
        return last[0][1]

    def undo(self, user="anna", collection="alpha"):
        ctx = self.ctx(collection)
        return self.store.pop_undo(collection, user, old_of=ctx.rows.get, on_chunk=ctx.apply)

    def queue(self, scope=None, limit=100, collection="alpha"):
        ctx = self.ctx(collection)
        with self.store.db() as c:
            return ctx.queue(c, scope, limit, suggest.Hints(ctx))

    def titles(self, scope=None):
        return [k["title"] for k in self.queue(scope)["cards"]]

    def progress(self, collection="alpha"):
        ctx = self.ctx(collection)
        with self.store.db() as c:
            return ctx.progress(c)

    def eff(self, root, path, collection="alpha"):
        """Wirksame Aktion für eine Datei (über die DB-Zeile)."""
        ctx = self.ctx(collection)
        inf = ctx.info
        with self.store.db() as c:
            d, f = self.store.file_by_path(c, inf, inf.root_index(root), path)
            assert f is not None, path
            r = ctx.resolve_file(root, d[3], f[2], f[5], f[3], f[4], d[11])
            return r.action if r else None

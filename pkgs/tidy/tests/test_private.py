"""Foto-Wurzeln mit up="private" (Privat statt Archiv) und iCloud-Status (i, icloudAsOf)."""

import json
import os
import sqlite3
import unittest

from helpers import CONFIG, T0, StoreCase, index_lines
from test_server import ServerCase

from tidy import cards, export, game, suggest
from tidy.store import Config, HttpError, Store

ROOTS_P = [
    {"id": "users", "label": "Dateien", "path": "/srv/users/x"},
    {"id": "photos", "label": "Fotos & Videos", "path": "/srv/photos/x", "up": "private"},
]
HEAD = {"icloudAsOf": "2026-11-26"}
FILES = [
    ("photos", "2024/2024-05/a.jpg", 100, T0, None, None, None, {"i": 1}),
    ("photos", "2024/2024-05/b.jpg", 200, T0, None, None, None, {"i": 2}),
    ("photos", "2024/2024-05/c.jpg", 300, T0),
    ("photos", "2024/2024-06/d.jpg", 400, T0, None, None, None, {"i": 1}),
    ("photos", "private/geheim.jpg", 50, T0),
    ("photos", "device-backups/x.jpg", 10, T0),  # nie Archiv in Foto-Wurzeln
    ("users", "device-backups/handy/y.jpg", 20, T0),
    ("users", "private/z.txt", 5, T0),
]


class PrivateStoreTest(StoreCase):
    def setUp(self):
        super().setUp()
        self.ingest(FILES, roots=ROOTS_P, head_extra=HEAD)

    def test_header_and_entry_validation(self):
        bad = [
            dict(files=[("photos", "a.jpg", 1)], roots=[dict(ROOTS_P[1], up="trash")]),
            dict(files=[("photos", "a.jpg", 1)], roots=ROOTS_P, head_extra={"icloudAsOf": 5}),
            dict(files=[("photos", "a.jpg", 1, T0, None, None, None, {"i": 3})], roots=ROOTS_P),
            dict(files=[("photos", "a.jpg", 1, T0, None, None, None, {"i": True})], roots=ROOTS_P),
        ]
        for kw in bad:
            with self.subTest(kw=str(kw)[:80]), self.assertRaises(HttpError) as cm:
                self.ingest(**kw)
            self.assertEqual(cm.exception.status, 400)
        inf = self.store.info("alpha")
        self.assertEqual((inf.up_of("photos"), inf.up_of("users"), inf.up_of("nope")), ("private", "archive", "archive"))
        self.assertEqual(inf.icloud_as_of, "2026-11-26")

    def test_icloud_aggregates(self):
        inf = self.store.info("alpha")
        with self.store.db() as c:
            root = self.store.dir_by_path(c, inf, 1, "")
            may = self.store.dir_by_path(c, inf, 1, "2024/2024-05")
            y = self.store.dir_by_path(c, inf, 1, "2024")
        self.assertEqual((root[cards.D_NI], y[cards.D_NI], may[cards.D_NI], may[cards.D_NDI], y[cards.D_NDI]), (3, 3, 2, 2, 0))
        # Karten: Datei mit i, Ordner mit Anzahl
        cs = {k["title"]: k for k in self.queue((1, "2024/2024-05"))["cards"]}
        self.assertEqual((cs["a.jpg"]["icloud"], cs["b.jpg"]["icloud"], cs["c.jpg"]["icloud"]), (1, 2, None))
        folder = {k["title"]: k for k in self.queue((1, "2024"))["cards"]}
        self.assertEqual(folder["2024-05"]["icloud_n"], 2)

    def test_private_bucket_icloud_counts_and_export(self):
        self.decide("folder", "photos", "2024/2024-05", "private")
        self.decide("file", "photos", "2024/2024-05/a.jpg", "keep")  # Ausnahme in der Privat-Regel
        self.decide("file", "photos", "2024/2024-06/d.jpg", "delete")
        fs = self.progress()
        self.assertEqual(fs["actions"]["private"], {"n": 2, "b": 500})
        self.assertEqual(fs["actions"]["delete"]["n"], 1)
        ctx = self.ctx()
        with self.store.db() as c:
            ic = ctx.icloud_counts(c)
            self.assertEqual(ic, {"keep": 1, "delete": 1, "archive": 0, "private": 1, "open": 0})
            data, meta = export.build(ctx, c, "https://x")
            nix = export.render(ctx, c, "https://x", "nix")
        rule = next(r for r in data["rules"] if r["path"] == "2024/2024-05")
        self.assertEqual((rule["action"], rule["root"]), ("private", "photos"))
        self.assertEqual(meta["private_b"], 500)
        self.assertIn(" · private ", nix.splitlines()[1])
        self.assertIn('action = "private";', nix)
        # Rückgängig zählt mit
        self.undo()
        with self.store.db() as c:
            self.assertEqual(self.ctx().icloud_counts(c)["delete"], 0)

    def test_nas_only_and_no_archive_suggestions_in_photo_roots(self):
        ctx = self.ctx()
        self.assertTrue(ctx.nas_only("photos", "private/geheim.jpg"))
        self.assertTrue(ctx.nas_only("photos", "originals/x.heic"))
        self.assertFalse(ctx.nas_only("users", "private/z.txt"))
        self.assertFalse(ctx.nas_only("photos", "2024/2024-05/a.jpg"))
        with self.store.db() as c:
            g = {x["id"]: x for x in suggest.summaries(ctx, c)["groups"]}
            items = suggest.items(ctx, c, "device_backups", 0, 10)["items"]
        self.assertEqual([(i["root"], i["path"]) for i in items], [("users", "device-backups")])
        self.assertEqual(g["device_backups"]["n"], 1)
        self.assertIsNone(suggest.Hints(ctx)._path_hint("photos", "device-backups/x.jpg"))

    def test_game_counts_private(self):
        self.assertEqual(game.counts(None, "private"), 1)
        self.assertEqual(game.counts("keep", "private"), 0)
        self.assertIn("private", game.CARD_ACTIONS)


class MigrationTest(unittest.TestCase):
    def test_old_db_gets_private_and_icloud_column(self):
        import shutil
        import tempfile

        tmp = tempfile.mkdtemp(prefix="tidy-mig-")
        try:
            db = sqlite3.connect(os.path.join(tmp, "tidy.db"))
            db.executescript("""
                CREATE TABLE collections(name TEXT PRIMARY KEY, cid INTEGER UNIQUE NOT NULL, generated TEXT, imported TEXT,
                  roots TEXT NOT NULL DEFAULT '[]', files INTEGER NOT NULL DEFAULT 0, bytes INTEGER NOT NULL DEFAULT 0,
                  folders INTEGER NOT NULL DEFAULT 0, gen INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE decisions(id INTEGER PRIMARY KEY, collection TEXT NOT NULL, root TEXT NOT NULL, path TEXT NOT NULL,
                  type TEXT NOT NULL CHECK (type IN ('folder','pile','file')), kind TEXT NOT NULL DEFAULT '',
                  action TEXT CHECK (action IS NULL OR action IN ('keep','delete','archive','later','split')),
                  note TEXT, by_user TEXT NOT NULL, at TEXT NOT NULL, suggested INTEGER NOT NULL DEFAULT 0,
                  UNIQUE(collection, root, path, type, kind));
                INSERT INTO decisions(id, collection, root, path, type, kind, action, by_user, at) VALUES (7, 'alpha', 'users', 'a', 'folder', '', 'keep', 'anna', '2026-01-01T00:00:00Z');
            """)
            db.commit()
            db.close()
            st = Store(tmp, Config.from_dict(CONFIG))
            with st.db() as c:
                self.assertEqual(c.execute("SELECT id, action FROM decisions").fetchall(), [(7, "keep")])
                c.execute("INSERT INTO decisions(collection, root, path, type, kind, action, by_user, at) VALUES ('alpha','photos','p','folder','','private','anna','x')")
                cols = {r[1] for r in c.execute("PRAGMA table_info(collections)")}
            self.assertIn("icloud_as_of", cols)
            st.close()
            Store(tmp, Config.from_dict(CONFIG)).close()  # zweiter Start: nichts mehr zu tun
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class PrivateApiTest(ServerCase):
    def setUp(self):
        super().setUp()
        self.files = FILES

    def upload(self):
        from helpers import gz

        body = gz(index_lines("alpha", FILES, roots=ROOTS_P, head_extra=HEAD))
        return self.req(self.sync, "POST", "/sync/v1/alpha/index", body=body,
                        headers={"Content-Type": "application/x-ndjson", "Content-Encoding": "gzip"})

    def post(self, path, obj):
        st, _, data = self.req(self.ui, "POST", path, body=json.dumps(obj).encode(),
                               headers={"Content-Type": "application/json", "X-Tidy": "1", "X-Forwarded-Preferred-Username": "anna"})
        return st, json.loads(data or b"{}")

    def test_up_validation_and_result(self):
        self.assertEqual(self.upload()[0], 200)
        me = self.ui_json("/api/me")
        coll = next(c for c in me["collections"] if c["id"] == "alpha")
        self.assertEqual([r["up"] for r in coll["roots"]], ["archive", "private"])
        self.assertEqual(coll["icloud_as_of"], "2026-11-26")
        cases = [
            ("photos", "2024/2024-05/a.jpg", "archive", 400),
            ("users", "private/z.txt", "private", 400),
            ("photos", "2024/2024-05/a.jpg", "private", 200),
            ("users", "private/z.txt", "archive", 200),
        ]
        for root, path, action, want in cases:
            with self.subTest(root=root, action=action):
                st, res = self.post("/api/c/alpha/decide", {"type": "file", "root": root, "path": path, "action": action})
                self.assertEqual(st, want, res)
                if want == 400:
                    self.assertEqual(res["code"], "wrong_up")
        st, res = self.post("/api/c/alpha/decide-batch", {"action": "archive", "items": [{"type": "file", "root": "photos", "path": "2024/2024-05/b.jpg"}]})
        self.assertEqual((st, res.get("code")), (400, "wrong_up"))
        st, res = self.post("/api/c/alpha/decide-batch", {"action": "private", "items": [{"type": "file", "root": "photos", "path": "2024/2024-05/b.jpg"}]})
        self.assertEqual((st, res["count"]), (200, 1))
        res = self.ui_json("/api/c/alpha/result")
        self.assertEqual(res["progress"]["actions"]["private"]["n"], 2)
        self.assertEqual(res["icloud"]["private"], 2)  # a (i=1) + b (i=2)
        self.assertEqual(res["icloud_as_of"], "2026-11-26")
        # Finder-Kacheln tragen iCloud + Nur-NAS
        items = {i["name"]: i for i in self.ui_json("/api/c/alpha/contents?view=finder&root=photos&path=2024/2024-05")["items"]}
        self.assertEqual(items["b.jpg"]["icloud"], 2)
        priv = self.ui_json("/api/c/alpha/contents?view=finder&root=photos&path=private")["items"]
        self.assertTrue(priv[0]["nas_only"])


if __name__ == "__main__":
    unittest.main()

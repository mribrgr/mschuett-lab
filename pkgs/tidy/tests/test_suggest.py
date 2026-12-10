import unittest

from helpers import T0, StoreCase

from tidy import suggest


class SuggestTest(StoreCase):
    def setUp(self):
        super().setUp()
        self.ingest(
            [
                ("users", "fotos/Thumbs.db", 20),
                ("users", "fotos/a.jpg", 100),
                ("users", "fotos/.DS_Store", 6),
                ("users", "documents/Thumbs.db", 20),  # geschützt
                ("users", "secrets/setup.exe", 999),  # geschützt
                ("users", "downloads/setup.exe", 5000),
                ("users", "downloads/leer.txt", 0),
                ("users", "documents/leer.txt", 0),  # geschützt
                ("users", "a/IMG.jpg", 777),
                ("users", "a/b/c/IMG.JPG", 777),
                ("photos", "x/img.jpg", 777),
                ("users", "documents/IMG.jpg", 777),  # geschützt, darf aber Original sein
                ("users", "games/welt/level.dat", 50),
                ("users", "games/welt/region.mca", 60),
                ("users", "device-backups/handy/IMG_1.JPG", 300),
            ],
            empty=[("users", "neu/leer"), ("users", "documents/leer-ordner")],
        )

    def groups(self):
        ctx = self.ctx()
        with self.store.db() as c:
            return {g["id"]: g for g in suggest.summaries(ctx, c)["groups"]}

    def items(self, gid):
        ctx = self.ctx()
        with self.store.db() as c:
            return suggest.items(ctx, c, gid, 0, 100)["items"]

    def apply(self, gid, user="anna"):
        ctx = self.ctx()
        stats = {}
        changes = []

        def collect(pairs):
            ctx.apply(pairs)
            changes.extend(pairs)

        with self.store.db() as c:
            self.store.write_changes("alpha", user, suggest.plan_apply(ctx, c, gid, user, stats),
                                     f"Vorschlag {gid}", old_of=ctx.rows.get, on_chunk=collect)
        return changes, stats["n"]

    def test_group_membership_and_protection(self):
        g = self.groups()
        self.assertEqual(g["system"]["n"], 2)  # documents/ ausgenommen
        self.assertEqual(g["installer"]["n"], 1)  # secrets/ ausgenommen
        paths = {e["path"] for e in self.items("empty")}
        self.assertEqual(paths, {"downloads/leer.txt", "neu/leer"})
        self.assertEqual((g["empty"]["n"], g["empty"]["folders"]), (1, 1))
        self.assertIn("neu/leer/", g["empty"]["examples"])
        self.assertFalse(any("None" in x for x in g["empty"]["examples"]))
        dup = self.items("duplicates")
        # Original = kürzester Pfad (documents/IMG.jpg ist 16 Zeichen, a/IMG.jpg 9)
        self.assertEqual({e["path"] for e in dup}, {"a/b/c/IMG.JPG", "x/img.jpg"})
        self.assertTrue(all(e["original"] == "Dateien/a/IMG.jpg" for e in dup))
        self.assertEqual(g["game_saves"]["n"], 2)
        self.assertEqual(g["device_backups"]["n"], 1)
        self.assertEqual(g["game_saves"]["action"], "archive")

    def test_apply_system_uses_pile_rules(self):
        changes, n = self.apply("system")
        self.assertEqual(n, 2)
        rows = [new for _, new in changes]
        self.assertEqual([(r.type, r.path, r.kind, r.action, r.suggested) for r in rows], [("pile", "fotos", "system", "delete", 1)])
        self.assertEqual(self.eff("users", "fotos/Thumbs.db"), "delete")
        self.assertIsNone(self.eff("users", "documents/Thumbs.db"))
        self.assertNotIn("system", self.groups())
        # ein Rückgängig-Eintrag für die ganze Gruppe
        title, n, keys = self.undo()
        self.assertEqual(n, 1)
        self.assertIsNone(self.eff("users", "fotos/Thumbs.db"))
        self.assertIn("system", self.groups())

    def test_apply_path_group_is_folder_rule(self):
        changes, n = self.apply("game_saves")
        self.assertEqual([(r.type, r.path, r.action) for _, r in changes], [("folder", "games", "archive")])
        self.assertEqual(self.eff("users", "games/welt/level.dat"), "archive")

    def test_big_batch_is_chunked_and_undoable(self):
        files = [("users", f"a{i}/IMG.jpg", 777 + i) for i in range(1500)] + [("users", f"b/c/d{i}/IMG.jpg", 777 + i) for i in range(1500)]
        self.ingest(files)
        chunks = []
        ctx = self.ctx()
        stats = {}

        def on_chunk(pairs):
            chunks.append(len(pairs))
            ctx.apply(pairs)

        with self.store.db() as c:
            n, uid, _ = self.store.write_changes("alpha", "anna", suggest.plan_apply(ctx, c, "duplicates", "anna", stats),
                                                 "Vorschlag", old_of=ctx.rows.get, on_chunk=on_chunk)
        self.assertEqual((n, stats["n"]), (1500, 1500))
        self.assertEqual(chunks, [1000, 500])
        self.assertEqual(self.store.undo_depth("alpha", "anna"), 1)
        self.assertEqual(self.eff("users", "b/c/d7/IMG.jpg"), "delete")
        self.assertIsNone(self.eff("users", "a7/IMG.jpg"))
        title, k, keys = self.undo()
        self.assertEqual(k, 1500)
        self.assertIsNone(self.eff("users", "b/c/d7/IMG.jpg"))
        self.store.ctx_cache.clear()
        self.assertIsNone(self.eff("users", "b/c/d7/IMG.jpg"))

    def test_duplicate_keeper_respects_deletions(self):
        # Wird das Original gelöscht, bleibt die nächstkürzere Kopie
        self.decide("file", "users", "a/IMG.jpg", "delete")
        dup = {e["path"] for e in self.items("duplicates")}
        self.assertEqual(dup, {"a/b/c/IMG.JPG"})  # x/img.jpg ist jetzt das Original

    def test_never_delete_hint_under_protected(self):
        ctx = self.ctx()
        h = suggest.Hints(ctx)
        with self.store.db() as c:
            inf = ctx.info
            d, f = self.store.file_by_path(c, inf, 0, "documents/Thumbs.db")
            self.assertIsNone(h.file(c, "users", d, f[:7]))
            d, f = self.store.file_by_path(c, inf, 0, "downloads/setup.exe")
            self.assertEqual(h.file(c, "users", d, f[:7])["action"], "delete")
            d, f = self.store.file_by_path(c, inf, 0, "a/b/c/IMG.JPG")
            self.assertEqual(h.file(c, "users", d, f[:7])["group"], "duplicates")
        self.assertIsNone(h.pile("users", "documents/x", "installer"))
        self.assertEqual(h.pile("users", "games/x", "image")["action"], "archive")

    def test_empty_apply_covers_dirs(self):
        changes, n = self.apply("empty")
        kinds = sorted((r.type, r.path) for _, r in changes)
        self.assertEqual(kinds, [("file", "downloads/leer.txt"), ("folder", "neu/leer")])
        self.assertNotIn("empty", self.groups())
        # Vorschlagsregeln teilen den Ordner nicht auf
        titles = [k["title"] for k in self.queue()["cards"]]
        self.assertIn("downloads", titles)


if __name__ == "__main__":
    unittest.main()

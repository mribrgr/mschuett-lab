"""Vorschläge: eingebaute Schutzregeln, Ausschlüsse, Notizen, Ausblenden."""

import json
import unittest

from helpers import T0, StoreCase
from test_server import ServerCase

from tidy import suggest

FILES = [
    # Python-Paket in einem Repository (pyproject.toml im Wurzelordner des Projekts)
    ("users", "code/tool/pyproject.toml", 300),
    ("users", "code/tool/tool/__init__.py", 0),
    ("users", "code/tool/tool/core/__init__.py", 0),
    ("users", "code/tool/tool/core/leer.txt", 0),
    ("users", "code/tool/.DS_Store", 6),
    # Repository nur an .git erkennbar
    ("users", "code/web/.git/HEAD", 23),
    ("users", "code/web/.git/objects/ab/cdef", 77),
    ("users", "code/web/platzhalter.txt", 0),
    # außerhalb von Repositories
    ("users", "notes/notes.txt", 0),
    ("users", "notes/__init__.py", 0),  # bedeutsam, auch ohne Repo
    ("users", "notes/README.md", 0),
    ("users", "notes/LICENSE", 0),
    ("users", "notes/.gitkeep", 0),
    ("users", "notes/requirements-dev.txt", 0),
    ("users", "notes/poetry.lock", 0),
    ("users", "notes/go.sum", 0),
    ("users", "notes/CNAME", 0),
    ("users", "misc/leer1.txt", 0),
    ("users", "misc/leer2.txt", 0),
    ("users", "misc/tief/leer3.txt", 0),
    ("users", "fotos/Thumbs.db", 20),
    ("users", "fotos/desktop.ini", 30),
    ("users", "fotos/a.jpg", 100),
    # Duplikate: in .git/ und node_modules/ nie, sonst schon
    ("users", "a/node_modules/x/index.js", 512),
    ("users", "b/node_modules/x/index.js", 512),
    ("users", "a/bild.jpg", 4000),
    ("users", "b/kopie/bild.jpg", 4000),
]


class GuardTest(StoreCase):
    def setUp(self):
        super().setUp()
        self.ingest(FILES, empty=[("users", "code/tool/tool/leer"), ("users", "misc/leerer-ordner")])

    def items(self, gid, show="open"):
        ctx = self.ctx()
        with self.store.db() as c:
            return suggest.items(ctx, c, gid, 0, 200, show)

    def paths(self, gid, show="open"):
        return {e["path"] for e in self.items(gid, show)["items"]}

    def test_meaningful_and_repo_files_never_empty_suggestions(self):
        p = self.paths("empty")
        self.assertIn("notes/notes.txt", p)  # 0-Byte-Notiz außerhalb von Repos: ja
        self.assertIn("misc/leer1.txt", p)
        self.assertIn("misc/leerer-ordner", p)
        for never in ("code/tool/tool/__init__.py", "code/tool/tool/core/__init__.py", "code/tool/tool/core/leer.txt",
                      "code/web/platzhalter.txt", "code/tool/tool/leer", "notes/__init__.py", "notes/README.md",
                      "notes/LICENSE", "notes/.gitkeep", "notes/requirements-dev.txt", "notes/poetry.lock",
                      "notes/go.sum", "notes/CNAME"):
            self.assertNotIn(never, p, never)

    def test_repo_detection(self):
        ctx = self.ctx()
        with self.store.db() as c:
            roots = suggest.repo_roots(ctx, c)
        self.assertEqual(roots, {(0, "code/tool"), (0, "code/web")})

    def test_system_and_duplicates_skip_repos_and_junk_dirs(self):
        self.assertEqual(self.paths("system"), {"fotos/Thumbs.db", "fotos/desktop.ini"})  # .DS_Store im Repo nicht
        dups = self.paths("duplicates")
        self.assertEqual(dups, {"b/kopie/bild.jpg"})

    def test_hints_follow_guard(self):
        ctx = self.ctx()
        hints = suggest.Hints(ctx)
        inf = ctx.info
        with self.store.db() as c:
            d, f = self.store.file_by_path(c, inf, 0, "code/tool/tool/__init__.py")
            self.assertIsNone(hints.file(c, "users", d, f))
            d, f = self.store.file_by_path(c, inf, 0, "notes/notes.txt")
            self.assertEqual(hints.file(c, "users", d, f)["group"], "empty")
            d = self.store.dir_by_path(c, inf, 0, "code/tool/tool/leer")
            self.assertIsNone(hints.folder("users", d))
        self.assertIsNone(hints.pile("users", "code/tool", "system"))
        self.assertEqual(hints.pile("users", "fotos", "system")["group"], "system")


class ExclusionTest(StoreCase):
    def setUp(self):
        super().setUp()
        self.ingest(FILES, empty=[("users", "misc/leerer-ordner")])

    def change(self, ops, title="t", user="anna"):
        return self.store.sugg_change("alpha", user, ops, title)

    def paths(self, gid, show="open"):
        ctx = self.ctx()
        with self.store.db() as c:
            return {e["path"] for e in suggest.items(ctx, c, gid, 0, 200, show)["items"]}

    def groups(self):
        ctx = self.ctx()
        with self.store.db() as c:
            return suggest.summaries(ctx, c)

    def apply(self, gid):
        ctx = self.ctx()
        stats = {}
        with self.store.db() as c:
            plan = list(suggest.plan_apply(ctx, c, gid, "anna", stats))
        self.store.write_changes("alpha", "anna", plan, f"Vorschlag {gid}", old_of=ctx.rows.get, on_chunk=ctx.apply)
        return {k for k, _ in plan}

    def test_item_name_folder_exclusions(self):
        before = self.groups()["groups"]
        n0 = next(g for g in before if g["id"] == "empty")["n"]
        self.assertEqual(self.change([("exclude", "empty", "item", "users", "notes/notes.txt", True)], "x"), 1)
        self.assertEqual(self.change([("exclude", "empty", "name", "", "leer2.txt", True)], "x"), 1)
        self.assertEqual(self.change([("exclude", "empty", "folder", "users", "misc/tief", True)], "x"), 1)
        p = self.paths("empty")
        self.assertEqual(p, {"misc/leer1.txt", "misc/leerer-ordner"})
        ex = self.paths("empty", "excluded")
        self.assertEqual(ex, {"notes/notes.txt", "misc/leer2.txt", "misc/tief/leer3.txt"})
        g = next(g for g in self.groups()["groups"] if g["id"] == "empty")
        self.assertEqual((g["n"], g["excluded"], g["rules"]), (n0 - 3, 3, 3))
        # Ausschließen ist KEINE Entscheidung
        self.assertEqual(self.ctx().rows, {})
        # „Alle übernehmen“ lässt Ausgeschlossenes aus
        keys = self.apply("empty")
        self.assertIn(("users", "misc/leer1.txt", "file", ""), keys)
        self.assertNotIn(("users", "notes/notes.txt", "file", ""), keys)
        self.assertNotIn(("users", "misc/tief/leer3.txt", "file", ""), keys)
        self.assertIsNone(self.eff("users", "notes/notes.txt"))

    def test_exclusions_survive_reindex_and_undo(self):
        self.change([("exclude", "empty", "item", "users", "notes/notes.txt", True)], "Ausgeschlossen: notes.txt")
        self.ingest(FILES + [("users", "neu.txt", 0)], empty=[("users", "misc/leerer-ordner")])
        self.assertNotIn("notes/notes.txt", self.paths("empty"))
        self.assertIn("neu.txt", self.paths("empty"))
        title, n, _keys = self.undo()
        self.assertEqual((title, n), ("Ausgeschlossen: notes.txt", 1))
        self.assertIn("notes/notes.txt", self.paths("empty"))
        # zweimal dasselbe: keine Änderung, kein Rückgängig-Schritt
        self.change([("exclude", "empty", "item", "users", "notes/notes.txt", True)])
        depth = self.store.undo_depth("alpha", "anna")
        self.assertEqual(self.change([("exclude", "empty", "item", "users", "notes/notes.txt", True)]), 0)
        self.assertEqual(self.store.undo_depth("alpha", "anna"), depth)

    def test_system_pile_rule_not_used_when_dir_has_exclusions(self):
        self.change([("exclude", "system", "item", "users", "fotos/desktop.ini", True)])
        keys = self.apply("system")
        self.assertEqual(keys, {("users", "fotos/Thumbs.db", "file", "")})  # keine Stapel-Regel
        self.assertEqual(self.eff("users", "fotos/Thumbs.db"), "delete")
        self.assertIsNone(self.eff("users", "fotos/desktop.ini"))

    def test_hide_group_and_hints(self):
        self.change([("group", "system", {"hidden": True})], "ausgeblendet")
        res = self.groups()
        self.assertNotIn("system", {g["id"] for g in res["groups"]})
        self.assertEqual([g["id"] for g in res["hidden"]], ["system"])
        self.assertIsNone(suggest.Hints(self.ctx()).pile("users", "fotos", "system"))
        self.undo()
        self.assertIn("system", {g["id"] for g in self.groups()["groups"]})

    def test_group_note_and_item_note(self):
        self.change([("group", "empty", {"note": "__init__.py nie löschen"})], None)
        g = next(g for g in self.groups()["groups"] if g["id"] == "empty")
        self.assertEqual(g["note"], "__init__.py nie löschen")
        self.decide("file", "users", "misc/leer1.txt", None, note="bleibt als Marker")
        ctx = self.ctx()
        with self.store.db() as c:
            items = {e["path"]: e for e in suggest.items(ctx, c, "empty", 0, 100)["items"]}
        self.assertEqual(items["misc/leer1.txt"]["note"], "bleibt als Marker")  # Notiz allein entscheidet nichts
        # Notiz ändern + ausblenden; Rückgängig des Ausblendens behält die Notiz
        self.change([("group", "empty", {"hidden": True})], "aus")
        self.change([("group", "empty", {"note": "neu"})], None)
        self.undo()
        st = self.store.sugg_state("alpha")["groups"]["empty"]
        self.assertEqual((st["hidden"], st["note"]), (False, "neu"))


class SuggestApiTest(ServerCase):
    def setUp(self):
        super().setUp()
        self.files = FILES

    def post(self, path, obj, user="anna"):
        st, _, data = self.req(self.ui, "POST", path, body=json.dumps(obj).encode(),
                               headers={"Content-Type": "application/json", "X-Tidy": "1", "X-Forwarded-Preferred-Username": user})
        return st, json.loads(data or b"{}")

    def test_endpoints(self):
        self.upload_index()
        st, res = self.post("/api/c/alpha/suggestions/empty/exclude", {"scope": "name", "path": "Notes.TXT"})
        self.assertEqual((st, res["changed"], res["undo_depth"]), (200, 1, 1))
        res = self.ui_json("/api/c/alpha/suggestions/empty?show=excluded")
        self.assertEqual([e["path"] for e in res["items"]], ["notes/notes.txt"])
        self.assertEqual(res["rules"][0]["scope"], "name")
        self.assertEqual(res["rules"][0]["path"], "notes.txt")
        self.assertEqual(res["rules"][0]["n"], 1)
        st, res = self.post("/api/c/alpha/suggestions/empty/exclude", {"scope": "name", "path": "notes.txt", "on": False})
        self.assertEqual((st, res["changed"]), (200, 1))
        st, _ = self.post("/api/c/alpha/suggestions/empty/note", {"note": "  init-Dateien behalten  "})
        self.assertEqual(st, 200)
        res = self.ui_json("/api/c/alpha/suggestions")
        self.assertEqual(next(g for g in res["groups"] if g["id"] == "empty")["note"], "init-Dateien behalten")
        res = self.ui_json("/api/c/alpha/result")
        self.assertEqual(res["group_notes"][0]["group"], "empty")
        self.assertEqual(res["group_notes"][0]["note"], "init-Dateien behalten")
        st, res = self.post("/api/c/alpha/suggestions/system/hide", {"hidden": True})
        self.assertEqual(st, 200)
        res = self.ui_json("/api/c/alpha/suggestions")
        self.assertEqual([g["id"] for g in res["hidden"]], ["system"])
        st, res = self.post("/api/c/alpha/undo", {})
        self.assertEqual((st, res["count"]), (200, 1))
        self.assertEqual(self.ui_json("/api/c/alpha/suggestions")["hidden"], [])
        bad = [
            ("empty/exclude", {"scope": "quatsch", "path": "x"}),
            ("empty/exclude", {"scope": "name", "path": "a/b"}),
            ("empty/exclude", {"scope": "name", "path": ""}),
            ("empty/exclude", {"scope": "item", "root": "users", "path": ""}),
            ("empty/exclude", {"scope": "item", "root": "users", "path": "../x"}),
            ("empty/exclude", {"scope": "folder", "root": "nirgends", "path": "a"}),
            ("empty/exclude", {"scope": "item", "root": "users", "path": "a", "on": "ja"}),
            ("empty/hide", {"hidden": "ja"}),
            ("empty/note", {"note": 5}),
        ]
        for sub, body in bad:
            with self.subTest(sub=sub, body=body):
                st, _ = self.post(f"/api/c/alpha/suggestions/{sub}", body)
                self.assertEqual(st, 400)
        st, _ = self.post("/api/c/alpha/suggestions/gibtsnicht/exclude", {"scope": "name", "path": "x"})
        self.assertEqual(st, 404)
        st, _ = self.post("/api/c/beta/suggestions/empty/exclude", {"scope": "name", "path": "x"})
        self.assertEqual(st, 403)


if __name__ == "__main__":
    unittest.main()

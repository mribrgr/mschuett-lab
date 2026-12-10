import unittest

from helpers import T0, StoreCase

from tidy import cards
from tidy.store import iso_epoch

MB = 1000 * 1000


class QueueTest(StoreCase):
    def test_roots_split_siblings_by_size(self):
        self.ingest([
            ("users", "klein/a.txt", 10),
            ("users", "gross/a.bin", 5000),
            ("users", "mittel/a.bin", 500),
            ("photos", "photos/2019/a.jpg", 100000),
        ])
        # Wurzeln nach Größe: fotos zuerst; dort Kettenkompression photos/2019
        self.assertEqual(self.titles(), ["photos / 2019", "gross", "mittel", "klein"])
        k = self.queue()["cards"][0]
        self.assertEqual(k["type"], "folder")
        self.assertEqual(k["path"], "photos/2019")
        self.assertEqual(k["parent"], "")
        self.assertEqual(k["root"], "photos")

    def test_chain_compression_stops_at_files(self):
        self.ingest([
            ("users", "a/b/c/x.txt", 10),
            ("users", "a/b/c/y.txt", 10),
            ("users", "a/b/datei.txt", 1),
            ("users", "z.txt", 1),
        ])
        # a hat nur b → übersprungen; b hat eine Datei → Karte „a / b“
        self.assertEqual(self.titles(), ["a / b", "z.txt"])

    def test_direct_files_six_or_less_are_file_cards(self):
        self.ingest([("users", f"f{i}.jpg", 100 + i) for i in range(6)])
        q = self.queue()
        self.assertEqual([k["type"] for k in q["cards"]], ["file"] * 6)
        self.assertEqual(q["cards"][0]["title"], "f5.jpg")  # größte zuerst

    def test_piles_per_kind(self):
        files = [("users", f"bild{i}.jpg", 1000 + i) for i in range(10)]
        files += [("users", "eins.pdf", 50), ("users", "zwei.pdf", 60)]  # ≤ 2 → Dateikarten
        files += [("users", f"t{i}.txt", 1) for i in range(3)]
        self.ingest(files)
        q = self.queue()
        types = [(k["type"], k.get("kind") or k.get("file_kind")) for k in q["cards"]]
        self.assertIn(("pile", "image"), types)
        self.assertIn(("pile", "text"), types)
        self.assertIn(("file", "document"), types)
        st = next(k for k in q["cards"] if k["type"] == "pile" and k["kind"] == "image")
        self.assertEqual(st["title"], "10 Bilder")
        self.assertEqual(st["n"], 10)
        self.assertEqual(q["cards"][0]["kind"], "image")  # größte Wirkung zuerst

    def test_big_file_gets_own_card(self):
        files = [("users", f"v{i}.mp4", 10 * MB) for i in range(8)]
        files.append(("users", "riesig.mp4", 900 * MB))
        self.ingest(files)
        q = self.queue()
        self.assertEqual(q["cards"][0]["title"], "riesig.mp4")
        st = next(k for k in q["cards"] if k["type"] == "pile")
        self.assertEqual(st["n"], 8)
        # Stapelregel erfasst die große Datei NICHT
        self.decide("pile", "users", "", "delete", kind="video")
        self.assertEqual(self.eff("users", "v0.mp4"), "delete")
        self.assertIsNone(self.eff("users", "riesig.mp4"))
        self.assertEqual(self.titles(), ["riesig.mp4"])

    def test_big_rule_needs_quarter_of_folder(self):
        files = [("users", f"v{i}.mp4", 300 * MB) for i in range(8)]  # 210 MB < 25 %
        files.append(("users", "gross.mp4", 210 * MB))
        self.ingest(files)
        self.assertEqual([k["type"] for k in self.queue()["cards"]], ["pile"])

    def test_split_folder_and_pile(self):
        files = [("users", f"box/b{i}.jpg", 100) for i in range(8)] + [("users", "box/sub/x.txt", 1)]
        self.ingest(files)
        self.assertEqual(self.titles(), ["box"])
        self.decide("folder", "users", "box", "split")
        self.assertEqual(self.titles(), ["8 Bilder", "sub"])
        self.decide("pile", "users", "box", "split", kind="image")
        t = self.titles()
        self.assertEqual(len(t), 9)
        self.assertIn("b0.jpg", t)

    def test_later_goes_to_end(self):
        self.ingest([("users", "a/x", 300), ("users", "b/x", 200), ("users", "c/x", 100)])
        self.decide("folder", "users", "a", "later")
        q = self.queue()
        self.assertEqual([k["title"] for k in q["cards"]], ["b", "c", "a"])
        self.assertEqual(q["cards"][-1]["section"], "later")
        self.assertEqual((q["open"], q["later"]), (2, 1))

    def test_implicit_split_when_subtree_has_decision(self):
        self.ingest([("users", "a/b/x", 300), ("users", "a/c/x", 200), ("users", "a/d.txt", 1), ("users", "z/x", 50)])
        self.assertEqual(self.titles(), ["a", "z"])
        self.decide("folder", "users", "a/b", "keep")
        # a ist jetzt aufgeteilt: b entschieden → weg, c und d.txt erscheinen einzeln
        # (Tiefensuche: erst alles aus a, dann das Geschwister z)
        self.assertEqual(self.titles(), ["c", "d.txt", "z"])

    def test_file_decision_splits_parents(self):
        self.ingest([("users", "a/b/x.txt", 300), ("users", "a/b/y.txt", 200), ("users", "a/c/z", 5)])
        self.decide("file", "users", "a/b/x.txt", "delete")
        self.assertEqual(self.titles(), ["y.txt", "c"])

    def test_suggested_rows_do_not_split(self):
        self.ingest([("users", "a/x.jpg", 300), ("users", "a/Thumbs.db", 2), ("users", "b/y", 1)])
        self.decide("file", "users", "a/Thumbs.db", "delete", suggested=1)
        self.assertEqual(self.titles(), ["a", "b"])
        # Ordner, dessen Dateien alle schon entschieden sind, verschwindet
        self.decide("file", "users", "b/y", "delete", suggested=1)
        self.assertEqual(self.titles(), ["a"])

    def test_decided_card_disappears_and_scope(self):
        self.ingest([("users", "a/b/x", 300), ("users", "a/c/x", 200), ("users", "z/x", 50)])
        self.assertEqual(self.titles(scope=(0, "a")), ["b", "c"])
        self.decide("folder", "users", "a", "delete")
        self.assertEqual(self.titles(), ["z"])
        self.assertEqual(self.titles(scope=(0, "a")), [])

    def test_empty_folder_card(self):
        self.ingest([("users", "voll/x", 5)], empty=[("users", "empty")])
        q = self.queue()
        empty = next(k for k in q["cards"] if k["title"] == "empty")
        self.assertTrue(empty["empty"])
        self.assertEqual(empty["suggestion"]["group"], "empty")

    def test_confirm_flag(self):
        self.ingest([("users", f"viel/f{i}.txt", 1) for i in range(501)] + [("users", "gross/a.bin", 3 * 1000 * MB)])
        q = {k["title"]: k for k in self.queue()["cards"]}
        self.assertTrue(q["viel"]["confirm"])
        self.assertTrue(q["gross"]["confirm"])


class EffectiveTest(StoreCase):
    def setUp(self):
        super().setUp()
        files = [("users", f"fotos/b{i}.jpg", 100, T0) for i in range(5)]
        files += [("users", "fotos/doc.pdf", 10), ("users", "fotos/tief/c.jpg", 7), ("users", "anders/x.txt", 3)]
        self.ingest(files)

    def test_order_file_pile_folder(self):
        self.decide("folder", "users", "fotos", "delete")
        self.assertEqual(self.eff("users", "fotos/b0.jpg"), "delete")
        self.assertEqual(self.eff("users", "fotos/tief/c.jpg"), "delete")  # Vorfahr
        self.decide("folder", "users", "fotos/tief", "keep")  # näherer Ordner gewinnt
        self.assertEqual(self.eff("users", "fotos/tief/c.jpg"), "keep")
        self.decide("pile", "users", "fotos", "archive", kind="image")  # Stapel vor Ordner
        self.assertEqual(self.eff("users", "fotos/b0.jpg"), "archive")
        self.assertEqual(self.eff("users", "fotos/doc.pdf"), "delete")
        self.decide("file", "users", "fotos/b1.jpg", "keep")  # Datei vor Stapel
        self.assertEqual(self.eff("users", "fotos/b1.jpg"), "keep")
        # Marker sind nicht wirksam
        self.decide("file", "users", "fotos/b1.jpg", "later")
        self.assertEqual(self.eff("users", "fotos/b1.jpg"), "archive")

    def test_pile_mtime_filter(self):
        self.ingest([("users", "p/alt.jpg", 1, T0), ("users", "p/neu.jpg", 1, T0 + 100000), ("users", "p/x.jpg", 1, T0)])
        self.decide("pile", "users", "p", "delete", kind="image", at="2020-09-14T00:00:00Z")
        self.assertLess(T0, iso_epoch("2020-09-14T00:00:00Z"))
        self.assertEqual(self.eff("users", "p/alt.jpg"), "delete")
        self.assertIsNone(self.eff("users", "p/neu.jpg"))  # jünger als die Entscheidung

    def test_tie_by_at_reference(self):
        rules = [
            {"root": "users", "path": "a/x.jpg", "action": "delete", "at": "2026-11-27T10:00:00Z"},
            {"root": "users", "path": "a/x.jpg", "action": "keep", "at": "2026-11-27T11:00:00Z"},
            {"root": "users", "path": "a", "kind": "image", "files": ["y.jpg"], "action": "archive", "at": "2026-11-27T09:00:00Z"},
            {"root": "users", "path": "a", "kind": "video", "files": ["y.jpg"], "action": "delete", "at": "2026-11-27T09:30:00Z"},
            {"root": "users", "path": "", "action": "delete", "at": "2026-11-27T09:00:00Z"},
            {"root": "users", "path": "a", "action": "later", "at": "2026-11-27T12:00:00Z"},
        ]
        self.assertEqual(cards.effective_rule("users", "a/x.jpg", rules)["action"], "keep")
        self.assertEqual(cards.effective_rule("users", "a/y.jpg", rules)["action"], "delete")  # jüngerer Stapel
        self.assertEqual(cards.effective_rule("users", "a/z.jpg", rules)["action"], "delete")  # Ordnerkette bis ''
        self.assertIsNone(cards.effective_rule("photos", "a/z.jpg", rules))
        self.assertEqual(cards.effective_rule("users", "a/w.jpg", rules[2:3] + rules[3:4], kind="image"), None)

    def test_progress(self):
        p = self.progress()
        self.assertEqual((p["files"], p["decided_files"]), (8, 0))
        self.decide("folder", "users", "fotos", "delete")
        self.decide("file", "users", "fotos/b0.jpg", "keep")
        p = self.progress()
        self.assertEqual(p["decided_files"], 7)
        self.assertEqual(p["actions"]["keep"], {"n": 1, "b": 100})
        self.assertEqual(p["actions"]["delete"]["n"], 6)
        self.assertEqual(p["actions"]["open"], {"n": 1, "b": 3})

    def test_incremental_ctx_matches_fresh(self):
        self.decide("folder", "users", "fotos", "delete")
        self.decide("pile", "users", "fotos", "archive", kind="image")
        self.decide("file", "users", "fotos/b1.jpg", "keep")
        self.decide("file", "users", "fotos/b1.jpg", None)
        self.decide("folder", "users", "fotos", "split")
        a = self.progress()
        self.store.ctx_cache.clear()
        b = self.progress()
        self.assertEqual(a, b)

    def test_undo(self):
        self.decide("folder", "users", "fotos", "delete", note="alt")
        self.decide("folder", "users", "fotos", "keep")
        self.assertEqual(self.store.undo_depth("alpha", "anna"), 2)
        self.undo()
        self.assertEqual(self.eff("users", "fotos/b0.jpg"), "delete")
        self.undo()
        self.assertIsNone(self.eff("users", "fotos/b0.jpg"))
        self.assertIsNone(self.undo())
        # Kontext und DB sind deckungsgleich
        a = self.progress()
        self.store.ctx_cache.clear()
        self.assertEqual(a, self.progress())

    def test_note_survives_undo(self):
        self.decide("folder", "users", "anders", "delete")
        ctx = self.ctx()
        key = ("users", "anders", "folder", "")
        old = ctx.rows[key]
        note = {"action": old.action, "note": "gehört zum Shop", "by": old.by, "at": old.at, "suggested": 0}
        self.store.write_changes("alpha", "anna", [(key, note)], None, old_of=ctx.rows.get, on_chunk=ctx.apply)
        self.assertEqual(self.store.undo_depth("alpha", "anna"), 1)  # Notiz zählt nicht als Schritt
        self.undo()
        row = self.ctx().rows[key]
        self.assertIsNone(row.action)
        self.assertEqual(row.note, "gehört zum Shop")
        self.assertIsNone(self.eff("users", "anders/x.txt"))

    def test_undo_skips_rows_changed_by_others(self):
        self.decide("folder", "users", "fotos", "delete", user="anna")
        self.decide("folder", "users", "fotos", "archive", user="admin", at="2099-01-01T00:00:00Z")
        title, n, keys = self.undo()
        self.assertEqual(n, 0)
        self.assertEqual(self.eff("users", "fotos/b0.jpg"), "archive")


class NodeTest(StoreCase):
    def test_folder_view(self):
        self.ingest([("users", "a/b/x.txt", 300), ("users", "a/c/y.txt", 200)] + [("users", f"a/p{i}.jpg", 10) for i in range(8)])
        self.decide("folder", "users", "a/b", "delete")
        ctx = self.ctx()
        from tidy import suggest

        with self.store.db() as c:
            top = ctx.node(c, None, "", suggest.Hints(ctx))
            self.assertEqual([k["root"] for k in top["children"]], ["users", "photos"])  # alle Wurzeln aus dem Kopf
            k = ctx.node(c, 0, "a", suggest.Hints(ctx))
        child_rows = {x["name"]: x for x in k["children"]}
        self.assertEqual(child_rows["b"]["status"], "delete")
        self.assertEqual(child_rows["c"]["status"], "open")
        self.assertEqual(k["status"], "mixed")
        self.assertEqual(k["crumbs"][-1]["path"], "a")
        self.assertEqual(k["piles"][0]["kind"], "image")
        self.assertEqual(k["tally"]["delete"]["n"], 1)


if __name__ == "__main__":
    unittest.main()

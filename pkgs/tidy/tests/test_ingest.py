import os
import time
import unittest

from helpers import T0, StoreCase, index_lines, pid

from tidy import cards, kinds
from tidy.store import HttpError


class IngestTest(StoreCase):
    def sample_files(self):
        return [
            ("users", "a/b/c/x.jpg", 100, T0, True),
            ("users", "a/b/c/y.jpg", 200, T0 + 10, True),
            ("users", "a/b/z.pdf", 1000, T0 - 50),
            ("users", "a/top.txt", 5, T0 + 99, None, "Hallo Welt"),
            ("users", "notes/Thumbs.db", 0, T0),
            ("users", "root.mp3", 7, T0),
            ("photos", "photos/2019/2019-07/IMG_1.JPG", 3000, T0, True),
        ]

    def test_aggregates(self):
        res = self.ingest(self.sample_files(), empty=[("users", "games/leer")])
        self.assertEqual(res["files"], 7)
        self.assertEqual(res["bytes"], 100 + 200 + 1000 + 5 + 0 + 7 + 3000)
        inf = self.store.info("alpha")
        self.assertEqual(inf.generated, "2026-11-27T10:00:00Z")
        with self.store.db() as c:
            root = self.store.dir_by_path(c, inf, 0, "")
            self.assertEqual((root[cards.D_N], root[cards.D_B]), (6, 1312))
            self.assertEqual(root[cards.D_ND], 1)  # root.mp3
            self.assertEqual(root[cards.D_NSUB], 3)  # a, notes, games
            a = self.store.dir_by_path(c, inf, 0, "a")
            self.assertEqual((a[cards.D_N], a[cards.D_B], a[cards.D_ND], a[cards.D_NSUB]), (4, 1305, 1, 1))
            self.assertEqual((a[cards.D_MMIN], a[cards.D_MMAX]), (T0 - 50, T0 + 99))
            kinds_a = dict((k, (n, b)) for k, n, b in self.store.kinds_of(c, inf, a[cards.D_ID]))
            self.assertEqual(kinds_a, {"image": (2, 300), "document": (1, 1000), "text": (1, 5)})
            empty = self.store.dir_by_path(c, inf, 0, "games/leer")
            self.assertEqual(empty[cards.D_EMPTY], 1)
            self.assertEqual(empty[cards.D_N], 0)
            notes = self.store.dir_by_path(c, inf, 0, "notes")
            self.assertEqual(notes[cards.D_HAS_EMPTY], 1)  # 0-Byte-Datei
            self.assertEqual(root[cards.D_HAS_EMPTY], 1)
            # Vorschau-IDs wandern nach oben
            self.assertEqual(sorted(a[cards.D_SAMPLES].split(",")), sorted([pid("users", "a/b/c/x.jpg", 100, T0), pid("users", "a/b/c/y.jpg", 200, T0 + 10)]))
            fr = self.store.dir_by_path(c, inf, 1, "")
            self.assertEqual(fr[cards.D_N], 1)
            _, f = self.store.file_by_path(c, inf, 0, "a/top.txt")
            self.assertEqual(f[9], "Hallo Welt")
            self.assertEqual(f[5], kinds.KIND_INDEX["text"])

    def test_samples_spread_over_children(self):
        files = []
        for child in range(5):
            for i in range(10):
                files.append(("users", f"top/k{child}/f{i}.jpg", 1000 - child * 100 + i, T0 + i, True))
        self.ingest(files)
        inf = self.store.info("alpha")
        with self.store.db() as c:
            top = self.store.dir_by_path(c, inf, 0, "top")
            samples = top[cards.D_SAMPLES].split(",")
            self.assertEqual(len(samples), 9)
            # jedes Kind ist vertreten
            by_child = {}
            with self.store.db() as c2:
                for s in samples:
                    row = c2.execute(f"SELECT d.path FROM {inf.f} f JOIN {inf.d} d ON d.id=f.dir WHERE f.t=?", (s,)).fetchone()
                    by_child[row[0]] = by_child.get(row[0], 0) + 1
            self.assertEqual(set(by_child), {f"top/k{i}" for i in range(5)})

    def test_dup_keys_only_for_groups(self):
        self.ingest([
            ("users", "a/IMG.jpg", 500), ("users", "b/img.JPG", 500), ("photos", "c/Img.jpg", 500),
            ("users", "d/IMG.jpg", 501), ("users", "e/solo.txt", 9), ("users", "f/leer.txt", 0), ("users", "g/leer.txt", 0),
        ])
        inf = self.store.info("alpha")
        with self.store.db() as c:
            rows = c.execute(f"SELECT name, dk FROM {inf.f} ORDER BY id").fetchall()
        dks = {n: dk for n, dk in rows}
        same = [dk for n, dk in rows if n.lower() == "img.jpg" and dk is not None]
        self.assertEqual(len(same), 3)
        self.assertEqual(len(set(same)), 1)
        self.assertIsNone(dks["solo.txt"])
        self.assertIsNone(dks["leer.txt"])  # 0 Byte zählt nicht als Duplikat

    def test_validation_and_atomic(self):
        self.ingest(self.sample_files())
        before = self.store.info("alpha").files
        bad = [
            [b'{"v":2,"collection":"alpha","generated":"x","roots":[{"id":"users"}]}'],
            [b'{"v":1,"collection":"beta","generated":"x","roots":[{"id":"users"}]}'],
            index_lines("alpha", [("nope", "a.txt", 1)]),
            index_lines("alpha", [("users", "../etc/passwd", 1)]),
            index_lines("alpha", [("users", "/abs.txt", 1)]),
            index_lines("alpha", [("users", "a//b.txt", 1)]),
            index_lines("alpha", [("users", "a/./b.txt", 1)]),
            index_lines("alpha", [("users", "a.txt", 1), ("users", "a.txt", 2)]),
            index_lines("alpha", [("users", "a", 1), ("users", "a/b.txt", 2)]),
            index_lines("alpha", [("users", "a.txt", -1)]),
            index_lines("alpha", [("users", "a.txt", 1, T0, "NICHT-HEX")]),
            index_lines("alpha", [("users", "a.txt", 1)]) + [b"kein json"],
        ]
        for lines in bad:
            with self.subTest(lines=lines[-1][:60]):
                with self.assertRaises(HttpError) as cm:
                    self.store.ingest("alpha", iter(lines))
                self.assertEqual(cm.exception.status, 400)
                self.assertEqual(self.store.info("alpha").files, before)
        with self.assertRaises(HttpError) as cm:
            self.store.ingest("gibtsnicht", iter(index_lines("gibtsnicht", [])))
        self.assertEqual(cm.exception.status, 404)

    def test_reindex_keeps_decisions(self):
        self.ingest(self.sample_files())
        self.decide("folder", "users", "a/b", "delete")
        self.ingest(self.sample_files() + [("users", "a/b/neu.jpg", 50)], generated="2026-11-28T10:00:00Z")
        self.assertEqual(self.store.info("alpha").generated, "2026-11-28T10:00:00Z")
        self.assertEqual(self.eff("users", "a/b/neu.jpg"), "delete")
        self.assertEqual(self.eff("users", "a/top.txt"), None)

    def test_stale_preview_cleanup(self):
        files = self.sample_files()
        self.ingest(files)
        keep = pid("users", "a/b/c/x.jpg", 100, T0)
        gone = pid("users", "a/b/c/y.jpg", 200, T0 + 10)
        for p in (keep, gone):
            d = os.path.join(self.tmp, "previews", "alpha", p[:2])
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, p + ".webp"), "wb") as fh:
                fh.write(b"RIFF\0\0\0\0WEBPVP8 ")
        self.assertEqual(sorted(self.store.list_previews("alpha")), sorted([keep, gone]))
        res = self.ingest([f for f in files if "y.jpg" not in f[1]])
        self.assertEqual(res["previews_removed"], 1)
        self.assertEqual(list(self.store.list_previews("alpha")), [keep])

    def test_streaming_speed(self):
        files = [("users", f"d{i % 300}/s{i % 7}/f{i}.jpg", i + 1, T0 + i) for i in range(30000)]
        t0 = time.monotonic()
        res = self.ingest(files)
        dt = time.monotonic() - t0
        self.assertEqual(res["files"], 30000)
        self.assertLess(dt, 15)
        inf = self.store.info("alpha")
        with self.store.db() as c:
            root = self.store.dir_by_path(c, inf, 0, "")
            self.assertEqual(root[cards.D_N], 30000)
            self.assertEqual(root[cards.D_B], sum(range(1, 30001)))


if __name__ == "__main__":
    unittest.main()

"""Videoclips (Sync, Aufräumen, Range-Auslieferung), Finder-Liste, decide-batch."""

import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from helpers import CONFIG, T0, StoreCase, index_lines, pid
from test_server import WEBP, ServerCase, make_tar

from tidy import store as store_mod
from tidy.store import Config, HttpError, Store


def mp4(n: int, seed: int = 0) -> bytes:
    """Minimal gültiger MP4-Anfang (``ftyp`` ab Byte 4) + Füllbytes."""
    head = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2"
    body = bytes((i * 7 + seed) % 251 for i in range(max(0, n - len(head))))
    return (head + body)[:n] if n >= len(head) else head


VID = ("users", "clips/a.mp4", 5_000_000, T0, True, None, 1)
VID2 = ("users", "clips/b.mp4", 6_000_000, T0 + 5, True, None, 1)
VID_NOCLIP = ("users", "clips/c.mp4", 7_000_000, T0 + 9, True)


def vid_id(f):
    return pid(f[0], f[1], f[2], f[3])


class ClipStoreTest(StoreCase):
    def test_v_flag_validation(self):
        bad = [
            [("users", "x.mp4", 10, T0, True, None, 2)],
            [("users", "x.mp4", 10, T0, True, None, True)],
            [("users", "x.mp4", 10, T0, None, None, 1)],  # v ohne t
        ]
        for files in bad:
            with self.subTest(files=files), self.assertRaises(HttpError) as cm:
                self.ingest(files)
            self.assertEqual(cm.exception.status, 400)
        self.ingest([VID, VID_NOCLIP])
        inf = self.store.info("alpha")
        with self.store.db() as c:
            got = dict(c.execute(f"SELECT name, v FROM {inf.f}"))
        self.assertEqual(got, {"a.mp4": 1, "c.mp4": None})

    def test_stale_clip_cleanup(self):
        self.ingest([VID, VID2])
        for f in (VID, VID2):
            p = self.store.clip_path("alpha", vid_id(f))
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as fh:
                fh.write(mp4(100))
        self.assertEqual(sorted(self.store.list_clips("alpha")), sorted([vid_id(VID), vid_id(VID2)]))
        # b.mp4 bleibt im Index, verliert aber v:1 → Clip weg, Vorschau-ID bleibt gültig
        res = self.ingest([VID, VID2[:5]])
        self.assertEqual(res["clips_removed"], 1)
        self.assertEqual(list(self.store.list_clips("alpha")), [vid_id(VID)])
        res = self.ingest([("users", "andere.txt", 1)])
        self.assertEqual(res["clips_removed"], 1)
        self.assertEqual(list(self.store.list_clips("alpha")), [])

    def test_separate_preview_dir(self):
        other = tempfile.mkdtemp(prefix="tidy-pv-")
        try:
            st = Store(os.path.join(self.tmp, "data2"), Config.from_dict(CONFIG), preview_dir=other)
            st.ingest("alpha", iter(index_lines("alpha", [VID])))
            st.add_clips_tar("alpha", io.BytesIO(make_tar({f"{vid_id(VID)}.mp4": mp4(64)})))
            st.add_previews_tar("alpha", io.BytesIO(make_tar({f"{vid_id(VID)}.webp": WEBP})))
            self.assertTrue(os.path.isfile(os.path.join(other, "alpha", vid_id(VID)[:2], vid_id(VID) + ".webp")))
            self.assertTrue(os.path.isfile(os.path.join(other, "clips", "alpha", vid_id(VID)[:2], vid_id(VID) + ".mp4")))
            self.assertTrue(os.path.isfile(os.path.join(self.tmp, "data2", "tidy.db")))
            self.assertFalse(os.path.exists(os.path.join(self.tmp, "data2", "previews")))
            # nichts außer Vorschauen/Clips im Vorschau-Verzeichnis
            self.assertEqual(sorted(os.listdir(other)), ["alpha", "clips"])
            st.close()
        finally:
            shutil.rmtree(other, ignore_errors=True)

    def test_reserved_collection_name(self):
        with self.assertRaises(ValueError):
            Config.from_dict({"collections": {"clips": {"owner": "x"}}})


class ClipServerTest(ServerCase):
    def setUp(self):
        super().setUp()
        self.files = self.files + [VID, VID2, VID_NOCLIP]

    def upload_clips(self, entries, **kw):
        return self.req(self.sync, "POST", "/sync/v1/alpha/clips", body=make_tar(entries, **kw),
                        headers={"Content-Type": "application/x-tar"})

    def test_clip_sync_validation(self):
        st, _, _ = self.upload_clips({f"{vid_id(VID)}.mp4": mp4(100)})
        self.assertEqual(st, 409)  # noch kein Index
        self.upload_index()
        a, b = vid_id(VID), vid_id(VID2)
        st, _, data = self.upload_clips({f"{a}.mp4": mp4(300), f"./{b}.mp4": mp4(200, 3)})
        self.assertEqual(st, 200, data)
        self.assertEqual(json.loads(data), {"ok": True, "clips": 2})
        st, _, data = self.req(self.sync, "GET", "/sync/v1/alpha/clips")
        self.assertEqual(sorted(json.loads(data)), sorted([a, b]))
        noclip = vid_id(VID_NOCLIP)
        with mock.patch.object(store_mod, "MAX_CLIP", 1000):
            bad = {
                "unknown id": make_tar({f"{'a' * 24}.mp4": mp4(100)}),
                "preview but no v:1": make_tar({f"{noclip}.mp4": mp4(100)}),
                "not mp4": make_tar({f"{a}.mp4": b"\x00\x00\x00\x18moovxxxxxxxxxxxx"}),
                "short": make_tar({f"{a}.mp4": b"\x00\x00"}),
                "wrong ext": make_tar({f"{a}.mov": mp4(100)}),
                "traversal": make_tar({"../evil.mp4": mp4(100)}),
                "too large": make_tar({f"{a}.mp4": mp4(1001)}),
                "dir": make_tar({}, dirs=["subfolders"]),
                "one bad among good": make_tar({f"{a}.mp4": mp4(50), f"{noclip}.mp4": mp4(50)}),
                "no tar": b"kein tar",
            }
            for why, body in bad.items():
                with self.subTest(why):
                    st, _, data = self.req(self.sync, "POST", "/sync/v1/alpha/clips", body=body)
                    self.assertEqual(st, 400, data)
        # alles oder nichts: die alten Clips sind unverändert, kein Upload-Rest
        self.assertEqual(sorted(self.store.list_clips("alpha")), sorted([a, b]))
        with open(self.store.clip_path("alpha", a), "rb") as fh:
            self.assertEqual(fh.read(), mp4(300))
        self.assertEqual([x for x in os.listdir(self.store.clip_dir("alpha")) if x.startswith(".")], [])
        # neuer Index ohne v:1 für b → Clip weg
        files = [f for f in self.files if f[1] != VID2[1]] + [VID2[:5]]
        st, _, data = self.upload_index(files)
        self.assertEqual(json.loads(data)["clips_removed"], 1)
        self.assertEqual(list(self.store.list_clips("alpha")), [a])

    def test_range_serving(self):
        self.upload_index()
        a = vid_id(VID)
        body = mp4(700_000, 1)  # größer als ein 256-KiB-Stück
        self.upload_clips({f"{a}.mp4": body})
        url = f"/p/alpha/{a}.mp4"
        # ohne Range: alles, mit Accept-Ranges
        st, h, data = self.ui_get(url)
        self.assertEqual(st, 200)
        self.assertEqual(data, body)
        self.assertEqual(h["content-type"], "video/mp4")
        self.assertEqual(h["accept-ranges"], "bytes")
        self.assertEqual(h["content-length"], str(len(body)))
        self.assertIn("private", h["cache-control"])
        self.assertIn("immutable", h["cache-control"])
        self.assertIn("max-age=604800", h["cache-control"])
        self.assertIn("media-src 'self'", h["content-security-policy"])
        self.assertNotIn("content-encoding", h)
        # Safari-Folge: erst bytes=0-1, dann spätere Bereiche
        st, h, data = self.ui_get(url, headers={"Range": "bytes=0-1"})
        self.assertEqual((st, data), (206, body[:2]))
        self.assertEqual(h["content-range"], f"bytes 0-1/{len(body)}")
        self.assertEqual(h["content-length"], "2")
        st, h, data = self.ui_get(url, headers={"Range": "bytes=300000-"})
        self.assertEqual((st, data), (206, body[300000:]))
        self.assertEqual(h["content-range"], f"bytes 300000-{len(body) - 1}/{len(body)}")
        st, h, data = self.ui_get(url, headers={"Range": "bytes=1000-1999"})
        self.assertEqual((st, data), (206, body[1000:2000]))
        st, h, data = self.ui_get(url, headers={"Range": f"bytes=650000-{len(body) + 999}"})  # Ende hinter Dateiende
        self.assertEqual((st, data), (206, body[650000:]))
        st, h, data = self.ui_get(url, headers={"Range": "bytes=-10"})
        self.assertEqual((st, data), (206, body[-10:]))
        # nicht erfüllbar
        for r in (f"bytes={len(body)}-", f"bytes={len(body) + 5}-{len(body) + 9}", "bytes=-0"):
            with self.subTest(r):
                st, h, data = self.ui_get(url, headers={"Range": r})
                self.assertEqual(st, 416)
                self.assertEqual(h["content-range"], f"bytes */{len(body)}")
                self.assertEqual(data, b"")
        # ignoriert: mehrere Bereiche, Unsinn, If-Range passt nicht
        for hdrs in ({"Range": "bytes=0-1,5-6"}, {"Range": "items=0-1"}, {"Range": "bytes=5-2"},
                     {"Range": "bytes=0-1", "If-Range": '"anders"'}):
            with self.subTest(hdrs):
                st, _, data = self.ui_get(url, headers=hdrs)
                self.assertEqual((st, len(data)), (200, len(body)))
        st, _, data = self.ui_get(url, headers={"Range": "bytes=0-1", "If-Range": f'"{a}"'})
        self.assertEqual((st, data), (206, body[:2]))
        st, _, _ = self.ui_get(url, headers={"If-None-Match": f'"{a}"'})
        self.assertEqual(st, 304)
        # HEAD: Kopf ohne Body
        st, h, data = self.req(self.ui, "HEAD", url, headers={"X-Forwarded-Preferred-Username": "anna", "Range": "bytes=0-99"})
        self.assertEqual((st, h["content-length"], data), (206, "100", b""))
        # Zugriff
        self.assertEqual(self.ui_get(f"/p/beta/{a}.mp4")[0], 403)
        self.assertEqual(self.ui_get(url, user=None)[0], 401)
        self.assertEqual(self.ui_get(f"/p/alpha/{vid_id(VID2)}.mp4")[0], 404)  # (noch) nicht hochgeladen

    def test_range_keepalive_sequence(self):
        """Mehrere Range-Anfragen auf EINER Verbindung (wie ein Browser)."""
        import http.client

        self.upload_index()
        a = vid_id(VID)
        body = mp4(40_000, 2)
        self.upload_clips({f"{a}.mp4": body})
        conn = http.client.HTTPConnection("127.0.0.1", self.ui.server_address[1], timeout=10)
        try:
            for rng, want in (("bytes=0-1", body[:2]), ("bytes=2-", body[2:]), ("bytes=39990-", body[39990:])):
                conn.request("GET", f"/p/alpha/{a}.mp4", headers={"X-Forwarded-Preferred-Username": "anna", "Range": rng})
                r = conn.getresponse()
                self.assertEqual((r.status, r.read()), (206, want))
        finally:
            conn.close()


class FinderAndBatchTest(ServerCase):
    def setUp(self):
        super().setUp()
        self.files = self.files + [
            VID, VID2, VID_NOCLIP,
            ("users", "a/sub/k.txt", 50, T0 - 100),
            ("users", "a/Zeta.jpg", 300, T0 + 50, True),
            ("users", "notes/n.txt", 10, T0, None, "Ein Text"),
        ]

    def post(self, path, obj, user="anna"):
        st, _, data = self.req(self.ui, "POST", path, body=json.dumps(obj).encode(),
                               headers={"Content-Type": "application/json", "X-Tidy": "1", "X-Forwarded-Preferred-Username": user})
        return st, json.loads(data or b"{}")

    def finder(self, **q):
        from urllib.parse import urlencode

        return self.ui_json("/api/c/alpha/contents?" + urlencode({"view": "finder", **q}))

    def test_finder_listing(self):
        self.upload_index()
        res = self.finder(root="users", path="a", sort="name")
        self.assertEqual(res["folders_total"], 1)
        self.assertEqual(res["files_total"], 3)
        self.assertEqual(res["total"], 4)
        names = [(i["type"], i["name"]) for i in res["items"]]
        self.assertEqual(names, [("folder", "sub"), ("file", "x.jpg"), ("file", "y.jpg"), ("file", "Zeta.jpg")])
        self.assertEqual(res["items"][0]["status"], "open")
        self.assertEqual([i["name"] for i in self.finder(root="users", path="a", sort="size")["items"]][1:], ["Zeta.jpg", "y.jpg", "x.jpg"])
        self.assertEqual([i["name"] for i in self.finder(root="users", path="a", sort="date")["items"]][1:], ["Zeta.jpg", "x.jpg", "y.jpg"])
        # Seiten über die Grenze Ordner → Dateien
        p1 = self.finder(root="users", path="a", sort="name", offset=0, limit=2)
        p2 = self.finder(root="users", path="a", sort="name", offset=2, limit=2)
        self.assertEqual([i["name"] for i in p1["items"] + p2["items"]], ["sub", "x.jpg", "y.jpg", "Zeta.jpg"])
        # Clip-Flag + Text ohne Vorschau
        clips = {i["name"]: i["clip"] for i in self.finder(root="users", path="clips")["items"]}
        self.assertEqual(clips, {"a.mp4": True, "b.mp4": True, "c.mp4": False})
        notes = self.finder(root="users", path="notes")["items"]
        self.assertEqual(notes[0]["text"], "Ein Text")
        # Stapel: nur die Art
        res = self.finder(root="users", path="viel", type="pile", kind="text", limit=500)
        self.assertEqual(res["total"], 600)
        self.assertEqual(len(res["items"]), 500)
        self.assertTrue(res["title"].startswith("600 "), res["title"])
        st, _, _ = self.ui_get("/api/c/alpha/contents?view=finder&root=users&path=a&sort=bogus")
        self.assertEqual(st, 400)

    def test_decide_batch(self):
        self.upload_index()
        items = [{"type": "file", "root": "users", "path": p} for p in ("viel/f1.txt", "viel/f2.txt", "viel/f3.txt")]
        st, res = self.post("/api/c/alpha/decide-batch", {"items": items + [items[0]], "action": "delete"})
        self.assertEqual(st, 200, res)
        self.assertEqual((res["count"], res["skipped"], res["undo_depth"]), (3, 0, 1))
        self.assertEqual(sorted(res["keys"]), sorted(f"users|{i['path']}|file|" for i in items))
        self.assertIn("Löschen: 3 Einträge in viel", res["title"])
        self.assertIsNotNone(res["new"])
        eff = {i["name"]: (i["effective"] or {}).get("action") for i in self.finder(root="users", path="viel", sort="name", limit=500)["items"]}
        self.assertEqual((eff["f1.txt"], eff["f2.txt"], eff["f3.txt"], eff["f4.txt"]), ("delete", "delete", "delete", None))
        # EIN Rückgängig-Schritt nimmt alle drei zurück
        st, res = self.post("/api/c/alpha/undo", {})
        self.assertEqual((st, res["count"], res["undo_depth"]), (200, 3, 0))
        eff = {i["name"]: i["effective"] for i in self.finder(root="users", path="viel", sort="name", limit=500)["items"]}
        self.assertIsNone(eff["f1.txt"])
        # gemischt: Ordner + Stapel + verschwundene Datei
        st, res = self.post("/api/c/alpha/decide-batch", {"action": "archive", "items": [
            {"type": "folder", "root": "users", "path": "a/sub"},
            {"type": "pile", "root": "users", "path": "viel", "kind": "text"},
            {"type": "file", "root": "users", "path": "gibts/nicht.txt"},
        ]})
        self.assertEqual(st, 200, res)
        self.assertEqual((res["count"], res["skipped"]), (2, 1))

    def test_decide_batch_confirm_and_validation(self):
        self.upload_index()
        many = [{"type": "file", "root": "users", "path": f"viel/f{i}.txt"} for i in range(501)]
        st, res = self.post("/api/c/alpha/decide-batch", {"items": many, "action": "delete"})
        self.assertEqual((st, res.get("code"), res.get("n")), (409, "confirm_required", 501))
        st, res = self.post("/api/c/alpha/decide-batch", {"items": many, "action": "delete", "confirmed": True})
        self.assertEqual((st, res["count"], res["undo_depth"]), (200, 501, 1))
        # Archiv braucht keine Bestätigung
        st, res = self.post("/api/c/alpha/decide-batch", {"items": many, "action": "archive"})
        self.assertEqual(st, 200)
        bad = [
            {"items": many[:1], "action": "split"},
            {"items": many[:1], "action": "nope"},
            {"items": [], "action": "keep"},
            {"items": "x", "action": "keep"},
            {"items": [{"type": "file", "root": "users", "path": "../x"}], "action": "keep"},
            {"items": [{"type": "folder", "root": "users", "path": ""}], "action": "keep"},
            {"items": [{"type": "pile", "root": "users", "path": "viel", "kind": "quatsch"}], "action": "keep"},
            {"items": [{"type": "file", "root": "nirgends", "path": "a.txt"}], "action": "keep"},
        ]
        for body in bad:
            with self.subTest(body=str(body)[:60]):
                st, _ = self.post("/api/c/alpha/decide-batch", body)
                self.assertEqual(st, 400)
        st, res = self.post("/api/c/alpha/decide-batch", {"items": [{"type": "file", "root": "users", "path": "weg.txt"}], "action": "keep"})
        self.assertEqual((st, res.get("code")), (409, "gone"))
        # CSRF/Zugriff wie bei decide
        st, _, _ = self.req(self.ui, "POST", "/api/c/alpha/decide-batch", body=b"{}", headers={"Content-Type": "application/json", "X-Forwarded-Preferred-Username": "anna"})
        self.assertEqual(st, 403)
        st, _ = self.post("/api/c/beta/decide-batch", {"items": many[:1], "action": "keep"})
        self.assertEqual(st, 403)


if __name__ == "__main__":
    unittest.main()

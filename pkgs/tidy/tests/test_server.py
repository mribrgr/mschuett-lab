"""HTTP-Ende-zu-Ende: beide Listener auf freien Ports, echte Requests."""

import gzip
import http.client
import io
import json
import os
import shutil
import socket
import tarfile
import tempfile
import threading
import unittest

from helpers import CONFIG, T0, gz, index_lines, pid

from tidy import server
from tidy.store import Config, Store

WEBP = b"RIFF\x1a\x00\x00\x00WEBPVP8L\x0d\x00\x00\x00/\x00\x00\x00\x10\x07\x10\x11\x11\x88\x88\xfe\x07\x00"


def make_tar(entries: dict[str, bytes], dirs: list[str] = ()) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for d in dirs:
            ti = tarfile.TarInfo(d)
            ti.type = tarfile.DIRTYPE
            tf.addfile(ti)
        for name, data in entries.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


class ServerCase(unittest.TestCase):
    dev_user = None

    def setUp(self):
        self._log = server.log
        server.log = lambda msg: None  # Request-Zeilen in Tests unterdrücken
        self.tmp = tempfile.mkdtemp(prefix="tidy-srv-")
        self.store = Store(self.tmp, Config.from_dict(CONFIG))
        self.ui, self.sync = server.make_servers(self.store, ("127.0.0.1", 0), ("127.0.0.1", 0), "X-Forwarded-Preferred-Username", self.dev_user)
        for s in (self.ui, self.sync):
            threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.files = [
            ("users", "a/x.jpg", 100, T0, True),
            ("users", "a/y.jpg", 200, T0, True),
            ("users", "b/z.txt", 5, T0, None, "Hallo"),
        ] + [("users", f"viel/f{i}.txt", 1) for i in range(600)]

    def tearDown(self):
        for s in (self.ui, self.sync):
            s.shutdown()
            s.server_close()
        self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        server.log = self._log

    def req(self, srv, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        data = r.read()
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        conn.close()
        if hdrs.get("content-encoding") == "gzip":
            data = gzip.decompress(data)
        return r.status, hdrs, data

    def ui_get(self, path, user="anna", headers=None):
        h = dict(headers or {})
        if user:
            h["X-Forwarded-Preferred-Username"] = user
        return self.req(self.ui, "GET", path, headers=h)

    def ui_json(self, path, user="anna"):
        st, h, data = self.ui_get(path, user)
        self.assertEqual(st, 200, data)
        return json.loads(data)

    def ui_post(self, path, obj, user="anna", csrf=True, ctype="application/json"):
        h = {"Content-Type": ctype}
        if user:
            h["X-Forwarded-Preferred-Username"] = user
        if csrf:
            h["X-Tidy"] = "1"
        st, hd, data = self.req(self.ui, "POST", path, body=json.dumps(obj).encode(), headers=h)
        return st, json.loads(data) if data else None

    def upload_index(self, files=None, collection="alpha"):
        body = gz(index_lines(collection, files if files is not None else self.files))
        return self.req(self.sync, "POST", f"/sync/v1/{collection}/index", body=body,
                        headers={"Content-Type": "application/x-ndjson", "Content-Encoding": "gzip"})


class SmugglingTest(ServerCase):
    """Ein ungelesener Body darf nie als nächste Anfrage gelten: oauth2-proxy lässt Icons ohne Login samt Body durch."""

    def roh(self, daten: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", self.ui.server_address[1]), timeout=5) as c:
            c.sendall(daten)
            c.shutdown(socket.SHUT_WR)
            return b"".join(iter(lambda: c.recv(65536), b""))

    def pruefe(self, kopf: bytes, vor: bytes = b"", nach: bytes = b""):
        self.upload_index()
        innen = b"GET /api/me HTTP/1.1\r\nHost: x\r\nX-Forwarded-Preferred-Username: anna\r\n\r\n"
        body = vor + innen + nach
        antwort = self.roh(kopf.replace(b"@L", str(len(body)).encode()) + b"\r\n\r\n" + body)
        self.assertEqual(antwort.count(b"HTTP/1.1 "), 1, antwort[:600])
        self.assertNotIn(b"HTTP/1.1 200", antwort)

    def test_get_mit_body(self):
        self.pruefe(b"GET /icon.svg HTTP/1.1\r\nHost: x\r\nContent-Length: @L")

    def test_head_mit_body(self):
        self.pruefe(b"HEAD /icon.svg HTTP/1.1\r\nHost: x\r\nContent-Length: @L")

    def test_get_chunked(self):
        n = len(b"GET /api/me HTTP/1.1\r\nHost: x\r\nX-Forwarded-Preferred-Username: anna\r\n\r\n")
        self.pruefe(b"GET /icon.svg HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked", b"%x\r\n" % n, b"\r\n0\r\n\r\n")

    def test_get_ohne_body_haelt_verbindung(self):
        a = b"GET /healthz HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n"
        self.assertEqual(self.roh(a + a).count(b"HTTP/1.1 200"), 2)


class SyncTest(ServerCase):
    def test_health(self):
        self.assertEqual(self.req(self.sync, "GET", "/healthz")[2], b"ok")
        self.assertEqual(self.req(self.ui, "GET", "/healthz")[2], b"ok")

    def test_index_upload_and_unknown(self):
        st, h, data = self.upload_index()
        self.assertEqual(st, 200, data)
        self.assertEqual(json.loads(data)["files"], 603)
        st, _, _ = self.req(self.sync, "POST", "/sync/v1/gibtsnicht/index", body=b"x", headers={"Content-Encoding": "gzip"})
        self.assertEqual(st, 404)
        st, _, data = self.req(self.sync, "POST", "/sync/v1/alpha/index", body=b"kaputt", headers={"Content-Encoding": "gzip"})
        self.assertEqual(st, 400)

    def test_index_chunked(self):
        body = gz(index_lines("alpha", self.files))
        conn = http.client.HTTPConnection("127.0.0.1", self.sync.server_address[1], timeout=30)
        conn.request("POST", "/sync/v1/alpha/index", body=iter([body[:1000], body[1000:]]),
                     headers={"Content-Encoding": "gzip", "Transfer-Encoding": "chunked"}, encode_chunked=True)
        r = conn.getresponse()
        self.assertEqual(r.status, 200, r.read())
        conn.close()

    def test_previews(self):
        self.upload_index()
        good = pid("users", "a/x.jpg", 100, T0)
        other = pid("users", "a/y.jpg", 200, T0)
        st, _, data = self.req(self.sync, "POST", "/sync/v1/alpha/previews", body=make_tar({f"{good}.webp": WEBP, f"./{other}.webp": WEBP}),
                               headers={"Content-Type": "application/x-tar"})
        self.assertEqual(st, 200, data)
        self.assertEqual(json.loads(data)["previews"], 2)
        st, _, data = self.req(self.sync, "GET", "/sync/v1/alpha/previews")
        self.assertEqual(sorted(json.loads(data)), sorted([good, other]))
        bad = [
            make_tar({"../evil.webp": WEBP}),
            make_tar({"nicht-hex.webp": WEBP}),
            make_tar({f"{good}.png": WEBP}),
            make_tar({f"{'a' * 24}.webp": WEBP}),  # unbekannte ID
            make_tar({f"{good}.webp": b"<svg>kein webp</svg>"}),
            make_tar({}, dirs=["subfolders"]),
            b"kein tar",
        ]
        for body in bad:
            with self.subTest(body=body[:40]):
                st, _, _ = self.req(self.sync, "POST", "/sync/v1/alpha/previews", body=body, headers={"Content-Type": "application/x-tar"})
                self.assertEqual(st, 400)
        # nach einem fehlgeschlagenen Upload ist nichts liegen geblieben
        self.assertEqual(sorted(self.store.list_previews("alpha")), sorted([good, other]))
        # neuer Index ohne y.jpg → Vorschau wird entfernt
        st, _, data = self.upload_index([f for f in self.files if f[1] != "a/y.jpg"])
        self.assertEqual(json.loads(data)["previews_removed"], 1)
        self.assertEqual(list(self.store.list_previews("alpha")), [good])

    def test_export_endpoints(self):
        self.upload_index()
        st, h, data = self.req(self.sync, "GET", "/sync/v1/alpha/export.json")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(data)["collection"], "alpha")
        st, h, data = self.req(self.sync, "GET", "/sync/v1/alpha/export.nix")
        self.assertEqual(st, 200)
        self.assertIn('attachment; filename="alpha.nix"', h["content-disposition"])
        self.assertIn(b'collection = "alpha";', data)


class UITest(ServerCase):
    def setUp(self):
        super().setUp()
        self.upload_index()

    def test_security_headers_and_static(self):
        st, h, data = self.ui_get("/", user=None)
        self.assertEqual(st, 200)
        self.assertIn("default-src 'self'", h["content-security-policy"])
        self.assertIn("frame-ancestors 'none'", h["content-security-policy"])
        self.assertEqual(h["x-content-type-options"], "nosniff")
        self.assertEqual(h["referrer-policy"], "no-referrer")
        self.assertIn("noindex", h["x-robots-tag"])
        st, h, _ = self.ui_get("/", user=None, headers={"If-None-Match": h["etag"]})
        self.assertEqual(st, 304)
        st, h, _ = self.ui_get("/gibtsnicht", user=None)
        self.assertEqual(st, 404)
        self.assertIn("content-security-policy", h)
        st, _, _ = self.ui_get("/icon-192.png", user=None)
        self.assertIn(st, (200, 404))
        st, _, _ = self.ui_get("/../tidy.db", user=None)
        self.assertEqual(st, 404)

    def test_auth(self):
        st, _, _ = self.ui_get("/api/me", user=None)
        self.assertEqual(st, 401)
        me = self.ui_json("/api/me", user="anna")
        self.assertEqual([c["id"] for c in me["collections"]], ["alpha"])
        self.assertEqual(me["collections"][0]["label"], "Meine Dateien")
        me = self.ui_json("/api/me", user="admin")
        labels = {c["id"]: c["label"] for c in me["collections"]}
        self.assertEqual(labels, {"alpha": "Annas Dateien", "beta": "Meine Dateien"})
        # Kanidm-SPN name@domain
        self.assertEqual(self.ui_json("/api/me", user="anna@idm.example")["user"], "anna")
        st, _, _ = self.ui_get("/api/c/beta/queue", user="anna")
        self.assertEqual(st, 403)
        st, _, _ = self.ui_get("/api/c/beta/export.nix", user="anna")
        self.assertEqual(st, 403)
        st, _, _ = self.ui_get("/api/c/gibtsnicht/queue", user="anna")
        self.assertEqual(st, 403)

    def test_csrf(self):
        body = {"type": "folder", "root": "users", "path": "a", "action": "keep"}
        st, _ = self.ui_post("/api/c/alpha/decide", body, csrf=False)
        self.assertEqual(st, 403)
        st, _ = self.ui_post("/api/c/alpha/decide", body, ctype="text/plain")
        self.assertEqual(st, 403)
        st, _ = self.ui_post("/api/c/alpha/decide", body, user=None)
        self.assertEqual(st, 401)
        st, _ = self.ui_post("/api/c/beta/decide", body, user="anna")
        self.assertEqual(st, 403)

    def test_decide_confirm_undo_flow(self):
        q = self.ui_json("/api/c/alpha/queue?limit=5")
        self.assertEqual([k["title"] for k in q["cards"]], ["viel", "a", "b"])
        self.assertTrue(q["cards"][0]["confirm"])
        body = {"type": "folder", "root": "users", "path": "viel", "action": "delete"}
        st, res = self.ui_post("/api/c/alpha/decide", body)
        self.assertEqual(st, 409)
        self.assertEqual(res["code"], "confirm_required")
        st, res = self.ui_post("/api/c/alpha/decide", dict(body, confirmed=True))
        self.assertEqual(st, 200, res)
        self.assertEqual(res["progress"]["decided_files"], 600)
        self.assertEqual(res["undo_depth"], 1)
        st, res = self.ui_post("/api/c/alpha/decide", {"type": "folder", "root": "users", "path": "a", "note": "gehört zum Shop"})
        self.assertEqual(st, 200)
        self.assertEqual(res["undo_depth"], 1)  # Notizen kommen nicht auf den Stapel
        st, res = self.ui_post("/api/c/alpha/decide", {"type": "folder", "root": "users", "path": "", "action": "delete"})
        self.assertEqual(st, 400)  # Wurzel
        st, res = self.ui_post("/api/c/alpha/decide", {"type": "file", "root": "users", "path": "a/weg.jpg", "action": "delete"})
        self.assertEqual(st, 409)
        st, res = self.ui_post("/api/c/alpha/decide", {"type": "file", "root": "users", "path": "../x", "action": "delete"})
        self.assertEqual(st, 400)
        q = self.ui_json("/api/c/alpha/queue?limit=5")
        self.assertEqual([k["title"] for k in q["cards"]], ["a", "b"])
        self.assertEqual(q["cards"][0]["own"]["note"], "gehört zum Shop")
        st, res = self.ui_post("/api/c/alpha/undo", {})
        self.assertEqual(st, 200)
        self.assertEqual(res["keys"], ["users|viel|folder|"])
        st, res = self.ui_post("/api/c/alpha/undo", {})
        self.assertEqual(st, 409)
        erg = self.ui_json("/api/c/alpha/result")
        self.assertEqual(erg["notes"][0]["note"], "gehört zum Shop")
        self.assertEqual(erg["location"], "homelab/tidy/alpha.nix")
        self.assertEqual(erg["command"], "sudo tidy plan alpha")

    def test_other_endpoints(self):
        k = self.ui_json("/api/c/alpha/node")
        self.assertEqual(k["level"], "collection")
        k = self.ui_json("/api/c/alpha/node?root=users&path=a")
        self.assertEqual(k["crumbs"][-1]["label"], "a")
        i = self.ui_json("/api/c/alpha/contents?type=folder&root=users&path=a")
        self.assertEqual(i["total"], 2)
        i = self.ui_json("/api/c/alpha/contents?type=file&root=users&path=b/z.txt")
        self.assertEqual(i["file"]["text"], "Hallo")
        v = self.ui_json("/api/c/alpha/suggestions")
        self.assertIsInstance(v["groups"], list)
        st, h, data = self.ui_get("/api/c/alpha/export.json")
        self.assertEqual(st, 200)
        self.assertEqual(self.ui_get("/api/c/alpha/node?root=users&path=../../etc")[0], 400)
        self.assertEqual(self.ui_get("/api/c/alpha/node?root=users&path=gibts/nicht")[0], 404)

    def test_gzip(self):
        st, h, data = self.ui_get("/api/c/alpha/queue", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(st, 200)
        self.assertEqual(h.get("content-encoding"), "gzip")
        json.loads(data)

    def test_export_streamed_gzip(self):
        self.ui_post("/api/c/alpha/decide", {"type": "folder", "root": "users", "path": "a", "action": "delete"})
        st, h, data = self.ui_get("/api/c/alpha/export.json", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(st, 200)
        self.assertEqual(h.get("transfer-encoding"), "chunked")
        self.assertEqual(h.get("content-encoding"), "gzip")
        self.assertIn("content-security-policy", h)
        doc = json.loads(data)
        self.assertEqual([r["path"] for r in doc["rules"]], ["a"])
        st, h, data = self.ui_get("/api/c/alpha/export.nix")
        self.assertIn(b'path = "a"; action = "delete";', data)

    def test_preview_access(self):
        good = pid("users", "a/x.jpg", 100, T0)
        self.req(self.sync, "POST", "/sync/v1/alpha/previews", body=make_tar({f"{good}.webp": WEBP}))
        st, h, data = self.ui_get(f"/p/alpha/{good}.webp")
        self.assertEqual(st, 200)
        self.assertEqual(data, WEBP)
        self.assertEqual(h["content-type"], "image/webp")
        self.assertIn("immutable", h["cache-control"])
        self.assertEqual(self.ui_get(f"/p/beta/{good}.webp")[0], 403)
        self.assertEqual(self.ui_get(f"/p/alpha/{good}.webp", user=None)[0], 401)
        self.assertEqual(self.ui_get(f"/p/alpha/{'0' * 24}.webp")[0], 404)
        self.assertEqual(self.ui_get("/p/alpha/../../tidy.db")[0], 404)

    def test_suggestion_apply_via_api(self):
        files = self.files + [("users", "dl/setup.exe", 5000), ("users", "dl/Thumbs.db", 9)]
        self.upload_index(files)
        st, res = self.ui_post("/api/c/alpha/suggestions/installer/apply", {})
        self.assertEqual(st, 200, res)
        self.assertEqual(res["files"], 1)
        st, res = self.ui_post("/api/c/alpha/suggestions/installer/apply", {})
        self.assertEqual(st, 409)
        st, res = self.ui_post("/api/c/alpha/suggestions/gibtsnicht/apply", {})
        self.assertEqual(st, 404)


class NoIndexTest(ServerCase):
    def test_no_index_yet(self):
        me = self.ui_json("/api/me")
        self.assertIsNone(me["collections"][0]["index_generated"])
        st, _, data = self.ui_get("/api/c/alpha/queue")
        self.assertEqual(st, 409)
        self.assertEqual(json.loads(data)["code"], "no_index")


class DevUserTest(ServerCase):
    dev_user = "anna"

    def test_dev_user_fallback(self):
        self.assertEqual(self.ui_json("/api/me", user=None)["user"], "anna")
        self.assertEqual(self.ui_json("/api/me", user="admin")["user"], "admin")


if __name__ == "__main__":
    unittest.main()

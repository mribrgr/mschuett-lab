"""HTTP: UI/API-Listener (hinter oauth2-proxy) und Sync-Listener (NAS).

UI/API vertraut dem Nutzer-Header nur, weil er auf 127.0.0.1 lauscht und
allein der oauth2-proxy im selben Pod ihn erreicht. Der Sync-Listener hat
keine eigene Anmeldung — erreichbar nur über den SSH-Tunnel des NAS
(CiliumNetworkPolicy: nur ``host``).

Sync: GET /healthz · POST /sync/v1/<c>/index (NDJSON, gzip) · GET|POST
/sync/v1/<c>/{previews,clips} (Liste bzw. tar <id>.webp|<id>.mp4) · GET
/sync/v1/<c>/export.{json,nix}.
UI: GET /api/me, /api/c/<c>/{queue,node,contents,progress,result,game,
suggestions[/<id>],export.nix,export.json}, /p/<c>/<id>.{webp,mp4} (Range) ·
POST /api/c/<c>/{decide,decide-batch,undo,suggestions/<id>/{apply,exclude,
note,hide}} nur mit Content-Type application/json und X-Tidy: 1.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import mimetypes
import os
import re
import sys
import threading
import time
import zlib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, unquote, urlsplit

from . import cards, export, kinds, game, places, suggest
from .store import ACTIONS, ID_RE, MAX_LINE, NAME_RE, TYPES, UP_ACTIONS, Config, HttpError, Store, is_big, now_iso, valid_relpath

CSP = (
    # Kartenkacheln (Orte ergänzen) nur von OpenStreetMap; Leaflet selbst liefert Tidy aus.
    "default-src 'self'; img-src 'self' data: blob: https://tile.openstreetmap.org; media-src 'self'; style-src 'self'; script-src 'self'; "
    "connect-src 'self'; manifest-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
SECURITY_HEADERS = (
    ("Content-Security-Policy", CSP),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "no-referrer"),
    ("X-Robots-Tag", "noindex, nofollow"),
    ("X-Frame-Options", "DENY"),
    ("Permissions-Policy", "camera=(), microphone=(), geolocation=(), interest-cohort=()"),
    ("Cross-Origin-Opener-Policy", "same-origin"),
)
MAX_JSON = 256 * 1024
MAX_BATCH_JSON = 2 * 1024 * 1024  # decide-batch: bis zu 10.000 Einträge
MAX_BATCH_ITEMS = 10_000
BATCH_COUNT_CAP = 10  # eine Sammelentscheidung zählt höchstens 10× fürs Tagesziel
BATCH_ACTIONS = ("keep", "delete", "archive", "private", "later", "reset")
MAX_UPLOAD = 2 * 1024 * 1024 * 1024
CLIP_CHUNK = 256 * 1024
RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
API_RE = re.compile(r"^/api/c/([a-z0-9][a-z0-9_-]{0,63})/([a-z.-]+)(?:/([a-z_]+)(?:/([a-z]+))?)?$")
SYNC_RE = re.compile(r"^/sync/v1/([a-z0-9][a-z0-9_-]{0,63})/([a-z.]+)$")
PREVIEW_RE = re.compile(r"^/p/([a-z0-9][a-z0-9_-]{0,63})/([0-9a-f]{24})\.(webp|mp4)$")
OPTIONAL_STATIC = ("apple-touch-icon.png", "icon-192.png", "icon-512.png")


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sys.stdout.write(f"{ts} {msg}\n")
    sys.stdout.flush()


class Body(io.RawIOBase):
    """Begrenzter Lesestrom über dem Request-Body (Content-Length oder chunked)."""

    def __init__(self, rfile, length: int | None, chunked: bool, limit: int):
        super().__init__()
        self.f = rfile
        self.left = length
        self.chunked = chunked
        self.chunk_left = 0
        self.eof = False
        self.limit = limit
        self.total = 0

    def readable(self) -> bool:
        return True

    def _next_chunk(self) -> None:
        line = self.f.readline(1024)
        try:
            size = int(line.split(b";")[0].strip(), 16)
        except ValueError:
            raise HttpError(400, "broken chunked encoding")
        if size == 0:
            while True:
                t = self.f.readline(1024)
                if t in (b"\r\n", b"\n", b""):
                    break
            self.eof = True
        self.chunk_left = size

    def _read(self, n: int) -> bytes:
        if self.eof or n <= 0:
            return b""
        if self.chunked:
            if self.chunk_left == 0:
                self._next_chunk()
                if self.eof:
                    return b""
            data = self.f.read(min(n, self.chunk_left))
            self.chunk_left -= len(data)
            if self.chunk_left == 0:
                self.f.readline(8)
        else:
            if self.left is None or self.left <= 0:
                self.eof = True
                return b""
            data = self.f.read(min(n, self.left))
            self.left -= len(data)
        if not data:
            self.eof = True
        self.total += len(data)
        if self.total > self.limit:
            raise HttpError(413, "too large")
        return data

    def readinto(self, b) -> int:
        data = self._read(len(b))
        b[: len(data)] = data
        return len(data)

    def read_all(self, limit: int) -> bytes:
        parts = []
        size = 0
        while True:
            d = self._read(1 << 16)
            if not d:
                break
            size += len(d)
            if size > limit:
                raise HttpError(413, "too large")
            parts.append(d)
        return b"".join(parts)

    def drain(self) -> None:
        try:
            while self._read(1 << 16):
                pass
        except Exception:
            pass


def iter_lines(f):
    while True:
        line = f.readline(MAX_LINE + 1)
        if not line:
            return
        yield line


def load_static() -> dict[str, tuple[bytes, str, str]]:
    out = {}
    root = resources.files("tidy") / "static"

    def walk(node, prefix=""):
        for child in node.iterdir():
            name = prefix + child.name
            if child.is_dir():
                walk(child, name + "/")
            elif child.is_file():
                data = child.read_bytes()
                if name.endswith(".webmanifest"):
                    ctype = "application/manifest+json"
                elif name.endswith(".js"):
                    ctype = "text/javascript; charset=utf-8"
                elif name.endswith(".css"):
                    ctype = "text/css; charset=utf-8"
                elif name.endswith(".html"):
                    ctype = "text/html; charset=utf-8"
                elif name.endswith(".svg"):
                    ctype = "image/svg+xml"
                else:
                    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
                etag = '"' + hashlib.sha256(data).hexdigest()[:20] + '"'
                out["/" + name] = (data, ctype, etag)

    walk(root)
    if "/index.html" in out:
        out["/"] = out["/index.html"]
    return out


class App:
    def __init__(self, store: Store, user_header: str, dev_user: str | None):
        self.store = store
        self.config = store.config
        self.user_header = user_header
        self.dev_user = dev_user
        self.static = load_static()


# ── Basis-Handler ────────────────────────────────────────────────────────────


class BaseHandler(BaseHTTPRequestHandler):
    server_version = "tidy"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    app: App
    kind = "?"

    def log_message(self, fmt, *args):  # Standard-Logging aus
        pass

    def setup(self):
        super().setup()
        self._status = 0
        self._sent = 0
        self._user = "-"

    def _finish_log(self, t0: float) -> None:
        path = urlsplit(self.path).path
        ms = int((time.monotonic() - t0) * 1000)
        log(f"{self.kind} {self.command} {path} {self._status} {self._sent}B {ms}ms {self._user}")

    def send(self, status: int, body: bytes, ctype: str, headers: dict | None = None, compress: bool = True) -> None:
        if compress and len(body) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body, 5)
            headers = dict(headers or {})
            headers["Content-Encoding"] = "gzip"
            headers["Vary"] = "Accept-Encoding"
        self._status = status
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in SECURITY_HEADERS:
            self.send_header(k, v)
        hdrs = headers or {}
        if "Cache-Control" not in hdrs:
            self.send_header("Cache-Control", "no-store")
        for k, v in hdrs.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self._sent = len(body)

    def send_stream(self, status: int, parts, ctype: str, headers: dict | None = None) -> None:
        """Antwort in Stücken (Transfer-Encoding: chunked), optional gzip —
        große Exporte liegen so nie als Ganzes im Speicher."""
        gz = "gzip" in (self.headers.get("Accept-Encoding") or "")
        comp = zlib.compressobj(5, zlib.DEFLATED, 31) if gz else None
        self._status = status
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Transfer-Encoding", "chunked")
        for k, v in SECURITY_HEADERS:
            self.send_header(k, v)
        self.send_header("Cache-Control", "no-store")
        if gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        buf: list[bytes] = []
        size = 0

        def emit(data: bytes) -> None:
            nonlocal size
            if comp is not None:
                data = comp.compress(data)
            if data:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                size += len(data)

        pending = 0
        for part in parts:
            b = part.encode("utf-8")
            buf.append(b)
            pending += len(b)
            if pending >= 1 << 16:
                emit(b"".join(buf))
                buf.clear()
                pending = 0
        if buf:
            emit(b"".join(buf))
        if comp is not None:
            tail = comp.flush()
            if tail:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(tail), tail))
                size += len(tail)
        self.wfile.write(b"0\r\n\r\n")
        self._sent = size

    def send_json(self, status: int, obj, headers: dict | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send(status, body, "application/json; charset=utf-8", headers)

    def send_text(self, status: int, text: str, headers: dict | None = None) -> None:
        self.send(status, text.encode("utf-8"), "text/plain; charset=utf-8", headers)

    def fail(self, e: HttpError) -> None:
        obj = {"error": e.message}
        obj.update(e.extra)
        self.send_json(e.status, obj)

    def body(self, limit: int) -> Body:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            return Body(self.rfile, None, True, limit)
        cl = self.headers.get("Content-Length")
        if cl is None:
            raise HttpError(411, "Content-Length missing")
        try:
            n = int(cl)
        except ValueError:
            raise HttpError(400, "invalid Content-Length")
        if n < 0 or n > limit:
            raise HttpError(413, "too large")
        return Body(self.rfile, n, False, limit)

    def query(self) -> dict[str, str]:
        q = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        return {k: v[0] for k, v in q.items()}

    def _body_angekuendigt(self) -> bool:
        h = self.headers
        return bool(h.get_all("Transfer-Encoding")) or any(v.strip() != "0" for v in h.get_all("Content-Length") or ())

    def _run(self, fn):
        t0 = time.monotonic()
        # ⚠️ Ein ungelesener Body gälte auf derselben Verbindung als nächste Anfrage, samt frei gewähltem Nutzer-Header:
        # oauth2-proxy lässt die Icons ohne Login durch, mit Body. Darum GET/HEAD nur ohne Body, und nach allem mit
        # Body ist die Verbindung zu Ende.
        if self._body_angekuendigt():
            self.close_connection = True
        try:
            if self.command != "POST" and self._body_angekuendigt():
                raise HttpError(400, "Body nicht erlaubt")
            fn()
        except HttpError as e:
            if self.command == "POST":
                self.close_connection = True
            try:
                self.fail(e)
            except OSError:
                pass
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as e:  # noqa: BLE001
            import traceback

            traceback.print_exc()
            self.close_connection = True
            try:
                self.send_json(500, {"error": "interner Fehler"})
            except OSError:
                pass
            log(f"FEHLER {type(e).__name__}: {e}")
        finally:
            self._finish_log(t0)


# ── Sync ─────────────────────────────────────────────────────────────────────


class SyncHandler(BaseHandler):
    kind = "sync"

    def do_GET(self):
        self._run(self._get)

    def do_POST(self):
        self._run(self._post)

    def _coll(self, s: str) -> str:
        if s not in self.app.config.collections:
            raise HttpError(404, "unknown collection")
        return s

    def _get(self):
        path = urlsplit(self.path).path
        if path == "/healthz":
            return self.send_text(200, "ok")
        m = SYNC_RE.match(path)
        if not m:
            raise HttpError(404, "not found")
        s, what = self._coll(m.group(1)), m.group(2)
        st = self.app.store
        if what == "previews":
            return self.send_json(200, list(st.list_previews(s)))
        if what == "clips":
            return self.send_json(200, list(st.list_clips(s)))
        if what in ("export.json", "export.nix"):
            return send_export(self, st, self.app.config, s, what)
        raise HttpError(404, "not found")

    def _post(self):
        path = urlsplit(self.path).path
        m = SYNC_RE.match(path)
        if not m:
            raise HttpError(404, "not found")
        s, what = self._coll(m.group(1)), m.group(2)
        st = self.app.store
        body = self.body(MAX_UPLOAD)
        enc = (self.headers.get("Content-Encoding") or "").lower()
        try:
            if what == "index":
                buffered = io.BufferedReader(body, 1 << 16)
                src = gzip.GzipFile(fileobj=buffered, mode="rb") if enc == "gzip" else buffered
                lines = iter_lines(src)
                try:
                    res = st.ingest(s, lines)
                except (OSError, EOFError, zlib.error) as e:
                    raise HttpError(400, f"index not readable: {type(e).__name__}")
                log(f"sync index {s}: {res['files']} Dateien, {res['folders']} Ordner, {res['duration_s']}s")
                return self.send_json(200, res)
            if what == "previews":
                buffered = io.BufferedReader(body, 1 << 16)
                src = gzip.GzipFile(fileobj=buffered, mode="rb") if enc == "gzip" else buffered
                try:
                    n = st.add_previews_tar(s, src)
                except (OSError, EOFError, zlib.error) as e:
                    raise HttpError(400, f"tar not readable: {type(e).__name__}")
                return self.send_json(200, {"ok": True, "previews": n})
            if what == "clips":
                buffered = io.BufferedReader(body, 1 << 16)
                src = gzip.GzipFile(fileobj=buffered, mode="rb") if enc == "gzip" else buffered
                try:
                    n = st.add_clips_tar(s, src)
                except (OSError, EOFError, zlib.error) as e:
                    raise HttpError(400, f"tar not readable: {type(e).__name__}")
                log(f"sync clips {s}: {n} übernommen")
                return self.send_json(200, {"ok": True, "clips": n})
        finally:
            body.drain()
        raise HttpError(404, "not found")


def send_export(h: BaseHandler, st: Store, cfg: Config, s: str, what: str) -> None:
    fmt = "nix" if what == "export.nix" else "json"
    ctype = "text/plain; charset=utf-8" if fmt == "nix" else "application/json; charset=utf-8"
    with st.lock_for(s):
        ctx = cards.get_ctx(st, s)
        with st.db() as c:
            h.send_stream(200, export.stream(ctx, c, cfg.public_url, fmt), ctype,
                          {"Content-Disposition": f'attachment; filename="{s}.{fmt}"'})


# ── UI/API ───────────────────────────────────────────────────────────────────


class UIHandler(BaseHandler):
    kind = "ui"
    timeout = 300  # hängende Video-Streams (pausiert, Tab weg) nicht ewig halten

    def do_GET(self):
        self._run(self._get)

    def do_HEAD(self):
        self._run(self._get)

    def do_POST(self):
        self._run(self._post)

    # Nutzer ------------------------------------------------------------------
    def user(self) -> str:
        raw = (self.headers.get(self.app.user_header) or "").strip()
        if raw:
            if "@" in raw:  # Kanidm liefert ggf. die SPN name@domain
                raw = raw.split("@", 1)[0]
            if not USER_RE.match(raw):
                raise HttpError(401, "Nutzername ungültig")
            self._user = raw
            return raw
        if self.app.dev_user:
            self._user = self.app.dev_user
            return self.app.dev_user
        raise HttpError(401, "nicht angemeldet")

    def coll(self, s: str, user: str) -> str:
        c = self.app.config.collections.get(s)
        if c is None or user not in c.users:
            raise HttpError(403, "kein Zugriff auf diese Sammlung")
        return s

    # GET ---------------------------------------------------------------------
    def _get(self):
        path = urlsplit(self.path).path
        if path == "/healthz":
            return self.send_text(200, "ok")
        if self.app.dev_user and not path.startswith(("/api/", "/p/")):
            self.app.static = load_static()  # Entwicklung: Änderungen sofort sichtbar
        st = self.app.static.get(path)
        if st is not None:
            return self._static(*st)
        if path.lstrip("/") in OPTIONAL_STATIC:
            raise HttpError(404, "nicht gefunden")
        m = PREVIEW_RE.match(path)
        if m:
            if m.group(3) == "mp4":
                return self._clip(m.group(1), m.group(2))
            return self._preview(m.group(1), m.group(2))
        if path == "/api/me":
            return self._me()
        m = API_RE.match(path)
        if not m:
            raise HttpError(404, "nicht gefunden")
        user = self.user()
        s = self.coll(m.group(1), user)
        what, sub, sub2 = m.group(2), m.group(3), m.group(4)
        q = self.query()
        if what in ("export.nix", "export.json") and not sub:
            return send_export(self, self.app.store, self.app.config, s, what)
        handler = {
            "queue": self._queue,
            "node": self._node,
            "contents": self._contents,
            "progress": self._progress,
            "result": self._result,
            "suggestions": self._suggestions,
            "game": self._game,
            "places": self._places,
        }.get(what)
        if handler is None or sub2 or (sub and what != "suggestions"):
            raise HttpError(404, "nicht gefunden")
        return handler(s, user, q, sub)

    def _static(self, data: bytes, ctype: str, etag: str):
        if self.headers.get("If-None-Match") == etag:
            self._status = 304
            self.send_response(304)
            self.send_header("ETag", etag)
            for k, v in SECURITY_HEADERS:
                self.send_header(k, v)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send(200, data, ctype, {"ETag": etag, "Cache-Control": "no-cache"})

    def _preview(self, s: str, pid: str):
        user = self.user()
        self.coll(s, user)
        p = self.app.store.preview_path(s, pid)
        if p is None or not os.path.isfile(p):
            raise HttpError(404, "keine Vorschau")
        with open(p, "rb") as fh:
            data = fh.read()
        self.send(200, data, "image/webp", {"Cache-Control": "private, max-age=604800, immutable"}, compress=False)

    def _clip(self, s: str, cid: str):
        """MP4 mit HTTP-Range (iOS Safari spielt Video nur so ab), gestreamt in
        256-KiB-Stücken — nie ganz im Speicher, auch bei vielen Zuschauern."""
        user = self.user()
        self.coll(s, user)
        p = self.app.store.clip_path(s, cid)
        try:
            fh = open(p, "rb") if p else None
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            fh = None
        if fh is None:
            raise HttpError(404, "kein Clip")
        with fh:
            size = os.fstat(fh.fileno()).st_size
            etag = f'"{cid}"'
            base = {
                "Accept-Ranges": "bytes",
                "ETag": etag,
                "Cache-Control": "private, max-age=604800, immutable",
            }
            if self.headers.get("If-None-Match") == etag:
                return self._bare(304, base)
            start, end, status = 0, size - 1, 200
            rng = (self.headers.get("Range") or "").strip()
            if_range = self.headers.get("If-Range")
            if rng and (not if_range or if_range == etag):
                m = RANGE_RE.match(rng)  # mehrere Bereiche/Unsinn: Header ignorieren (200)
                if m and (m.group(1) or m.group(2)):
                    a, b = m.group(1), m.group(2)
                    if a == "":
                        n = int(b)
                        if n == 0 or size == 0:
                            return self._bare(416, {**base, "Content-Range": f"bytes */{size}"})
                        start = max(0, size - n)
                        status = 206
                    elif not b or int(b) >= int(a):
                        start = int(a)
                        if start >= size:
                            return self._bare(416, {**base, "Content-Range": f"bytes */{size}"})
                        end = min(int(b), size - 1) if b else size - 1
                        status = 206
            length = max(0, end - start + 1)
            self._status = status
            self.send_response(status)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(length))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            for k, v in SECURITY_HEADERS:
                self.send_header(k, v)
            for k, v in base.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command == "HEAD" or not length:
                return
            fh.seek(start)
            left = length
            while left > 0:
                chunk = fh.read(min(CLIP_CHUNK, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)
                self._sent += len(chunk)

    def _bare(self, status: int, headers: dict) -> None:
        """Antwort ohne Body (304/416)."""
        self._status = status
        self.send_response(status)
        for k, v in SECURITY_HEADERS:
            self.send_header(k, v)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _me(self):
        user = self.user()
        cfg = self.app.config
        out = []
        for c in cfg.visible(user):
            inf = self.app.store.info(c.id)
            out.append(
                {
                    "id": c.id,
                    "label": cfg.label_for(c, user),
                    "owner": c.owner,
                    "owner_name": cfg.display_names.get(c.owner, c.owner),
                    "own": c.owner == user,
                    "index_generated": inf.generated if inf else None,
                    "imported": inf.imported if inf else None,
                    "files": inf.files if inf else 0,
                    "bytes": inf.bytes if inf else 0,
                    "roots": [{"id": w["id"], "label": w["label"], "up": w.get("up", "archive")} for w in (inf.roots if inf else [])],
                    "icloud_as_of": inf.icloud_as_of if inf else None,
                }
            )
        self.send_json(
            200,
            {
                "user": user,
                "name": cfg.display_names.get(user, user),
                "public_url": cfg.public_url,
                "collections": out,
                "kinds": {k: list(v) for k, v in kinds.LABELS.items()},
                "kind_order": list(kinds.KINDS),
            },
        )

    def _scope(self, ctx, q):
        w = q.get("root") or ""
        if not w:
            return None
        wi = ctx.info.root_index(w)
        if wi is None:
            raise HttpError(400, "unbekannte Wurzel")
        p = q.get("path") or ""
        if p and not valid_relpath(p):
            raise HttpError(400, "ungültiger Pfad")
        return (wi, p)

    def _int(self, q, name, default, lo, hi):
        try:
            v = int(q.get(name, default))
        except ValueError:
            raise HttpError(400, f"{name} ungültig")
        return max(lo, min(hi, v))

    def _queue(self, s, user, q, _sub):
        st = self.app.store
        limit = self._int(q, "limit", 20, 1, 100)
        with st.lock_for(s):
            ctx = cards.get_ctx(st, s)
            with st.db() as c:
                scope = self._scope(ctx, q)
                res = ctx.queue(c, scope, limit, suggest.Hints(ctx))
                res["progress"] = ctx.progress(c)
        res["undo_depth"] = st.undo_depth(s, user)
        if scope is not None:
            res["scope"] = {"root": ctx.info.root_id(scope[0]), "path": scope[1], "root_label": ctx.info.root_label(scope[0])}
        self.send_json(200, res)

    def _node(self, s, user, q, _sub):
        st = self.app.store
        with st.lock_for(s):
            ctx = cards.get_ctx(st, s)
            with st.db() as c:
                scope = self._scope(ctx, q)
                if scope is None:
                    res = ctx.node(c, None, "", suggest.Hints(ctx))
                else:
                    res = ctx.node(c, scope[0], scope[1], suggest.Hints(ctx))
        self.send_json(200, res)

    def _contents(self, s, user, q, _sub):
        st = self.app.store
        item_type = q.get("type") or "folder"
        if item_type not in TYPES:
            raise HttpError(400, "type ungültig")
        offset = self._int(q, "offset", 0, 0, 10**7)
        finder = q.get("view") == "finder"
        limit = self._int(q, "limit", 60, 1, 500 if finder else 200)
        if finder and item_type == "file":
            raise HttpError(400, "type ungültig")
        with st.lock_for(s):
            ctx = cards.get_ctx(st, s)
            with st.db() as c:
                scope = self._scope(ctx, q)
                if scope is None:
                    raise HttpError(400, "root fehlt")
                if item_type == "file" and not scope[1]:
                    raise HttpError(400, "path fehlt")
                if finder:
                    res = ctx.finder(c, scope[0], item_type, scope[1], q.get("kind"), q.get("sort") or "size", offset, limit)
                else:
                    res = ctx.contents(c, scope[0], item_type, scope[1], q.get("kind"), offset, limit, suggest.Hints(ctx))
        self.send_json(200, res)

    def _progress(self, s, user, q, _sub):
        st = self.app.store
        with st.lock_for(s):
            ctx = cards.get_ctx(st, s)
            with st.db() as c:
                res = ctx.progress(c)
        res["undo_depth"] = st.undo_depth(s, user)
        self.send_json(200, res)

    def _result(self, s, user, q, _sub):
        st = self.app.store
        with st.lock_for(s):
            ctx = cards.get_ctx(st, s)
            with st.db() as c:
                res = ctx.result(c)
                res["progress"] = ctx.progress(c)
                res["orphaned"] = export.count_orphans(ctx, c)
                res["icloud"] = ctx.icloud_counts(c)
        res["icloud_as_of"] = ctx.info.icloud_as_of
        res["group_notes"] = [
            {"group": g, "title": suggest.GROUP_BY_ID[g][1], "note": v["note"], "by": v["by"], "at": v["at"]}
            for g, v in sorted(st.sugg_state(s)["groups"].items())
            if v["note"] and g in suggest.GROUP_BY_ID
        ]
        res["location"] = f"homelab/tidy/{s}.nix"
        res["command"] = f"sudo tidy plan {s}"
        res["index_generated"] = ctx.info.generated
        self.send_json(200, res)

    def _game(self, s, user, q, _sub):
        st = self.app.store
        with st.lock_for(s):
            ctx = cards.get_ctx(st, s)
            with st.db() as c:
                res = game.game_state(st, ctx, c, user, self.app.config.display_names)
        self.send_json(200, res)

    def _suggestions(self, s, user, q, sub):
        st = self.app.store
        with st.lock_for(s):
            ctx = cards.get_ctx(st, s)
            with st.db() as c:
                if sub:
                    offset = self._int(q, "offset", 0, 0, 10**7)
                    limit = self._int(q, "limit", 50, 1, 200)
                    res = suggest.items(ctx, c, sub, offset, limit, q.get("show") or "open")
                else:
                    res = suggest.summaries(ctx, c)
        self.send_json(200, res)

    def _places(self, s, user, q, _sub):
        """Orte ergänzen: ?counts=1 → Zähler; sonst Serien-Seite (?mode=offen|pruefen&offset&limit)."""
        st = self.app.store
        inf = self._info(s)
        with st.lock_for(s), st.db() as c:
            if q.get("counts"):
                return self.send_json(200, places.counts(c, inf, s))
            res = places.page(c, inf, s, q.get("mode") or "offen", self._int(q, "offset", 0, 0, 10**6),
                              self._int(q, "limit", 10, 1, 50))
        self.send_json(200, res)

    # POST --------------------------------------------------------------------
    def _post(self):
        path = urlsplit(self.path).path
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json" or self.headers.get("X-Tidy") != "1":
            raise HttpError(403, "Anfrage abgelehnt (CSRF-Schutz)")
        user = self.user()
        m = API_RE.match(path)
        if not m:
            raise HttpError(404, "nicht gefunden")
        s = self.coll(m.group(1), user)
        what, sub, sub2 = m.group(2), m.group(3), m.group(4)
        lim = MAX_BATCH_JSON if what == "decide-batch" else MAX_JSON
        raw = self.body(lim).read_all(lim)
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            raise HttpError(400, "kein JSON")
        if not isinstance(data, dict):
            raise HttpError(400, "Objekt erwartet")
        if what == "decide" and not sub:
            return self._decide(s, user, data)
        if what == "decide-batch" and not sub:
            return self._decide_batch(s, user, data)
        if what == "undo" and not sub:
            return self._undo(s, user)
        if what == "suggestions" and sub and sub2 == "apply":
            return self._apply(s, user, sub)
        if what == "suggestions" and sub and sub2 in ("exclude", "note", "hide"):
            return self._sugg_change(s, user, sub, sub2, data)
        if what == "places" and not sub:
            return self.send_json(200, places.save(self.app.store, self._info(s), s, user, data))
        if what == "places-undo" and not sub:
            return self.send_json(200, places.undo(self.app.store, s, data))
        raise HttpError(404, "nicht gefunden")

    def _info(self, s):
        inf = self.app.store.info(s)
        if inf is None:
            raise HttpError(409, "noch kein Index")
        return inf

    def _decide(self, s, user, data):
        st = self.app.store
        item_type = data.get("type")
        root = data.get("root")
        path = data.get("path")
        kind = data.get("kind") or ""
        if item_type not in TYPES:
            raise HttpError(400, "type ungültig")
        if not isinstance(root, str) or not isinstance(path, str):
            raise HttpError(400, "root/path fehlen")
        if path and not valid_relpath(path):
            raise HttpError(400, "ungültiger Pfad")
        if item_type == "pile":
            if kind not in kinds.KIND_INDEX:
                raise HttpError(400, "kind ungültig")
        else:
            kind = ""
            if not path:
                raise HttpError(400, "Wurzeln sind nicht entscheidbar")
        has_action = "action" in data
        action = data.get("action")
        if has_action and action not in ACTIONS and action not in ("reset", None):
            raise HttpError(400, "action ungültig")
        if action == "reset":
            action = None
        has_note = "note" in data
        note = data.get("note")
        if has_note:
            if note is not None and not isinstance(note, str):
                raise HttpError(400, "note ungültig")
            note = (note or "").strip()[:2000] or None
        if not has_action and not has_note:
            raise HttpError(400, "nichts zu tun")
        with st.lock_for(s):
            ctx = cards.get_ctx(st, s)
            wi = ctx.info.root_index(root)
            if wi is None:
                raise HttpError(400, "unbekannte Wurzel")
            if has_action:
                _check_up(ctx, root, action)
            key = (root, path, item_type, kind)
            old = ctx.rows.get(key)
            with st.db() as c:
                if has_action and action is not None:
                    self._check_target(ctx, c, wi, item_type, path, kind, action, bool(data.get("confirmed")))
            now = now_iso()
            if has_action:
                new = {
                    "action": action,
                    "note": note if has_note else (old.note if old else None),
                    "by": user,
                    "at": now,
                    "suggested": 0,
                }
                name = path.rsplit("/", 1)[-1] if path else ctx.info.root_label(wi)
                if item_type == "pile":
                    name = f"{kinds.label(kind)} in {name}"
                title = f"{ACTION_LABEL.get(action, 'Zurücksetzen')}: {name}"
            else:
                if old is not None and old.action is not None:
                    new = {"action": old.action, "note": note, "by": old.by, "at": old.at, "suggested": old.suggested}
                else:
                    new = {"action": None, "note": note, "by": user, "at": now}
                title = None
            after = None
            before_rooms = None
            if has_action:
                counted = game.counts(old.action if old else None, action)
                with st.db() as c:
                    n0, b0, mmin = game.scope_open(ctx, c, item_type, wi, path)
                    mmin = self._mmin(ctx, c, wi, item_type, path, kind, mmin)
                    if counted:
                        before_rooms = game.room_states(ctx, c)

                def after(c, uid):
                    n1, b1, _ = game.scope_open(ctx, c, item_type, wi, path)
                    game.journal(c, s, user, action or "reset", counted=counted, n=n0 - n1, b=b0 - b1,
                                  item_type=item_type, root=root, path=path, kind=kind, mmin=mmin, batch=uid)

            _n, _uid, last = st.write_changes(s, user, [(key, new)], title, old_of=ctx.rows.get, on_chunk=ctx.apply, after=after)
            nrow = last[0][1]
            with st.db() as c:
                fs = ctx.progress(c)
            news = game.new_block(st, ctx, user, before_rooms) if has_action else None
        self.send_json(
            200,
            {
                "ok": True,
                "key": "|".join(key),
                "own": nrow.as_dict() if nrow else None,
                "progress": fs,
                "undo_depth": st.undo_depth(s, user),
                "new": news,
            },
        )

    def _mmin(self, ctx, c, wi, item_type, path, kind, mmin):
        st = self.app.store
        if item_type == "file":
            _d, f = st.file_by_path(c, ctx.info, wi, path)
            return f[4] if f else None
        if item_type == "pile":
            d = st.dir_by_path(c, ctx.info, wi, path)
            if d is None or kind not in kinds.KIND_INDEX:
                return None
            r = c.execute(f"SELECT min(m) FROM {ctx.info.f} WHERE dir=? AND k=?", (d[cards.D_ID], kinds.KIND_INDEX[kind])).fetchone()
            return r[0] if r else None
        return mmin

    def _target_info(self, ctx, c, wi, item_type, path, kind):
        """(Dateien, Bytes, mmin, Ordnerzeile) im Wirkungsbereich — oder None, wenn weg."""
        st = self.app.store
        if item_type == "file":
            d, f = st.file_by_path(c, ctx.info, wi, path)
            return None if f is None else (1, f[3], f[4], d)
        d = st.dir_by_path(c, ctx.info, wi, path)
        if d is None:
            return None
        if item_type == "folder":
            return d[cards.D_N], d[cards.D_B], d[cards.D_MMIN], d
        k = kinds.KIND_INDEX[kind]
        n = b = 0
        mmin = None
        for s_, m_ in c.execute(f"SELECT s, m FROM {ctx.info.f} WHERE dir=? AND k=?", (d[cards.D_ID], k)):
            if not is_big(s_, d[cards.D_B]):
                n += 1
                b += s_
                mmin = m_ if mmin is None else min(mmin, m_)
        return None if n == 0 else (n, b, mmin, d)

    def _check_target(self, ctx, c, wi, item_type, path, kind, action, confirmed):
        if item_type == "file" and action == "split":
            raise HttpError(400, "Dateien lassen sich nicht aufteilen")
        info = self._target_info(ctx, c, wi, item_type, path, kind)
        if info is None:
            msg = {"file": "Datei nicht mehr im Bestand", "folder": "Ordner nicht mehr im Bestand"}.get(item_type, "Stapel ist leer")
            raise HttpError(409, msg, code="gone")
        n, b, _mmin, d = info
        if item_type == "file":
            return
        if item_type == "folder" and action == "split" and n == 0 and d[cards.D_NSUB] == 0:
            raise HttpError(400, "Ein leerer Ordner lässt sich nicht aufteilen")
        if action == "delete" and (n > cards.CONFIRM_FILES or b > cards.CONFIRM_BYTES) and not confirmed:
            raise HttpError(409, "Bestätigung nötig", code="confirm_required", n=n, b=b)

    def _decide_batch(self, s, user, data):
        """Mehrere Einträge (Finder-Auswahl) mit EINER Aktion — ein Rückgängig-Schritt."""
        st = self.app.store
        action = data.get("action")
        items = data.get("items")
        if action not in BATCH_ACTIONS:
            raise HttpError(400, "action ungültig")
        if not isinstance(items, list) or not items:
            raise HttpError(400, "items fehlen")
        if len(items) > MAX_BATCH_ITEMS:
            raise HttpError(400, f"Zu viele Einträge auf einmal (höchstens {MAX_BATCH_ITEMS:,})".replace(",", "."))
        keys: list[tuple] = []
        seen: set[tuple] = set()
        for it in items:
            if not isinstance(it, dict):
                raise HttpError(400, "items ungültig")
            item_type, root, path = it.get("type"), it.get("root"), it.get("path")
            kind = it.get("kind") or ""
            if item_type not in TYPES:
                raise HttpError(400, "type ungültig")
            if not isinstance(root, str) or not isinstance(path, str):
                raise HttpError(400, "root/path fehlen")
            if path and not valid_relpath(path):
                raise HttpError(400, "ungültiger Pfad")
            if item_type == "pile":
                if kind not in kinds.KIND_INDEX:
                    raise HttpError(400, "kind ungültig")
            else:
                kind = ""
                if not path:
                    raise HttpError(400, "Wurzeln sind nicht entscheidbar")
            key = (root, path, item_type, kind)
            if key not in seen:
                seen.add(key)
                keys.append(key)
        new_action = None if action == "reset" else action
        with st.lock_for(s):
            ctx = cards.get_ctx(st, s)
            targets: list[tuple] = []
            n_sum = b_sum = 0
            mmins: list[int] = []
            with st.db() as c:
                for key in keys:
                    wi = ctx.info.root_index(key[0])
                    if wi is None:
                        raise HttpError(400, "unbekannte Wurzel")
                    _check_up(ctx, key[0], new_action)
                    info = self._target_info(ctx, c, wi, key[2], key[1], key[3])
                    if info is None:
                        continue
                    targets.append(key)
                    n_sum += info[0]
                    b_sum += info[1]
                    if info[2] is not None:
                        mmins.append(info[2])
                if not targets:
                    raise HttpError(409, "Nichts davon ist noch im Bestand", code="gone")
                if action == "delete" and (n_sum > cards.CONFIRM_FILES or b_sum > cards.CONFIRM_BYTES) and not data.get("confirmed"):
                    raise HttpError(409, "Bestätigung nötig", code="confirm_required", n=n_sum, b=b_sum)
                p0 = ctx.progress(c)
                newly = 0
                for key in targets:
                    old = ctx.rows.get(key)
                    newly += game.counts(old.action if old else None, new_action)
                counted = min(newly, BATCH_COUNT_CAP)
                before_rooms = game.room_states(ctx, c) if counted else None
            now = now_iso()
            changes = []
            for key in targets:
                old = ctx.rows.get(key)
                changes.append((key, {"action": new_action, "note": old.note if old else None,
                                      "by": user, "at": now, "suggested": 0}))
            first = targets[0]
            home = first[1] if first[2] == "pile" else first[1].rsplit("/", 1)[0] if "/" in first[1] else ""
            where = home.rsplit("/", 1)[-1] if home else ctx.info.root_label(ctx.info.root_index(first[0]))
            n_t = len(targets)
            title = f"{ACTION_LABEL.get(action, 'Zurücksetzen')}: {n_t} {'Eintrag' if n_t == 1 else 'Einträge'} in {where}"

            def after(c, uid):
                p1 = ctx.progress(c)
                game.journal(c, s, user, action, counted=counted,
                             n=max(0, p1["decided_files"] - p0["decided_files"]),
                             b=max(0, p1["decided_bytes"] - p0["decided_bytes"]),
                             item_type="batch", root=first[0], path=home,
                             mmin=min(mmins) if mmins else None, batch=uid)

            n, _uid, _last = st.write_changes(s, user, changes, title, old_of=ctx.rows.get, on_chunk=ctx.apply, after=after)
            with st.db() as c:
                fs = ctx.progress(c)
            news = game.new_block(st, ctx, user, before_rooms)
        self.send_json(
            200,
            {
                "ok": True,
                "title": title,
                "count": n,
                "skipped": len(keys) - len(targets),
                "keys": ["|".join(k) for k in targets],
                "progress": fs,
                "undo_depth": st.undo_depth(s, user),
                "new": news,
            },
        )

    def _undo(self, s, user):
        st = self.app.store
        with st.lock_for(s):
            ctx = cards.get_ctx(st, s)
            res = st.pop_undo(s, user, old_of=ctx.rows.get, on_chunk=ctx.apply)
            if res is None:
                raise HttpError(409, "Nichts mehr rückgängig zu machen", code="empty")
            title, count, keys = res
            with st.db() as c:
                fs = ctx.progress(c)
            news = game.new_block(st, ctx, user, None)
        self.send_json(
            200,
            {
                "ok": True,
                "title": title,
                "count": count,
                "keys": ["|".join(k) for k in keys],
                "progress": fs,
                "undo_depth": st.undo_depth(s, user),
                "new": news,
            },
        )

    def _apply(self, s, user, gid):
        st = self.app.store
        if gid not in suggest.GROUP_BY_ID:
            raise HttpError(404, "unbekannter Vorschlag")
        with st.lock_for(s):
            ctx = cards.get_ctx(st, s)
            title = f"Vorschlag „{suggest.GROUP_BY_ID[gid][1]}“"
            stats: dict = {}
            with st.db() as c:
                before_rooms = game.room_states(ctx, c)
            action = suggest.GROUP_BY_ID[gid][2]

            def after(c, uid):
                # Eine Sammelaktion zählt als EINE Entscheidung
                game.journal(c, s, user, action, counted=1, n=stats.get("n", 0), b=stats.get("b", 0),
                              item_type="group", path=gid, batch=uid)

            with st.db() as c:
                plan = suggest.plan_apply(ctx, c, gid, user, stats)
                n_rules, _uid, _last = st.write_changes(s, user, plan, title, old_of=ctx.rows.get, on_chunk=ctx.apply, after=after)
            if not n_rules:
                raise HttpError(409, "Nichts mehr offen in dieser Gruppe", code="empty")
            ctx = cards.get_ctx(st, s)
            with st.db() as c:
                fs = ctx.progress(c)
            news = game.new_block(st, ctx, user, before_rooms)
        self.send_json(
            200,
            {
                "ok": True,
                "rules": n_rules,
                "files": stats.get("n", 0),
                "bytes": stats.get("b", 0),
                "progress": fs,
                "undo_depth": st.undo_depth(s, user),
                "new": news,
            },
        )


    def _sugg_change(self, s, user, gid, what, data):
        """Ausschluss setzen/aufheben, Gruppen-Notiz, Gruppe aus-/einblenden."""
        st = self.app.store
        g = suggest.GROUP_BY_ID.get(gid)
        if g is None:
            raise HttpError(404, "unbekannter Vorschlag")
        with st.lock_for(s):
            ctx = cards.get_ctx(st, s)
            if what == "note":
                note = data.get("note")
                if note is not None and not isinstance(note, str):
                    raise HttpError(400, "note ungültig")
                note = (note or "").strip()[:2000] or None
                ops, title = [("group", gid, {"note": note})], None  # Notizen: wie bei Karten ohne Rückgängig
            elif what == "hide":
                hidden = data.get("hidden")
                if not isinstance(hidden, bool):
                    raise HttpError(400, "hidden ungültig")
                ops = [("group", gid, {"hidden": hidden})]
                title = f"Vorschlag {'ausgeblendet' if hidden else 'wieder eingeblendet'}: {g[1]}"
            else:
                scope, path, on = data.get("scope"), data.get("path"), data.get("on", True)
                if scope not in suggest.SCOPES:
                    raise HttpError(400, "scope ungültig")
                if not isinstance(on, bool):
                    raise HttpError(400, "on ungültig")
                if scope == "name":
                    if not isinstance(path, str) or not path or "/" in path or len(path) > 255 or path in (".", ".."):
                        raise HttpError(400, "path ungültig")
                    root, path = "", path.lower()
                    label = f"alle „{path}“"
                else:
                    root = data.get("root")
                    if not isinstance(root, str) or not isinstance(path, str):
                        raise HttpError(400, "root/path fehlen")
                    if (path and not valid_relpath(path)) or (scope == "item" and not path):
                        raise HttpError(400, "ungültiger Pfad")
                    if ctx.info.root_index(root) is None:
                        raise HttpError(400, "unbekannte Wurzel")
                    name = path.rsplit("/", 1)[-1] if path else ctx.info.root_label(root)
                    label = f"„{name}“" if scope == "item" else f"alles in „{name}“"
                ops = [("exclude", gid, scope, root, path, on)]
                title = f"{'Nicht mehr vorgeschlagen' if on else 'Wieder vorgeschlagen'}: {label} ({g[1]})"
            n = st.sugg_change(s, user, ops, title)
        self.send_json(200, {"ok": True, "changed": n, "undo_depth": st.undo_depth(s, user)})


def _check_up(ctx, root: str, action) -> None:
    """„Nach oben“ ist je Wurzel Archiv ODER Privat — nie das andere: ein
    archive/-Ordner in einer Foto-Wurzel landete sonst in iCloud."""
    if action in UP_ACTIONS and action != ctx.info.up_of(root):
        if action == "archive":
            raise HttpError(400, "Hier gibt es kein Archiv – nimm „Privat“ (nur NAS).", code="wrong_up")
        raise HttpError(400, "„Privat“ gibt es nur in Foto-Wurzeln.", code="wrong_up")


ACTION_LABEL = {
    "keep": "Behalten",
    "delete": "Löschen",
    "archive": "Archiv",
    "private": "Privat",
    "later": "Später",
    "split": "Einzeln ansehen",
}


# ── Start ────────────────────────────────────────────────────────────────────


def parse_addr(s: str, default_port: int) -> tuple[str, int]:
    host, _, port = s.rpartition(":")
    if not host:
        return s or "127.0.0.1", default_port
    return host.strip("[]"), int(port)


def make_servers(store: Store, ui_addr, sync_addr, user_header: str, dev_user: str | None):
    app = App(store, user_header, dev_user)
    ui_cls = type("UI", (UIHandler,), {"app": app})
    sync_cls = type("Sync", (SyncHandler,), {"app": app})
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer.allow_reuse_address = True
    # Standard-Backlog ist 5: ein Finder-Raster (viele Vorschaubilder) plus
    # parallele Video-Streams würden sonst Verbindungen zurückgewiesen bekommen
    ThreadingHTTPServer.request_queue_size = 128
    ui = ThreadingHTTPServer(ui_addr, ui_cls)
    sync = ThreadingHTTPServer(sync_addr, sync_cls)
    return ui, sync


def serve(env=os.environ) -> None:
    data = env.get("TIDY_DATA") or "./tidy-data"
    cfg = Config.load(env.get("TIDY_CONFIG"))
    ui_addr = parse_addr(env.get("TIDY_UI_ADDR", "127.0.0.1:8080"), 8080)
    sync_addr = parse_addr(env.get("TIDY_SYNC_ADDR", "0.0.0.0:8081"), 8081)
    header = env.get("TIDY_USER_HEADER", "X-Forwarded-Preferred-Username")
    dev_user = env.get("TIDY_DEV_USER") or None
    preview_dir = env.get("TIDY_PREVIEW_DIR") or None
    store = Store(data, cfg, preview_dir)
    if dev_user:
        bar = "!" * 72
        log(bar)
        log(f"WARNUNG: TIDY_DEV_USER={dev_user} — Anfragen OHNE Nutzer-Header laufen als dieser Nutzer.")
        log("Nur für die Entwicklung! In Produktion NIE setzen.")
        log(bar)
    if not cfg.collections:
        log("WARNUNG: keine Sammlungen konfiguriert (TIDY_CONFIG)")
    ui, sync = make_servers(store, ui_addr, sync_addr, header, dev_user)
    log(f"tidy: UI/API auf http://{ui_addr[0]}:{ui_addr[1]}  ·  Sync auf http://{sync_addr[0]}:{sync_addr[1]}  ·  Daten {data}  ·  Vorschauen {store.preview_root}")
    t = threading.Thread(target=sync.serve_forever, name="sync", daemon=True)
    t.start()
    import signal

    def stop(*_):
        threading.Thread(target=ui.shutdown, daemon=True).start()
        threading.Thread(target=sync.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    try:
        ui.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        sync.shutdown()
        log("tidy: beendet")

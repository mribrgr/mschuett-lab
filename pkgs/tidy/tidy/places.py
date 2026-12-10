"""Orte ergänzen: Fotos/Videos ohne sicheren Ort als Serien, mit Nachbarn davor/danach.

Daten: Feld ``g`` im Index (nas-tidy liest ``sorting-ledger/fotos-orte.tsv`` aus
``photos-geotag manifest`` auf dem Mac) → Tabelle ``g_<cid>`` (bei jedem Sync neu).
Entscheidungen: Tabelle ``places`` (überlebt jeden Sync) — Ort als Koordinate und/oder
Freitext, oder „übersprungen“. Export: ``places`` in export.{json,nix}; angewendet wird auf
dem Mac (``photos-geotag manuell``: Ort in Fotos + Begleitdatei, Freitext per Apples Ortssuche).

Serie = Fotos ohne Ort, zeitlich sortiert, neue Serie nach mehr als ``GAP`` Pause (ohne KI).
Modi: ``offen`` (kein Ort, kein Screenshot) und ``pruefen`` (automatisch mit Konfidenz
„mittel“ gesetzt). Nachbarn: die nächsten Dateien MIT Ort (Kamera, abgeleitet, manuell —
auch hier schon entschiedene) vor dem Anfang und nach dem Ende der Serie.
"""

from __future__ import annotations

import bisect
import math

from .store import HttpError, now_iso, valid_relpath

GAP = 3 * 3600  # Sekunden Pause, ab der eine neue Serie beginnt
NEIGHBOURS = 3
MAX_ITEMS = 2000
MAX_TEXT = 200
HERKUNFT = ("k", "a", "m", "n")
CONF = ("", "hoch", "mittel", "niedrig")

SCHEMA = """
CREATE TABLE IF NOT EXISTS places(
  collection TEXT NOT NULL,
  root TEXT NOT NULL,
  path TEXT NOT NULL,
  lat REAL,
  lon REAL,
  text TEXT,
  skip INTEGER NOT NULL DEFAULT 0,
  by_user TEXT NOT NULL,
  at TEXT NOT NULL,
  PRIMARY KEY(collection, root, path)
);
"""

G_COLS = "id, a, z, la, lo, h, c, qla, qlo, qe, qc, s"


def g_table_sql(G: str) -> str:
    return (f"CREATE TABLE {G}(id INTEGER PRIMARY KEY, a INTEGER, z INTEGER, la REAL, lo REAL, h TEXT, "
            "c TEXT, qla REAL, qlo REAL, qe INTEGER, qc TEXT, s INTEGER)")


def _num(v, lo: float, hi: float) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
        return None
    return float(v)


def parse_g(fid: int, g) -> tuple | None:
    """Index-Feld ``g`` prüfen → Zeile für g_<cid> (unbrauchbare Teile fallen weg, kein 400)."""
    if not isinstance(g, dict):
        return None
    a = g.get("a")
    a = a if isinstance(a, int) and not isinstance(a, bool) and 0 < a < 2**40 else None
    z = g.get("z")
    z = z if isinstance(z, int) and not isinstance(z, bool) and abs(z) <= 18 * 3600 else None
    la, lo = _num(g.get("la"), -90, 90), _num(g.get("lo"), -180, 180)
    if la is None or lo is None:
        la = lo = None
    h = g.get("h") if g.get("h") in HERKUNFT else "n"
    if la is None and h != "n":
        h = "n"
    c = g.get("c") if g.get("c") in CONF else ""
    q = g.get("q")
    qla = qlo = qe = None
    qc = ""
    if isinstance(q, list) and len(q) == 4:
        qla, qlo = _num(q[0], -90, 90), _num(q[1], -180, 180)
        qe = q[2] if isinstance(q[2], int) and not isinstance(q[2], bool) and q[2] >= 0 else None
        qc = q[3] if q[3] in CONF else ""
        if qla is None or qlo is None:
            qla = qlo = qe = None
            qc = ""
    s = 1 if g.get("s") == 1 else 0
    return (fid, a, z, la, lo, h, c, qla, qlo, qe, qc, s)


def has_table(c, name: str) -> bool:
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _decided(c, collection: str) -> dict:
    return {(r, p): (la, lo, t, sk) for r, p, la, lo, t, sk in
            c.execute("SELECT root, path, lat, lon, text, skip FROM places WHERE collection=?", (collection,))}


def _rows(c, inf):
    G = f"g_{inf.cid}"
    if not has_table(c, G):
        return []
    return c.execute(
        f"""SELECT g.a, g.z, d.w, d.path, f.name, f.t, f.v, g.la, g.lo, g.h, g.c, g.qla, g.qlo, g.qe, g.qc, g.s
            FROM {G} g JOIN {inf.f} f ON f.id = g.id JOIN {inf.d} d ON d.id = f.dir
            WHERE g.a IS NOT NULL ORDER BY g.a"""
    ).fetchall()


def _path(dpath: str, name: str) -> str:
    return f"{dpath}/{name}" if dpath else name


def _classify(c, inf, collection: str):
    """→ (anchors [(a, dict)], offen [...], pruefen [...], done-count)."""
    decided = _decided(c, collection)
    anchors, offen, pruefen = [], [], []
    for a, z, w, dpath, name, t, v, la, lo, h, conf, qla, qlo, qe, qc, s in _rows(c, inf):
        root = inf.root_id(w)
        p = _path(dpath, name)
        dec = decided.get((root, p))
        item = {"r": root, "p": p, "n": name, "t": t, "v": 1 if v else 0, "a": a, "z": z}
        if dec and dec[0] is not None:
            anchors.append((a, dict(item, la=dec[0], lo=dec[1], h="m", x=dec[2] or "")))
            continue
        if la is not None:
            anchors.append((a, dict(item, la=la, lo=lo, h=h)))
        if dec:
            continue  # Freitext oder übersprungen: erledigt (Freitext löst erst der Mac auf)
        if qla is not None:
            item["q"] = [qla, qlo, qe, qc]
        if h == "n" and not s:
            offen.append(item)
        elif h == "a" and conf == "mittel":
            item["cur"] = [la, lo]
            pruefen.append(item)
    return anchors, offen, pruefen, len(decided)


def _series(items: list[dict]) -> list[list[dict]]:
    out, cur = [], []
    for it in items:
        if cur and it["a"] - cur[-1]["a"] > GAP:
            out.append(cur)
            cur = []
        cur.append(it)
    if cur:
        out.append(cur)
    return out


def _hint(members: list[dict]) -> dict | None:
    qs = [m["q"] for m in members if m.get("q") and m["q"][2] is not None]
    if not qs:
        return None
    best = min(qs, key=lambda q: q[2])
    return {"la": best[0], "lo": best[1], "e": best[2], "c": best[3]}


def counts(c, inf, collection: str) -> dict:
    anchors, offen, pruefen, done = _classify(c, inf, collection)
    return {"offen": {"series": len(_series(offen)), "files": len(offen)},
            "pruefen": {"series": len(_series(pruefen)), "files": len(pruefen)},
            "erledigt": done, "mitOrt": len(anchors)}


def page(c, inf, collection: str, mode: str, offset: int, limit: int) -> dict:
    if mode not in ("offen", "pruefen"):
        raise HttpError(400, "mode ungültig")
    anchors, offen, pruefen, done = _classify(c, inf, collection)
    groups = _series(offen if mode == "offen" else pruefen)
    groups.reverse()  # neueste zuerst: frische Erinnerungen sind am leichtesten
    times = [a for a, _ in anchors]
    out = []
    for g in groups[offset:offset + limit]:
        start, end = g[0]["a"], g[-1]["a"]
        i = bisect.bisect_left(times, start)
        j = bisect.bisect_right(times, end)
        before = [dict(x, d=start - a) for a, x in anchors[max(0, i - NEIGHBOURS):i]][::-1]
        after = [dict(x, d=a - end) for a, x in anchors[j:j + NEIGHBOURS]]
        s = {"id": f"{g[0]['r']}|{g[0]['p']}", "start": start, "end": end, "z": g[0]["z"], "n": len(g),
             "items": g, "before": before, "after": after, "hint": _hint(g)}
        if mode == "pruefen":
            s["cur"] = g[0]["cur"]
        out.append(s)
    return {"mode": mode, "offset": offset, "total": len(groups), "series": out,
            "counts": {"offen": len(_series(offen)), "pruefen": len(_series(pruefen)), "erledigt": done}}


def _items(data) -> list[tuple[str, str]]:
    items = data.get("items")
    if not isinstance(items, list) or not 0 < len(items) <= MAX_ITEMS:
        raise HttpError(400, f"items: 1–{MAX_ITEMS} Einträge erwartet")
    out = []
    for it in items:
        if not (isinstance(it, list) and len(it) == 2 and isinstance(it[0], str) and valid_relpath(it[1])):
            raise HttpError(400, "items: [root, path] erwartet")
        out.append((it[0], it[1]))
    return out


def save(store, inf, collection: str, user: str, data: dict) -> dict:
    """Ort für Dateien setzen: lat/lon und/oder Freitext, oder skip (übersprungen)."""
    items = _items(data)
    for r, _ in items:
        if inf.root_index(r) is None:
            raise HttpError(400, "unbekannte Wurzel")
    skip = data.get("skip") is True
    la, lo = data.get("lat"), data.get("lon")
    text = data.get("text")
    if la is not None or lo is not None:
        la, lo = _num(la, -90, 90), _num(lo, -180, 180)
        if la is None or lo is None:
            raise HttpError(400, "lat/lon ungültig")
        la, lo = round(la, 6), round(lo, 6)
    if text is not None:
        if not isinstance(text, str):
            raise HttpError(400, "text ungültig")
        text = " ".join(text.split())[:MAX_TEXT] or None
    if not skip and la is None and not text:
        raise HttpError(400, "Ort (lat/lon) oder Text erwartet")
    if skip:
        la = lo = text = None
    at = now_iso()
    with store.lock_for(collection), store.db() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            c.executemany(
                "INSERT INTO places(collection, root, path, lat, lon, text, skip, by_user, at) VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(collection, root, path) DO UPDATE SET lat=excluded.lat, lon=excluded.lon, "
                "text=excluded.text, skip=excluded.skip, by_user=excluded.by_user, at=excluded.at",
                [(collection, r, p, la, lo, text, 1 if skip else 0, user, at) for r, p in items])
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
    return {"ok": True, "n": len(items)}


def undo(store, collection: str, data: dict) -> dict:
    items = _items(data)
    with store.lock_for(collection), store.db() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            c.executemany("DELETE FROM places WHERE collection=? AND root=? AND path=?",
                          [(collection, r, p) for r, p in items])
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
    return {"ok": True, "n": len(items)}


def export_rows(c, collection: str) -> list[dict]:
    """Wirksame Orte (Koordinate und/oder Freitext; „übersprungen“ geht nicht mit)."""
    out = []
    for r, p, la, lo, t, by, at in c.execute(
            "SELECT root, path, lat, lon, text, by_user, at FROM places WHERE collection=? AND skip=0 "
            "ORDER BY root, path", (collection,)):
        e: dict = {"root": r, "path": p}
        if la is not None:
            e["lat"], e["lon"] = la, lo
        if t:
            e["text"] = t
        e["by"], e["at"] = by, at
        out.append(e)
    return out

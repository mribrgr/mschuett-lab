"""In-Memory-Index des Beziehungsgraphen für die Map (/map): Nachbarn in O(1), ohne DuckDB je Klick.

Quelle sind die Dateien des nächtlichen Jobs (relations.py) plus Lager und Kaufempfehlungen je Store.
Der Index wird im Hintergrund gebaut und atomar getauscht, sobald sich der Graph-Stand oder der
Lager-Stand ändert — bis dahin antwortet der alte. Speicher: Kanten als CSR-Arrays (Offsets, Ziel,
Gewicht, Anzahl), ~10 MB für 744.000 Kanten.

Kantengewicht für die Darstellung: npmi · ln(1 + gemeinsame Bestellungen), auf das 99. Perzentil
gekappt und auf 0–1 normiert (ein Ausreißerpaar drückt sonst alle anderen auf Haarlinie).
"""

from __future__ import annotations

import html
import logging
import threading
import time
from array import array
from typing import Any

from . import haendler, relations
from .context import Context
from .reports import connect

log = logging.getLogger(__name__)

TOP = 40  # Nachbarn je Knoten in der Antwort (der Client zeichnet 12 + Ring 2)
MAX_KEYS = 40


def key(t: str, no: str, c: int) -> str:
    return f"{t}|{no}|{c}"


def _img(t: str, no: str, c: int) -> str:
    return f"https://img.bricklink.com/ItemImage/{t}T/{c if t == 'P' else 0}/{no}.t1.png"


class Index:
    def __init__(self, version: tuple) -> None:
        self.version = version
        self.keys: list[str] = []
        self.pos: dict[str, int] = {}
        self.name: list[str] = []
        self.color: list[str] = []
        self.demand = array("f")
        self.off = array("I")
        self.dst = array("I")
        self.w = array("f")
        self.n = array("I")
        self.own: dict[str, set[int]] = {}
        self.chance: dict[str, dict[int, tuple[int, int]]] = {}  # store → idx → (Chance, Menge)
        self.lower: list[str] = []

    def node(self, i: int, store: str) -> dict[str, Any]:
        t, no, c = self.keys[i].split("|")
        ch = self.chance.get(store, {}).get(i)
        return {"k": self.keys[i], "t": t, "no": no, "c": int(c), "name": self.name[i], "color": self.color[i],
                "img": _img(t, no, int(c)), "demand": round(self.demand[i], 1), "own": i in self.own.get(store, set()),
                "chance": ch[0] if ch else None, "qty": ch[1] if ch else None}

    def neighbors(self, i: int, limit: int = TOP) -> list[list[Any]]:
        a, b = self.off[i], self.off[i + 1]
        return [[self.keys[self.dst[j]], round(self.w[j], 3), self.n[j]] for j in range(a, min(b, a + limit))]


_index: Index | None = None
_lock = threading.Lock()
_building = threading.Event()


def _version(ctx: Context) -> tuple:
    return (ctx.settings.data_dir, ctx.state.get("relations:version"), ctx.state.get("snapshot:shop"))


def _build(ctx: Context, version: tuple) -> Index:
    started = time.time()
    idx = Index(version)
    day = ctx.lake.latest(relations.EDGES)
    con, have = connect(ctx)
    try:
        if not day:
            idx.off.append(0)
            return idx
        con.execute(f"CREATE TEMP TABLE e AS SELECT * FROM read_parquet('{ctx.lake.glob(relations.EDGES, day)}')")
        # Feste Ganzzahl-IDs in DuckDB vergeben — Knotenliste und Kanten-Sortierung kommen aus derselben Quelle.
        con.execute("""CREATE TEMP TABLE nk AS SELECT row_number() OVER (ORDER BY t, no, c) - 1 AS id, t, no, c FROM (
                           SELECT src_type AS t, src_no AS no, src_color AS c FROM e UNION SELECT dst_type, dst_no, dst_color FROM e)""")
        nm = "i.name" if "items" in have else "NULL"
        ij = "LEFT JOIN items i ON i.item_type = nk.t AND i.item_no = nk.no" if "items" in have else ""
        cn = "CASE WHEN nk.c = 0 THEN '' ELSE coalesce(col.name, CAST(nk.c AS VARCHAR)) END" if "colors" in have else "CAST(nk.c AS VARCHAR)"
        cj = "LEFT JOIN colors col ON col.color_id = nk.c" if "colors" in have else ""
        days = max(1, ctx.settings.relations_days)
        rows = con.execute(f"""
            SELECT nk.t, nk.no, nk.c, {nm} AS name, {cn} AS color, coalesce(d.b, 0)
            FROM nk {ij} {cj}
            LEFT JOIN (SELECT dst_type AS t, dst_no AS no, dst_color AS c, any_value(dst_baskets) AS b FROM e GROUP BY ALL) d
                   ON d.t = nk.t AND d.no = nk.no AND d.c = nk.c
            ORDER BY nk.id""").fetchall()
        for t, no, c, name, color, baskets in rows:
            idx.pos[key(t, no, c)] = len(idx.keys)
            idx.keys.append(key(t, no, c))
            idx.name.append(_unescape(name or ""))
            idx.color.append(color or "")
            idx.demand.append(baskets * 30.0 / days)
            idx.lower.append(f"{no} {_unescape(name or '')}".lower())
        # 99. Perzentil in DuckDB: als Python-Liste kosteten 2,3 Mio. Kanten kurzzeitig ~300 MB.
        total = con.execute("SELECT count(*) FROM e").fetchone()[0]
        skip = total - 1 - int(0.99 * (total - 1))
        top = con.execute(f"SELECT npmi * ln(1 + n) AS g FROM e ORDER BY g DESC LIMIT 1 OFFSET {max(0, skip)}").fetchone()
        cap = top[0] if top else 1.0
        cur = con.execute("""SELECT a.id, b.id, e.npmi * ln(1 + e.n) AS g, e.n FROM e
                             JOIN nk a ON a.t = e.src_type AND a.no = e.src_no AND a.c = e.src_color
                             JOIN nk b ON b.t = e.dst_type AND b.no = e.dst_no AND b.c = e.dst_color
                             ORDER BY a.id, g DESC""")
        nxt = 0  # nächster Knoten, dessen Offset noch fehlt
        while True:
            chunk = cur.fetchmany(50_000)
            if not chunk:
                break
            for s, d, g, n in chunk:
                while nxt <= s:
                    idx.off.append(len(idx.dst))
                    nxt += 1
                idx.dst.append(d)
                idx.w.append(min(1.0, max(0.0, g / cap)) if cap > 0 else 0.0)
                idx.n.append(int(n))
        while len(idx.off) < len(idx.keys) + 1:
            idx.off.append(len(idx.dst))
        # Lager je Store und alle zusammen ("").
        if "inventory" in have:
            for store, t, no, c in con.execute("SELECT DISTINCT store, item_type, item_no, color_id FROM inventory WHERE qty > 0").fetchall():
                i = idx.pos.get(key(t, no, c))
                if i is not None:
                    idx.own.setdefault(store or "", set()).add(i)
                    idx.own.setdefault("", set()).add(i)
    finally:
        con.close()
    # Chance je Store aus den Kaufempfehlungen (gleiche Rechnung wie Cross-Selling).
    from . import tools
    for store in ["", *(s.slug for s in ctx.settings.bl.stores)]:
        rows = tools._crossselling_load(ctx, store)["rows"]
        idx.chance[store] = {i: (r["score"], r["suggest_qty"]) for r in rows
                             if (i := idx.pos.get(key(r["item_type"], r["item_no"], r["color_id"]))) is not None}
    log.info("Graph-Index: %d Knoten, %d Kanten in %.1fs", len(idx.keys), len(idx.dst), time.time() - started)
    return idx


def _unescape(s: str) -> str:
    return html.unescape(s)


def building() -> bool:
    return _building.is_set()


def get(ctx: Context, wait: float = 60.0) -> Index | None:
    """Aktueller Index; bei neuem Stand Neubau im Hintergrund (der alte antwortet so lange). Nie neben einem
    Datenjob oder dem Händler-Index, auch nicht beim ersten Aufbau: der Bau kostet einige hundert MB. Nach einem OOM
    lief er mit dem neu gestarteten Tageslauf in den nächsten, bis der ganze Node hing (2026-12-23)."""
    global _index
    version = _version(ctx)
    with _lock:
        cur = _index
        stale = cur is None or cur.version != version
    if stale and haendler.busy(ctx):
        return cur if cur is not None and cur.version[0] == version[0] else None
    with _lock:
        start = stale and not _building.is_set()
        if start:
            _building.set()
    if start:
        def run() -> None:
            global _index
            try:
                built = _build(ctx, version)
                with _lock:
                    _index = built
            except Exception:  # noqa: BLE001
                log.exception("Graph-Index fehlgeschlagen")
            finally:
                _building.clear()
        th = threading.Thread(target=run, name="graph-index", daemon=True)
        th.start()
        if cur is None or cur.version[0] != version[0]:  # erster Aufbau (oder anderer Datenbestand): warten
            th.join(wait)
    with _lock:
        return _index


def nodes(ctx: Context, keys: list[str], store: str) -> dict[str, Any]:
    idx = get(ctx)
    if idx is None:
        return {"version": None, "nodes": {}, "adj": {}, "building": True}
    out_nodes: dict[str, Any] = {}
    adj: dict[str, Any] = {}
    for k in keys[:MAX_KEYS]:
        i = idx.pos.get(k)
        if i is None:
            continue
        out_nodes[k] = idx.node(i, store)
        nb = idx.neighbors(i)
        adj[k] = nb
        for d, _w, _n in nb:
            if d not in out_nodes:
                out_nodes[d] = idx.node(idx.pos[d], store)
    return {"version": "|".join(str(v) for v in idx.version[1:]), "nodes": out_nodes, "adj": adj}


def search(ctx: Context, q: str, store: str, limit: int = 20) -> list[dict[str, Any]]:
    idx = get(ctx)
    q = (q or "").strip().lower()
    if idx is None or not q:
        return []
    hits = []
    for i, text in enumerate(idx.lower):
        no = idx.keys[i].split("|")[1].lower()
        if no == q:
            rank = 0
        elif no.startswith(q):
            rank = 1
        elif q in text:
            rank = 2
        else:
            continue
        hits.append((rank, -idx.demand[i], i))
    hits.sort()
    return [idx.node(i, store) for _r, _d, i in hits[:limit]]


def start(ctx: Context, store: str, limit: int = 12) -> list[dict[str, Any]]:
    """Einstieg ohne Teil: die besten Kaufkandidaten des Stores, sonst die gefragtesten Teile."""
    idx = get(ctx)
    if idx is None:
        return []
    ch = idx.chance.get(store, {})
    order = sorted(ch, key=lambda i: (-ch[i][0], -idx.demand[i]))[:limit] if ch else \
        sorted(range(len(idx.keys)), key=lambda i: -idx.demand[i])[:limit]
    return [idx.node(i, store) for i in order]

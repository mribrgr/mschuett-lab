"""Baum, Aggregate, Queue, wirksame Entscheidungen, Fortschritt.

Alles, was von Entscheidungen abhängt, wird nur in den Teilbäumen berechnet,
die überhaupt Entscheidungen enthalten. Für alle anderen Ordner reichen die
beim Import vorberechneten Aggregate (``n``/``b``) — O(1) je Ordner.

Ein ``Ctx`` je Sammlung hält die Entscheidungen im Speicher und wird bei jedem
Schreibvorgang inkrementell nachgeführt (kein Neuladen nach jedem Wisch).
Zugriff nur unter ``store.lock_for(sammlung)``.
"""

from __future__ import annotations

from collections import Counter
from typing import Iterable

from . import kinds
from .store import (
    BIG_BYTES,
    EFFECTIVE,
    HttpError,
    Info,
    Row,
    Store,
    ancestors,
    is_big,
    split_path,
)

# Zähl-Eimer: je Aktion (Dateien, Bytes), zuletzt „offen“ → Liste der Länge TL
ACTS = ("keep", "delete", "archive", "private")
ACT_I = {a: i for i, a in enumerate(ACTS)}
OPEN = len(ACTS)
TL = 2 * (OPEN + 1)
ON, OB = 2 * OPEN, 2 * OPEN + 1  # offene Dateien / Bytes
NAS_ONLY_DIRS = ("private", "originals")  # in Foto-Wurzeln (up="private") schon nur auf dem NAS
CONFIRM_FILES = 500
CONFIRM_BYTES = 2 * 1000 * 1000 * 1000

# Spaltenindizes der Ordnerzeile (Store.DIR_COLS)
D_ID, D_W, D_PARENT, D_PATH, D_NAME, D_DEPTH, D_EMPTY, D_NSUB, D_ND, D_BD, D_N, D_B, D_MMIN, D_MMAX, D_HAS_EMPTY, D_SAMPLES, D_NI, D_NDI = range(18)
# Spaltenindizes der Dateizeile (Store.FILE_COLS)
F_ID, F_DIR, F_NAME, F_S, F_M, F_K, F_T, F_V, F_I = range(9)
F_COLS = "id, dir, name, s, m, k, t, v, i"  # == Store.FILE_COLS

# Sortierungen der Finder-Ansicht: (Ordner, Dateien)
FINDER_SORT = {
    "size": ("b DESC, name COLLATE NOCASE", "s DESC, name COLLATE NOCASE"),
    "name": ("name COLLATE NOCASE, name", "name COLLATE NOCASE, name"),
    "date": ("mmax DESC NULLS LAST, name COLLATE NOCASE", "m DESC, name COLLATE NOCASE"),
}


def join(dpath: str, name: str) -> str:
    return f"{dpath}/{name}" if dpath else name


def tally_dict(t: list[int]) -> dict:
    out = {a: {"n": t[2 * i], "b": t[2 * i + 1]} for i, a in enumerate(ACTS)}
    out["open"] = {"n": t[ON], "b": t[OB]}
    return out


def status_of(t: list[int]) -> str:
    """Farbe einer Zeile: eine Aktion, „offen“, „gemischt“ oder „leer“."""
    total = sum(t[0::2])
    if total == 0:
        return "empty"
    if t[ON] == total:
        return "open"
    nonzero = [i for i in range(OPEN + 1) if t[2 * i]]
    if len(nonzero) == 1:
        return (*ACTS, "open")[nonzero[0]]
    return "mixed"


def spread(lst: list, k: int) -> list:
    if len(lst) <= k:
        return list(lst)
    step = len(lst) / k
    return [lst[int(i * step)] for i in range(k)]


class Ctx:
    def __init__(self, store: Store, collection: str, info: Info):
        self.store = store
        self.s = collection
        self.info = info
        self.gen = info.gen
        self.rows: dict[tuple, Row] = {}
        self.folder: dict[tuple[str, str], Row] = {}
        self.file_rules: dict[tuple[str, str], Row] = {}
        self.piles: dict[tuple[str, str, str], Row] = {}
        self.split: Counter = Counter()
        self.affects: Counter = Counter()
        self.direct: Counter = Counter()
        self.tcache: dict[tuple[str, str], dict] = {}
        self.icache: dict[tuple[str, str], dict] = {}  # wie tcache, für iCloud-Dateien
        self.version = 0
        self.n_later = 0
        for r in store.load_rows(collection):
            self._add(r)

    # ── Pflege ───────────────────────────────────────────────────────────────
    @staticmethod
    def _home(r: Row) -> str:
        """Ordner, in dem die Regel „sitzt“ (für Aufteilen/Cache)."""
        if r.type == "folder" or r.type == "pile":
            return r.path
        return split_path(r.path)[0]

    def _contrib(self, r: Row, sign: int) -> None:
        if r.action is None:
            return
        w = r.root
        home = self._home(r)
        if not r.suggested:
            if r.type == "folder":
                if r.action == "split":
                    self._bump(self.split, (w, home), sign)
                for a in ancestors(home):
                    self._bump(self.split, (w, a), sign)
            else:
                self._bump(self.split, (w, home), sign)
                for a in ancestors(home):
                    self._bump(self.split, (w, a), sign)
        if r.effective:
            if r.type != "folder":
                self._bump(self.affects, (w, home), sign)
                self._bump(self.direct, (w, home), sign)
            for a in ancestors(home):
                self._bump(self.affects, (w, a), sign)

    @staticmethod
    def _bump(ctr: Counter, key, sign: int) -> None:
        v = ctr[key] + sign
        if v <= 0:
            ctr.pop(key, None)
        else:
            ctr[key] = v

    def _add(self, r: Row) -> None:
        self.rows[r.key] = r
        if r.action == "later":
            self.n_later += 1
        if r.action is not None:
            if r.type == "folder" and r.effective:
                self.folder[(r.root, r.path)] = r
            elif r.type == "file" and r.effective:
                self.file_rules[(r.root, r.path)] = r
            elif r.type == "pile":
                self.piles[(r.root, r.path, r.kind)] = r
        self._contrib(r, +1)

    def _remove(self, r: Row) -> None:
        self.rows.pop(r.key, None)
        if r.action == "later":
            self.n_later -= 1
        if r.type == "folder":
            if self.folder.get((r.root, r.path)) is r:
                del self.folder[(r.root, r.path)]
        elif r.type == "file":
            if self.file_rules.get((r.root, r.path)) is r:
                del self.file_rules[(r.root, r.path)]
        elif self.piles.get((r.root, r.path, r.kind)) is r:
            del self.piles[(r.root, r.path, r.kind)]
        self._contrib(r, -1)

    def apply(self, changes: Iterable[tuple[Row | None, Row | None]]) -> None:
        self.version += 1
        for old, new in changes:
            r = old or new
            if old is not None:
                cur = self.rows.get(old.key)
                if cur is not None:
                    self._remove(cur)
            elif new is not None and new.key in self.rows:
                self._remove(self.rows[new.key])
            if new is not None:
                self._add(new)
            if r is not None:
                home = self._home(r)
                self.tcache.pop((r.root, home), None)
                self.icache.pop((r.root, home), None)
                for a in ancestors(home):
                    self.tcache.pop((r.root, a), None)
                    self.icache.pop((r.root, a), None)

    # ── Auflösung ────────────────────────────────────────────────────────────
    def folder_rule(self, w: str, path: str) -> Row | None:
        r = self.folder.get((w, path))
        if r is not None:
            return r
        for a in ancestors(path):
            r = self.folder.get((w, a))
            if r is not None:
                return r
        return None

    _MISSING = object()

    def resolve_file(self, w: str, dpath: str, name: str, k: int, s: int, m: int, dir_b: int, inherited=_MISSING):
        """Wirksame Regel für eine Datei (Spec-Reihenfolge Datei → Stapel → Ordnerkette)."""
        r = self.file_rules.get((w, join(dpath, name)))
        if r is not None:
            return r
        st = self.piles.get((w, dpath, kinds.KINDS[k]))
        if st is not None and st.effective and m <= st.at_epoch and not is_big(s, dir_b):
            return st
        if inherited is Ctx._MISSING:
            return self.folder_rule(w, dpath)
        return inherited

    def pile_covers(self, st: Row, s: int, m: int, dir_b: int) -> bool:
        return m <= st.at_epoch and not is_big(s, dir_b)

    # ── Zählen ───────────────────────────────────────────────────────────────
    def tally(self, c, d, inherited: Row | None) -> list[int]:
        w = self.info.root_id(d[D_W])
        path = d[D_PATH]
        own = self.folder.get((w, path)) or inherited
        act = own.action if own is not None else None
        key = (w, path)
        if key not in self.affects:
            res = [0] * TL
            i = ACT_I[act] if act else OPEN
            res[2 * i] = d[D_N]
            res[2 * i + 1] = d[D_B]
            return res
        cache = self.tcache.get(key)
        if cache is not None and act in cache:
            return list(cache[act])
        res = [0] * TL
        if key in self.direct:
            for f in self.store.direct_files(c, self.info, d[D_ID]):
                r = self.resolve_file(w, path, f[F_NAME], f[F_K], f[F_S], f[F_M], d[D_B], inherited=own)
                i = ACT_I[r.action] if r is not None else OPEN
                res[2 * i] += 1
                res[2 * i + 1] += f[F_S]
        else:
            i = ACT_I[act] if act else OPEN
            res[2 * i] += d[D_ND]
            res[2 * i + 1] += d[D_BD]
        for ch in self.store.children(c, self.info, d[D_ID]):
            t = self.tally(c, ch, own)
            for j in range(TL):
                res[j] += t[j]
        self.tcache.setdefault(key, {})[act] = tuple(res)
        return res

    def roots(self, c) -> list:
        out = []
        for i in range(len(self.info.roots)):
            d = self.store.dir_by_path(c, self.info, i, "")
            if d is not None:
                out.append(d)
        return out

    def progress(self, c) -> dict:
        t = [0] * TL
        for d in self.roots(c):
            r = self.tally(c, d, None)
            for j in range(TL):
                t[j] += r[j]
        n = sum(t[0::2])
        b = sum(t[1::2])
        return {
            "files": n,
            "bytes": b,
            "decided_files": n - t[ON],
            "decided_bytes": b - t[OB],
            "actions": tally_dict(t),
            "index_generated": self.info.generated,
        }

    def itally(self, c, d, inherited: Row | None) -> list[int]:
        """Wie ``tally``, zählt aber nur Dateien mit iCloud-Status (je Aktion + offen)."""
        w = self.info.root_id(d[D_W])
        path = d[D_PATH]
        own = self.folder.get((w, path)) or inherited
        act = own.action if own is not None else None
        res = [0] * (OPEN + 1)
        if not d[D_NI]:
            return res
        key = (w, path)
        if key not in self.affects:
            res[ACT_I[act] if act else OPEN] = d[D_NI]
            return res
        cache = self.icache.get(key)
        if cache is not None and act in cache:
            return list(cache[act])
        if key in self.direct:
            for f in c.execute(f"SELECT name, k, s, m FROM {self.info.f} WHERE dir=? AND i IS NOT NULL", (d[D_ID],)):
                r = self.resolve_file(w, path, f[0], f[1], f[2], f[3], d[D_B], inherited=own)
                res[ACT_I[r.action] if r is not None else OPEN] += 1
        else:
            res[ACT_I[act] if act else OPEN] += d[D_NDI]
        for ch in self.store.children(c, self.info, d[D_ID]):
            t = self.itally(c, ch, own)
            for j in range(OPEN + 1):
                res[j] += t[j]
        self.icache.setdefault(key, {})[act] = tuple(res)
        return res

    def icloud_counts(self, c) -> dict:
        """Dateien mit iCloud-Status je wirksamer Aktion (für das Ergebnis)."""
        t = [0] * (OPEN + 1)
        for d in self.roots(c):
            r = self.itally(c, d, None)
            for j in range(OPEN + 1):
                t[j] += r[j]
        out = {a: t[i] for i, a in enumerate(ACTS)}
        out["open"] = t[OPEN]
        return out

    def nas_only(self, w: str, path: str) -> bool:
        """Liegt schon nur auf dem NAS (private/, originals/ einer Foto-Wurzel)?"""
        return self.info.up_of(w) == "private" and path.split("/", 1)[0] in NAS_ONLY_DIRS

    # ── Queue ────────────────────────────────────────────────────────────────
    def queue_entries(self, c, scope: tuple[int, str] | None = None) -> tuple[list, list]:
        normal: list = []
        later: list = []
        if scope is not None:
            wi, path = scope
            d = self.store.dir_by_path(c, self.info, wi, path)
            if d is None:
                raise HttpError(404, "Ordner nicht (mehr) im Bestand")
            if self.folder_rule(self.info.root_id(wi), path) is None:
                self._walk(c, d, normal, later)
        else:
            for d in sorted(self.roots(c), key=lambda d: -d[D_B]):
                self._walk(c, d, normal, later)
        return normal, later

    def _walk(self, c, d, normal: list, later: list) -> None:
        wi = d[D_W]
        w = self.info.root_id(wi)
        items: list[tuple[int, int, tuple]] = []  # (size, seq, entry)
        seq = 0
        for ch in self.store.children(c, self.info, d[D_ID]):
            key = (w, ch[D_PATH])
            if key in self.folder:
                continue
            if key in self.split:
                items.append((ch[D_B], seq, ("split", ch)))
            else:
                ent = self._folder_entry(c, w, ch)
                if ent is not None:
                    items.append((ent[2][D_B], seq, ent))
            seq += 1
        if d[D_ND]:
            for ent in self._file_items(c, w, d):
                size = ent[3] if ent[0] == "pile" else ent[2][F_S]
                items.append((size, seq, ent))
                seq += 1
        items.sort(key=lambda it: (-it[0], it[1]))
        for _, _, ent in items:
            if ent[0] == "split":
                self._walk(c, ent[1], normal, later)
                continue
            own = self.rows.get(self.entry_key(w, ent))
            (later if own is not None and own.action == "later" else normal).append((wi, ent))

    def _folder_entry(self, c, w: str, ch):
        title = [ch[D_NAME]]
        cur = ch
        while cur[D_NSUB] == 1 and cur[D_ND] == 0 and not cur[D_EMPTY] and (w, cur[D_PATH], "folder", "") not in self.rows:
            kids = self.store.children(c, self.info, cur[D_ID])
            if len(kids) != 1:
                break
            nxt = kids[0]
            if (w, nxt[D_PATH]) in self.folder:
                return None
            cur = nxt
            title.append(cur[D_NAME])
        key = (w, cur[D_PATH])
        if key in self.affects:
            # Vorschlags-Regeln im Teilbaum: Karte nur, wenn noch etwas offen ist
            t = self.tally(c, cur, None)
            if cur[D_N] > 0 and t[ON] == 0:
                return None
            if cur[D_N] == 0:
                return None
        return ("folder", title, cur)

    def _file_items(self, c, w: str, d) -> list:
        path = d[D_PATH]
        files = self.store.direct_files(c, self.info, d[D_ID])
        opened = [
            f
            for f in files
            if self.resolve_file(w, path, f[F_NAME], f[F_K], f[F_S], f[F_M], d[D_B], inherited=None) is None
        ]
        out: list = []
        if len(opened) <= 6:
            return [("file", d, f) for f in opened]
        groups: dict[int, list] = {}
        for f in opened:
            if is_big(f[F_S], d[D_B]):
                out.append(("file", d, f))
            else:
                groups.setdefault(f[F_K], []).append(f)
        for k, lst in groups.items():
            kind = kinds.KINDS[k]
            st = self.piles.get((w, path, kind))
            if len(lst) <= 2 or (st is not None and st.action == "split"):
                out.extend(("file", d, f) for f in lst)
            else:
                out.append(("pile", d, kind, sum(f[F_S] for f in lst), lst))
        return out

    def entry_key(self, w: str, ent) -> tuple:
        if ent[0] == "folder":
            return (w, ent[2][D_PATH], "folder", "")
        if ent[0] == "pile":
            return (w, ent[1][D_PATH], "pile", ent[2])
        return (w, join(ent[1][D_PATH], ent[2][F_NAME]), "file", "")

    # ── Karten ───────────────────────────────────────────────────────────────
    def card(self, c, wi: int, ent, section: str, hints) -> dict:
        w = self.info.root_id(wi)
        key = self.entry_key(w, ent)
        own = self.rows.get(key)
        top = key[1].split("/", 1)[0] if key[1] else ""
        if key[2] == "file" and "/" not in key[1]:
            top = ""  # lose Datei direkt in der Wurzel gehört zu keinem Raum
        base = {
            "key": "|".join(key),
            "room": w if w in ("photos", "fotos") else (f"{w}/{top}" if top else None),
            "type": key[2],
            "root": w,
            "root_label": self.info.root_label(wi),
            "path": key[1],
            "kind": key[3] or None,
            "own": own.as_dict() if own is not None else None,
            "section": section,
            "nas_only": self.nas_only(w, key[1]),
        }
        if ent[0] == "folder":
            title, d = ent[1], ent[2]
            # Eltern des ERSTEN Gliedes einer komprimierten Kette „a / b“
            par = "/".join(d[D_PATH].split("/")[: -len(title)])
            base.update(
                title=" / ".join(title),
                parent=par,
                n=d[D_N],
                b=d[D_B],
                m_min=d[D_MMIN],
                m_max=d[D_MMAX],
                kinds=[list(x) for x in self.store.kinds_of(c, self.info, d[D_ID])],
                previews=(d[D_SAMPLES] or "").split(",")[:9] if d[D_SAMPLES] else [],
                examples=self.examples(c, d),
                subfolders=d[D_NSUB],
                icloud_n=d[D_NI],
                empty=bool(d[D_EMPTY]) or d[D_N] == 0,
                suggestion=hints.folder(w, d),
                confirm=d[D_N] > CONFIRM_FILES or d[D_B] > CONFIRM_BYTES,
            )
        elif ent[0] == "pile":
            d, kind, b, lst = ent[1], ent[2], ent[3], ent[4]
            ms = [f[F_M] for f in lst]
            prevs = [f[F_T] for f in sorted(lst, key=lambda f: (f[F_M], f[F_NAME])) if f[F_T]]
            names = [f[F_NAME] for f in sorted(lst, key=lambda f: -f[F_S])[:5]]
            base.update(
                title=f"{len(lst)} {kinds.label(kind, len(lst))}",
                folder_name=d[D_NAME] or self.info.root_label(wi),
                parent=d[D_PATH],
                n=len(lst),
                b=b,
                m_min=min(ms),
                m_max=max(ms),
                kinds=[[kind, len(lst), b]],
                previews=spread(prevs, 9),
                examples=names,
                icloud_n=sum(1 for f in lst if f[F_I]),
                suggestion=hints.pile(w, d[D_PATH], kind),
                confirm=len(lst) > CONFIRM_FILES or b > CONFIRM_BYTES,
            )
        else:
            d, f = ent[1], ent[2]
            x = c.execute(f"SELECT x FROM {self.info.f} WHERE id=?", (f[F_ID],)).fetchone()
            base.update(
                title=f[F_NAME],
                parent=d[D_PATH],
                n=1,
                b=f[F_S],
                m_min=f[F_M],
                m_max=f[F_M],
                file_kind=kinds.KINDS[f[F_K]],
                preview=f[F_T],
                clip=bool(f[F_V]),
                icloud=f[F_I],
                text=x[0] if x else None,
                suggestion=hints.file(c, w, d, f),
                confirm=False,
            )
        return base

    def examples(self, c, d) -> list[str]:
        out = []
        for ch in self.store.children(c, self.info, d[D_ID])[:5]:
            out.append((ch[D_B], ch[D_NAME] + "/"))
        for name, s in c.execute(
            f"SELECT name, s FROM {self.info.f} WHERE dir=? ORDER BY s DESC LIMIT 5", (d[D_ID],)
        ):
            out.append((s, name))
        out.sort(key=lambda x: -x[0])
        return [n for _, n in out[:5]]

    def queue(self, c, scope, limit: int, hints) -> dict:
        normal, later = self.queue_entries(c, scope)
        cards = []
        for wi, ent in normal[:limit]:
            cards.append(self.card(c, wi, ent, "open", hints))
        rest = limit - len(cards)
        if rest > 0:
            for wi, ent in later[:rest]:
                cards.append(self.card(c, wi, ent, "later", hints))
        return {"cards": cards, "open": len(normal), "later": len(later)}

    # ── Ordner-Ansicht ───────────────────────────────────────────────────────
    def row_info(self, wid: str, path: str, item_type: str, kind: str = "") -> dict | None:
        r = self.rows.get((wid, path, item_type, kind))
        return r.as_dict() if r is not None else None

    def node(self, c, wi: int | None, path: str, hints, limit: int = 500) -> dict:
        if wi is None:
            child_rows = []
            for d in self.roots(c):
                t = self.tally(c, d, None)
                child_rows.append(
                    {
                        "name": self.info.root_label(d[D_W]),
                        "root": self.info.root_id(d[D_W]),
                        "path": "",
                        "n": d[D_N],
                        "b": d[D_B],
                        "subfolders": d[D_NSUB],
                        "own": None,
                        "effective": None,
                        "tally": tally_dict(t),
                        "status": status_of(t),
                        "is_root_node": True,
                    }
                )
            return {"level": "collection", "crumbs": [], "children": child_rows, "children_total": len(child_rows), "piles": [], "files": [], "files_total": 0}
        w = self.info.root_id(wi)
        d = self.store.dir_by_path(c, self.info, wi, path)
        if d is None:
            raise HttpError(404, "Ordner nicht (mehr) im Bestand")
        eff = self.folder_rule(w, path)
        crumbs = [{"label": self.info.root_label(wi), "root": w, "path": ""}]
        acc = []
        for seg in path.split("/") if path else []:
            acc.append(seg)
            crumbs.append({"label": seg, "root": w, "path": "/".join(acc)})
        parent_rule = self.folder_rule(w, split_path(path)[0]) if path else None
        t_self = self.tally(c, d, parent_rule)
        child_rows = []
        children = self.store.children(c, self.info, d[D_ID])
        for ch in children[:limit]:
            t = self.tally(c, ch, eff)
            own = self.rows.get((w, ch[D_PATH], "folder", ""))
            ce = self.folder.get((w, ch[D_PATH])) or eff
            child_rows.append(
                {
                    "name": ch[D_NAME],
                    "root": w,
                    "path": ch[D_PATH],
                    "n": ch[D_N],
                    "b": ch[D_B],
                    "subfolders": ch[D_NSUB],
                    "icloud_n": ch[D_NI],
                    "nas_only": self.nas_only(w, ch[D_PATH]),
                    "empty": bool(ch[D_EMPTY]),
                    "own": own.as_dict() if own is not None else None,
                    "effective": self._eff_dict(ce, ch[D_PATH]),
                    "tally": tally_dict(t),
                    "status": status_of(t),
                    "confirm": ch[D_N] > CONFIRM_FILES or ch[D_B] > CONFIRM_BYTES,
                    "suggestion": hints.folder(w, ch),
                }
            )
        piles, loose = self._direct_view(c, w, d, eff, hints)
        return {
            "level": "folder",
            "root": w,
            "root_label": self.info.root_label(wi),
            "path": path,
            "name": d[D_NAME] or self.info.root_label(wi),
            "is_root": path == "",
            "n": d[D_N],
            "b": d[D_B],
            "crumbs": crumbs,
            "own": self.row_info(w, path, "folder") if path else None,
            "effective": self._eff_dict(eff, path),
            "tally": tally_dict(t_self),
            "status": status_of(t_self),
            "confirm": d[D_N] > CONFIRM_FILES or d[D_B] > CONFIRM_BYTES,
            "children": child_rows,
            "children_total": len(children),
            "piles": piles,
            "files": loose[:300],
            "files_total": len(loose),
        }

    def _eff_dict(self, r: Row | None, path: str) -> dict | None:
        if r is None:
            return None
        return {"action": r.action, "from_path": r.path, "inherited": r.path != path}

    def _direct_view(self, c, w: str, d, eff: Row | None, hints):
        path = d[D_PATH]
        files = self.store.direct_files(c, self.info, d[D_ID])
        files.sort(key=lambda f: (-f[F_S], f[F_NAME]))
        piles = []
        loose = []
        groups: dict[int, list] = {}
        if len(files) > 6:
            for f in files:
                if not is_big(f[F_S], d[D_B]):
                    groups.setdefault(f[F_K], []).append(f)
            groups = {k: v for k, v in groups.items() if len(v) > 2}
        in_group = {f[F_ID] for v in groups.values() for f in v}
        for k, lst in sorted(groups.items(), key=lambda kv: -sum(f[F_S] for f in kv[1])):
            kind = kinds.KINDS[k]
            t = [0] * TL
            for f in lst:
                r = self.resolve_file(w, path, f[F_NAME], f[F_K], f[F_S], f[F_M], d[D_B], inherited=eff)
                i = ACT_I[r.action] if r is not None else OPEN
                t[2 * i] += 1
                t[2 * i + 1] += f[F_S]
            b = sum(f[F_S] for f in lst)
            st = self.piles.get((w, path, kind))
            piles.append(
                {
                    "kind": kind,
                    "title": f"{len(lst)} {kinds.label(kind, len(lst))}",
                    "n": len(lst),
                    "b": b,
                    "own": st.as_dict() if st is not None else None,
                    "tally": tally_dict(t),
                    "status": status_of(t),
                    "confirm": len(lst) > CONFIRM_FILES or b > CONFIRM_BYTES,
                    "suggestion": hints.pile(w, path, kind),
                    "previews": spread([f[F_T] for f in lst if f[F_T]], 4),
                }
            )
        for f in files:
            if f[F_ID] in in_group:
                continue
            loose.append(self.file_dict(c, w, d, f, eff, hints))
        return piles, loose

    def file_dict(self, c, w: str, d, f, eff, hints=None) -> dict:
        path = d[D_PATH]
        r = self.resolve_file(w, path, f[F_NAME], f[F_K], f[F_S], f[F_M], d[D_B], inherited=eff)
        own = self.rows.get((w, join(path, f[F_NAME]), "file", ""))
        out = {
            "name": f[F_NAME],
            "path": join(path, f[F_NAME]),
            "s": f[F_S],
            "m": f[F_M],
            "kind": kinds.KINDS[f[F_K]],
            "preview": f[F_T],
            "clip": bool(f[F_V]),
            "icloud": f[F_I],
            "nas_only": self.nas_only(w, join(path, f[F_NAME])),
            "own": own.as_dict() if own is not None else None,
            "effective": None
            if r is None
            else {"action": r.action, "type": r.type, "from_path": r.path, "inherited": r.type != "file"},
        }
        if hints is not None:
            out["suggestion"] = hints.file(c, w, d, f)
        return out

    # ── Inhalt (Detailblatt) ─────────────────────────────────────────────────
    def contents(self, c, wi: int, item_type: str, path: str, kind: str | None, offset: int, limit: int, hints) -> dict:
        w = self.info.root_id(wi)
        if item_type == "file":
            d, f = self.store.file_by_path(c, self.info, wi, path)
            if f is None:
                raise HttpError(404, "Datei nicht (mehr) im Bestand")
            eff = self.folder_rule(w, d[D_PATH])
            out = self.file_dict(c, w, d, f[:9], eff, hints)
            out["text"] = f[9]
            return {"file": out, "note": (self.rows.get((w, path, "file", "")) or _NoRow).note}
        d = self.store.dir_by_path(c, self.info, wi, path)
        if d is None:
            raise HttpError(404, "Ordner nicht (mehr) im Bestand")
        eff = self.folder_rule(w, path)
        if item_type == "pile":
            if kind not in kinds.KIND_INDEX:
                raise HttpError(400, "unbekannte Art")
            k = kinds.KIND_INDEX[kind]
            rows = c.execute(
                f"SELECT {F_COLS} FROM {self.info.f} WHERE dir=? AND k=? ORDER BY m, name",
                (d[D_ID], k),
            ).fetchall()
            rows = [f for f in rows if not is_big(f[F_S], d[D_B])]
            page = rows[offset : offset + limit]
            return {
                "folders": [],
                "files": [self.file_dict(c, w, d, f, eff) for f in page],
                "total": len(rows),
                "offset": offset,
                "note": (self.rows.get((w, path, "pile", kind)) or _NoRow).note,
            }
        kids = self.store.children(c, self.info, d[D_ID])
        folders = [
            {"name": ch[D_NAME], "path": ch[D_PATH], "n": ch[D_N], "b": ch[D_B], "empty": bool(ch[D_EMPTY])}
            for ch in kids[:60]
        ]
        total = d[D_ND]
        page = c.execute(
            f"SELECT {F_COLS} FROM {self.info.f} WHERE dir=? ORDER BY s DESC, name LIMIT ? OFFSET ?",
            (d[D_ID], limit, offset),
        ).fetchall()
        return {
            "folders": folders if offset == 0 else [],
            "folders_total": len(kids),
            "files": [self.file_dict(c, w, d, f, eff) for f in page],
            "total": total,
            "offset": offset,
            "previews": (d[D_SAMPLES] or "").split(",") if d[D_SAMPLES] else [],
            "note": (self.rows.get((w, path, "folder", "")) or _NoRow).note,
        }

    # ── Finder (Raster mit Vorschau, seitenweise) ────────────────────────────
    def finder(self, c, wi: int, item_type: str, path: str, kind: str | None, sort: str, offset: int, limit: int) -> dict:
        """Inhalt eines Ordners (Unterordner zuerst, dann Dateien) bzw. eines
        Stapels, sortiert und seitenweise — für die Finder-Ansicht und Quick Look.
        Je Eintrag die eigene und die wirksame Entscheidung."""
        w = self.info.root_id(wi)
        if sort not in FINDER_SORT:
            raise HttpError(400, "sort ungültig")
        fsort, dsort = FINDER_SORT[sort]
        d = self.store.dir_by_path(c, self.info, wi, path)
        if d is None:
            raise HttpError(404, "Ordner nicht (mehr) im Bestand")
        eff = self.folder_rule(w, path)
        F = self.info.f
        items: list[dict] = []
        if item_type == "pile":
            if kind not in kinds.KIND_INDEX:
                raise HttpError(400, "unbekannte Art")
            k = kinds.KIND_INDEX[kind]
            # Stapel = Dateien der Art ohne die „großen“ (die sind eigene Karten)
            small = "NOT (s > ? AND s * 4 > ?)"
            args = (d[D_ID], k, BIG_BYTES, d[D_B])
            n_files = c.execute(f"SELECT count(*) FROM {F} WHERE dir=? AND k=? AND {small}", args).fetchone()[0]
            n_dirs = 0
            rows = c.execute(
                f"SELECT {F_COLS}, x FROM {F} WHERE dir=? AND k=? AND {small} ORDER BY {dsort} LIMIT ? OFFSET ?",
                (*args, limit, offset),
            ).fetchall()
            for f in rows:
                items.append(self._finder_file(c, w, d, f, eff))
            note = (self.rows.get((w, path, "pile", kind)) or _NoRow).note
            title = f"{n_files} {kinds.label(kind, n_files)}"
        else:
            n_dirs = d[D_NSUB]
            n_files = d[D_ND]
            if offset < n_dirs:
                kids = c.execute(
                    f"SELECT {self.store.DIR_COLS} FROM {self.info.d} WHERE parent=? ORDER BY {fsort} LIMIT ? OFFSET ?",
                    (d[D_ID], limit, offset),
                ).fetchall()
                for ch in kids:
                    t = self.tally(c, ch, eff)
                    own = self.rows.get((w, ch[D_PATH], "folder", ""))
                    ce = self.folder.get((w, ch[D_PATH])) or eff
                    items.append({
                        "type": "folder",
                        "name": ch[D_NAME],
                        "path": ch[D_PATH],
                        "n": ch[D_N],
                        "b": ch[D_B],
                        "m": ch[D_MMAX],
                        "subfolders": ch[D_NSUB],
                        "icloud_n": ch[D_NI],
                        "nas_only": self.nas_only(w, ch[D_PATH]),
                        "empty": bool(ch[D_EMPTY]) or ch[D_N] == 0,
                        "previews": (ch[D_SAMPLES] or "").split(",")[:4] if ch[D_SAMPLES] else [],
                        "own": own.as_dict() if own is not None else None,
                        "effective": self._eff_dict(ce, ch[D_PATH]),
                        "status": status_of(t),
                        "confirm": ch[D_N] > CONFIRM_FILES or ch[D_B] > CONFIRM_BYTES,
                    })
            rest = limit - len(items)
            if rest > 0 and n_files:
                foff = max(0, offset - n_dirs)
                rows = c.execute(
                    f"SELECT {F_COLS}, x FROM {F} WHERE dir=? ORDER BY {dsort} LIMIT ? OFFSET ?",
                    (d[D_ID], rest, foff),
                ).fetchall()
                for f in rows:
                    items.append(self._finder_file(c, w, d, f, eff))
            note = (self.rows.get((w, path, "folder", "")) or _NoRow).note
            title = d[D_NAME] or self.info.root_label(wi)
        return {
            "items": items,
            "total": n_dirs + n_files,
            "folders_total": n_dirs,
            "files_total": n_files,
            "offset": offset,
            "sort": sort,
            "title": title,
            "root": w,
            "root_label": self.info.root_label(wi),
            "path": path,
            "kind": kind if item_type == "pile" else None,
            "type": item_type,
            "n": d[D_N],
            "b": d[D_B],
            "note": note,
        }

    def _finder_file(self, c, w: str, d, f, eff) -> dict:
        out = self.file_dict(c, w, d, f[:9], eff)
        out["type"] = "file"
        if f[9] and not f[F_T]:
            out["text"] = f[9]
        return out

    # ── Ergebnis ─────────────────────────────────────────────────────────────
    def result(self, c) -> dict:
        folders = []
        for root in self.roots(c):
            wi = root[D_W]
            w = self.info.root_id(wi)
            for ch in self.store.children(c, self.info, root[D_ID]):
                t = self.tally(c, ch, None)
                folders.append(
                    {
                        "root": w,
                        "root_label": self.info.root_label(wi),
                        "path": ch[D_PATH],
                        "name": ch[D_NAME],
                        "n": ch[D_N],
                        "b": ch[D_B],
                        "tally": tally_dict(t),
                        "status": status_of(t),
                    }
                )
            if root[D_ND]:
                t = [0] * TL
                for f in self.store.direct_files(c, self.info, root[D_ID]):
                    r = self.resolve_file(w, "", f[F_NAME], f[F_K], f[F_S], f[F_M], root[D_B], inherited=None)
                    i = ACT_I[r.action] if r is not None else OPEN
                    t[2 * i] += 1
                    t[2 * i + 1] += f[F_S]
                folders.append(
                    {
                        "root": w,
                        "root_label": self.info.root_label(wi),
                        "path": "",
                        "name": "(lose Dateien)",
                        "n": root[D_ND],
                        "b": root[D_BD],
                        "tally": tally_dict(t),
                        "status": status_of(t),
                    }
                )
        notes = []
        for r in sorted(self.rows.values(), key=lambda r: (r.root, r.path, r.kind)):
            if r.note:
                notes.append(
                    {
                        "root": r.root,
                        "root_label": self.info.root_label(r.root),
                        "path": r.path,
                        "type": r.type,
                        "kind": r.kind or None,
                        "action": r.action,
                        "note": r.note,
                        "by": r.by,
                        "at": r.at,
                    }
                )
        return {"folders": folders, "notes": notes, "rules": sum(1 for r in self.rows.values() if r.effective)}


class _NoRow:
    note = None


def get_ctx(store: Store, collection: str) -> Ctx:
    """Kontext holen (Aufrufer hält ``store.lock_for(sammlung)``)."""
    inf = store.info(collection)
    if inf is None:
        raise HttpError(409, "Noch kein Bestand da", code="no_index")
    ctx = store.ctx_cache.get(collection)
    if not isinstance(ctx, Ctx) or ctx.gen != inf.gen or ctx.info is not inf:
        ctx = Ctx(store, collection, inf)
        store.ctx_cache[collection] = ctx
    return ctx


def effective_rule(root: str, path: str, rules: list[dict], kind: str | None = None) -> dict | None:
    """Referenz-Auflösung auf Export-Regeln (wie das NAS-Werkzeug).

    1. Regel genau auf ``pfad``; 2. Stapelregel auf ``dir(pfad)``, deren
    ``dateien`` den Namen enthalten (oder — ohne Liste — deren ``art`` passt);
    3. Ordnerregel auf ``dir(pfad)``, dann auf jedem Vorfahren.
    Gleich spezifische Regeln: die jüngere (``am``) gewinnt.
    """
    dpath, name = split_path(path)
    eff = [r for r in rules if r.get("root") == root and r.get("action") in EFFECTIVE]

    def youngest(cands):
        return max(cands, key=lambda r: r.get("at") or "") if cands else None

    hit = youngest([r for r in eff if r["path"] == path and "kind" not in r])
    if hit:
        return hit
    st = []
    for r in eff:
        if r["path"] == dpath and "kind" in r:
            if "files" in r:
                if name in r["files"]:
                    st.append(r)
            elif kind is not None and r["kind"] == kind:
                st.append(r)
    hit = youngest(st)
    if hit:
        return hit
    for p in [dpath, *ancestors(dpath)]:
        hit = youngest([r for r in eff if r["path"] == p and "kind" not in r])
        if hit:
            return hit
    return None

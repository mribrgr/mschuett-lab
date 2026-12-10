"""Vorschläge („Schnell aufräumen“) und Hinweise auf Karten.

Gruppen gelten nur für noch offene Dateien und werden über die ganze Sammlung
gebildet. „Alle übernehmen“ ist EIN Rückgängig-Eintrag. Regeln aus Vorschlägen
tragen ``vorschlag=1``: sie sind wirksam, teilen aber Ordner in der Queue
nicht auf (sonst zerfiele nach „Systemdateien löschen“ jeder Ordner mit einer
Thumbs.db in Einzelkarten).

Für Pfade unter ``secrets/`` und ``documents/`` wird nie ``loeschen``
vorgeschlagen.

Eingebaute Schutzregeln (``Guard``) — nie Teil einer Datei-Gruppe:
bedeutsame (oft leere) Dateien wie ``__init__.py``, ``.gitkeep``, ``LICENSE``,
alles in Code-Repositories (ein Ordner oder Vorfahr mit ``.git`` oder einer
Projektdatei wie ``pyproject.toml``/``package.json``) und alles unter ``.git/``
bzw. ``node_modules/``. Repositories werden besser als Ganzes entschieden.

Dazu kommen Ausschlüsse der Nutzer je Gruppe (``Excl``: einzelner Eintrag,
alles in einem Ordner, alle Dateien mit einem Namen) sowie Notiz und
„ausgeblendet“ je Gruppe — gespeichert in ``sugg_excludes``/``sugg_groups``.
Ein Ausschluss ist KEINE Entscheidung: der Eintrag bleibt einfach offen.
"""

from __future__ import annotations

import time
from collections import Counter

from . import kinds
from .cards import D_EMPTY, D_N, D_PATH, F_ID, F_K, F_NAME, F_S, OB, ON, Ctx, join
from .store import HttpError, ancestors, is_big, now_iso

PROTECTED = ("secrets", "documents")
SYS = kinds.KIND_INDEX["system"]
INST = kinds.KIND_INDEX["installer"]

# id, Titel, Aktion, Grund (Einzahl, für Karten-Hinweise), Erklärung
GROUPS = (
    ("system", "Systemdateien", "delete", "Systemdatei", "Thumbs.db, .DS_Store, Desktop.ini & Co. – von Programmen angelegt, ohne eigenen Inhalt."),
    ("installer", "Installationsdateien", "delete", "Installationsdatei", "Setup-Programme und Abbilder (exe, dmg, iso …) – lassen sich meist neu herunterladen."),
    ("empty", "Leere Dateien & Ordner", "delete", "leer", "Dateien mit 0 Byte und Ordner ohne Inhalt."),
    ("duplicates", "Mögliche Duplikate", "delete", "mögliches Duplikat", "Gleicher Name und gleiche Größe. Die Kopie mit dem kürzesten Pfad bleibt."),
    ("game_saves", "Spielstände", "archive", "Spielstand", "Alles unter games/ – bleibt erhalten, wandert ins Archiv."),
    ("device_backups", "Geräte-Sicherungen", "archive", "Geräte-Sicherung", "Alles unter device-backups/ – bleibt erhalten, wandert ins Archiv."),
)
GROUP_BY_ID = {g[0]: g for g in GROUPS}
PATH_GROUPS = {"game_saves": "games", "device_backups": "device-backups"}
SCOPES = ("item", "folder", "name")

# Dateien, die leer (oder doppelt) sein dürfen und trotzdem gebraucht werden
MEANINGFUL = frozenset({
    "__init__.py", "__main__.py", "conftest.py", "py.typed", ".gitkeep", ".keep", ".gitignore", ".gitattributes",
    ".gitmodules", ".npmignore", ".dockerignore", ".nojekyll", "cname", ".env.example", "makefile",
})
# Ein Ordner mit einer dieser Dateien (oder einem .git) ist ein Code-Repository
REPO_FILES = ("pyproject.toml", "setup.py", "package.json", "Cargo.toml", "go.mod", "flake.nix", "pom.xml", ".git")
REPO_SUFFIXES = (".csproj", ".sln")
JUNK_DIRS = frozenset({".git", "node_modules"})


def meaningful(name: str) -> bool:
    n = name.lower()
    return (
        n in MEANINGFUL
        or n.startswith(("readme", "license", "licence"))
        or (n.startswith("requirements") and n.endswith(".txt"))
        or n.endswith((".lock", ".sum"))
    )


def repo_roots(ctx: Ctx, c) -> set[tuple[int, str]]:
    """(Wurzel-Index, Pfad) aller Repository-Ordner — einmal je Index-Stand."""
    cached = getattr(ctx, "_repo_roots", None)
    if cached is not None:
        return cached
    inf = ctx.info
    marks = ",".join("?" * len(REPO_FILES))
    likes = " OR ".join("name LIKE ?" for _ in REPO_SUFFIXES)
    q = f"""SELECT w, path FROM {inf.d} WHERE id IN (
              SELECT parent FROM {inf.d} WHERE name = '.git'
              UNION SELECT dir FROM {inf.f} WHERE name IN ({marks}) OR {likes})"""
    out = {(w, p) for w, p in c.execute(q, (*REPO_FILES, *(f"%{x}" for x in REPO_SUFFIXES)))}
    ctx._repo_roots = out
    return out


class Guard:
    """Eingebaute Schutzregeln (siehe Modultext). ``True`` heißt: nie vorschlagen."""

    def __init__(self, ctx: Ctx, c):
        self.roots = repo_roots(ctx, c)
        self._memo: dict[tuple[int, str], bool] = {}

    def in_repo(self, wi: int, dpath: str) -> bool:
        key = (wi, dpath)
        v = self._memo.get(key)
        if v is None:
            roots = self.roots
            v = (
                any(seg in JUNK_DIRS for seg in dpath.split("/"))
                or key in roots
                or (bool(roots) and any((wi, a) in roots for a in ancestors(dpath)))
            )
            self._memo[key] = v
        return v

    def file(self, wi: int, dpath: str, name: str) -> bool:
        return meaningful(name) or self.in_repo(wi, dpath)

    def folder(self, wi: int, path: str) -> bool:
        return self.in_repo(wi, path)


class Excl:
    """Ausschlüsse der Nutzer für EINE Gruppe; zählt Treffer je Regel mit."""

    def __init__(self, state: dict | None, gid: str, collect: bool = False):
        self.items: set[tuple[str, str]] = set()
        self.folders: set[tuple[str, str]] = set()
        self.names: set[str] = set()
        self.rules: list[dict] = []
        for r in (state or {}).get("excludes", []):
            if r["grp"] != gid:
                continue
            self.rules.append(r)
            if r["scope"] == "item":
                self.items.add((r["root"], r["path"]))
            elif r["scope"] == "folder":
                self.folders.add((r["root"], r["path"]))
            else:
                self.names.add(r["path"])
        self.hits: Counter = Counter()
        self.collect = collect
        self.matched: list[tuple] = []

    def __bool__(self) -> bool:
        return bool(self.rules)

    def match(self, w: str, dpath: str, name: str | None) -> tuple | None:
        """Passende Regel (scope, root, path) oder None. ``name=None``: Ordner ``dpath``."""
        path = dpath if name is None else join(dpath, name)
        rule = None
        if (w, path) in self.items:
            rule = ("item", w, path)
        elif name is not None and name.lower() in self.names:
            rule = ("name", "", name.lower())
        elif self.folders:
            base = path if name is None else dpath
            for a in (base, *ancestors(base)):
                if (w, a) in self.folders:
                    rule = ("folder", w, a)
                    break
        if rule is not None:
            self.hits[rule] += 1
        return rule

    @property
    def total(self) -> int:
        return sum(self.hits.values())


def group_state(state: dict | None, gid: str) -> dict:
    return (state or {}).get("groups", {}).get(gid) or {"note": None, "hidden": False}


def protected(path: str) -> bool:
    top = path.split("/", 1)[0]
    return top in PROTECTED


def _top(path: str) -> str:
    return path.split("/", 1)[0]


def hint(gid: str, extra: str | None = None) -> dict:
    g = GROUP_BY_ID[gid]
    out = {"group": gid, "action": g[2], "reason": g[3]}
    if extra:
        out["original"] = extra
    return out


class Hints:
    """Hinweise für Karten und Ordnerzeilen (erste passende Gruppe gewinnt).
    Schutzregeln, Ausschlüsse und ausgeblendete Gruppen gelten auch hier;
    beides wird erst beim ersten Bedarf geladen."""

    def __init__(self, ctx: Ctx):
        self.ctx = ctx
        self._state = None
        self._guard = None
        self._excl: dict[str, Excl] = {}

    def _st(self) -> dict:
        if self._state is None:
            self._state = self.ctx.store.sugg_state(self.ctx.s)
        return self._state

    def _g(self, c=None) -> Guard:
        if self._guard is None:
            if c is None:
                with self.ctx.store.db() as c2:
                    self._guard = Guard(self.ctx, c2)
            else:
                self._guard = Guard(self.ctx, c)
        return self._guard

    def _ok(self, gid: str, w: str, dpath: str, name: str | None) -> bool:
        st = self._st()
        if group_state(st, gid)["hidden"]:
            return False
        ex = self._excl.get(gid)
        if ex is None:
            ex = self._excl[gid] = Excl(st, gid)
        return not (ex and ex.match(w, dpath, name))

    def _path_hint(self, w: str, path: str) -> dict | None:
        if self.ctx.info.up_of(w) != "archive":
            return None  # nie Archiv in Foto-Wurzeln vorschlagen
        top = _top(path)
        for gid, prefix in PATH_GROUPS.items():
            if top == prefix and self._ok(gid, w, prefix, None):
                return hint(gid)
        return None

    def folder(self, w: str, d) -> dict | None:
        path = d[D_PATH]
        if (d[D_EMPTY] or d[D_N] == 0) and not protected(path):
            wi = self.ctx.info.root_index(w)
            if not self._g().folder(wi, path) and self._ok("empty", w, path, None):
                return hint("empty")
        return self._path_hint(w, path)

    def pile(self, w: str, dpath: str, kind: str) -> dict | None:
        if not protected(dpath) and kind in ("system", "installer"):
            wi = self.ctx.info.root_index(w)
            if not self._g().in_repo(wi, dpath) and not group_state(self._st(), kind)["hidden"]:
                return hint(kind)
        return self._path_hint(w, dpath)

    def file(self, c, w: str, d, f) -> dict | None:
        dpath = d[D_PATH]
        name = f[F_NAME]
        path = join(dpath, name)
        if not protected(path) and not self._g(c).file(self.ctx.info.root_index(w), dpath, name):
            if f[F_K] == SYS:
                if self._ok("system", w, dpath, name):
                    return hint("system")
            elif f[F_K] == INST:
                if self._ok("installer", w, dpath, name):
                    return hint("installer")
            elif f[F_S] == 0:
                if self._ok("empty", w, dpath, name):
                    return hint("empty")
            elif self._ok("duplicates", w, dpath, name):
                keeper = dup_keeper_for(self.ctx, c, f[F_ID])
                if keeper is not None and keeper != (w, path):
                    return hint("duplicates", f"{self.ctx.info.root_label(keeper[0])}/{keeper[1]}")
        return self._path_hint(w, path)


# ── Duplikate ─────────────────────────────────────────────────────────────────

_DUP_SQL = """SELECT f.dk, f.id, f.name, f.s, f.m, f.k, f.t, d.w, d.path, d.b
              FROM {f} f JOIN {d} d ON d.id = f.dir WHERE {where} ORDER BY f.dk, f.id"""


def _dup_groups(ctx: Ctx, c, where: str = "f.dk IS NOT NULL", params=()):
    """Gruppen gleicher (Name klein, Größe) — als Liste von Mitgliedern."""
    cur_dk = None
    members: list = []
    q = _DUP_SQL.format(f=ctx.info.f, d=ctx.info.d, where=where)
    for row in c.execute(q, params):
        if row[0] != cur_dk:
            if members:
                yield from _split_exact(members)
            cur_dk, members = row[0], []
        members.append(row)
    if members:
        yield from _split_exact(members)


def _split_exact(members: list):
    by: dict[tuple, list] = {}
    for m in members:
        by.setdefault((m[2].lower(), m[3]), []).append(m)
    for grp in by.values():
        if len(grp) >= 2:
            yield grp


def _keeper(ctx: Ctx, grp: list):
    """Kopie mit dem kürzesten Pfad unter denen, die nicht wirksam gelöscht werden."""
    best = None
    best_key = None
    for m in grp:
        w = ctx.info.root_id(m[7])
        r = ctx.resolve_file(w, m[8], m[2], m[5], m[3], m[4], m[9])
        if r is not None and r.action == "delete":
            continue
        full = join(m[8], m[2])
        k = (len(full), m[7], full)
        if best_key is None or k < best_key:
            best, best_key = m, k
    return best


def dup_keeper_for(ctx: Ctx, c, file_id: int):
    r = c.execute(f"SELECT dk FROM {ctx.info.f} WHERE id=?", (file_id,)).fetchone()
    if not r or r[0] is None:
        return None
    for grp in _dup_groups(ctx, c, "f.dk = ?", (r[0],)):
        if any(m[1] == file_id for m in grp):
            k = _keeper(ctx, grp)
            if k is None:
                return None
            return (ctx.info.root_id(k[7]), join(k[8], k[2]))
    return None


# ── Gruppen ──────────────────────────────────────────────────────────────────


class _Filter:
    """Schutzregeln + Ausschlüsse für einen Durchlauf über eine Gruppe."""

    _AUTO = object()

    def __init__(self, ctx: Ctx, c, gid: str, guard=None, ex=_AUTO, skipped: set | None = None):
        self.inf = ctx.info
        self.guard = guard if guard is not None else Guard(ctx, c)
        self.ex = Excl(ctx.store.sugg_state(ctx.s), gid) if ex is _Filter._AUTO else ex
        self.skipped = skipped

    def ok(self, wi: int, dpath: str, name: str | None) -> bool:
        blocked = self.guard.folder(wi, dpath) if name is None else self.guard.file(wi, dpath, name)
        if not blocked and self.ex:
            blocked = self.ex.match(self.inf.root_id(wi), dpath, name) is not None
        if blocked and self.skipped is not None:
            self.skipped.add((wi, dpath))
        return not blocked


def _file_items(ctx: Ctx, c, gid: str, guard=None, ex=_Filter._AUTO, skipped: set | None = None):
    """Offene, nicht geschützte, nicht ausgeschlossene Dateien einer Datei-Gruppe.

    Liefert Tupel (wi, dpath, name, s, m, k, t, dir_b, extra). Ordner mit
    übersprungenen Einträgen landen in ``skipped`` (für Stapel-Regeln).
    """
    inf = ctx.info
    flt = _Filter(ctx, c, gid, guard, ex, skipped)
    if gid in ("system", "installer"):
        k = SYS if gid == "system" else INST
        q = f"""SELECT d.w, d.path, f.name, f.s, f.m, f.k, f.t, d.b FROM {inf.f} f
                JOIN {inf.d} d ON d.id = f.dir WHERE f.k = {k} ORDER BY d.w, d.path, f.name"""
        for row in c.execute(q):
            if protected(row[1]):
                continue
            w = inf.root_id(row[0])
            if ctx.resolve_file(w, row[1], row[2], row[5], row[3], row[4], row[7]) is None and flt.ok(row[0], row[1], row[2]):
                yield (*row, None)
    elif gid == "empty":
        q = f"""SELECT d.w, d.path, f.name, f.s, f.m, f.k, f.t, d.b FROM {inf.f} f
                JOIN {inf.d} d ON d.id = f.dir WHERE f.s = 0 ORDER BY d.w, d.path, f.name"""
        for row in c.execute(q):
            if protected(join(row[1], row[2])):
                continue
            w = inf.root_id(row[0])
            if ctx.resolve_file(w, row[1], row[2], row[5], row[3], row[4], row[7]) is None and flt.ok(row[0], row[1], row[2]):
                yield (*row, None)
        q = f"SELECT w, path, dm FROM {inf.d} WHERE empty = 1 ORDER BY w, path"
        for wi, path, dm in c.execute(q):
            if not path or protected(path):
                continue
            if ctx.folder_rule(inf.root_id(wi), path) is None and flt.ok(wi, path, None):
                # leerer Ordner: name=None markiert „Ordner“
                yield (wi, path, None, 0, dm or 0, -1, None, 0, None)
    elif gid == "duplicates":
        for grp in _dup_groups(ctx, c):
            keeper = _keeper(ctx, grp)
            if keeper is None:
                continue
            kp = f"{inf.root_label(keeper[7])}/{join(keeper[8], keeper[2])}"
            for m in grp:
                if m is keeper:
                    continue
                path = join(m[8], m[2])
                if protected(path):
                    continue
                w = inf.root_id(m[7])
                if ctx.resolve_file(w, m[8], m[2], m[5], m[3], m[4], m[9]) is None and flt.ok(m[7], m[8], m[2]):
                    yield (m[7], m[8], m[2], m[3], m[4], m[5], m[6], m[9], kp)


def _path_items(ctx: Ctx, c, gid: str, ex=_Filter._AUTO):
    """Ordner-Vorschläge: je Wurzel der Ordner games/ bzw. device-backups/."""
    prefix = PATH_GROUPS[gid]
    if ex is _Filter._AUTO:
        ex = Excl(ctx.store.sugg_state(ctx.s), gid)
    out = []
    for wi in range(len(ctx.info.roots)):
        w = ctx.info.root_id(wi)
        if GROUP_BY_ID[gid][2] == "archive" and ctx.info.up_of(w) != "archive":
            continue  # Foto-Wurzel: ein archive/-Ordner würde in iCloud landen
        d = ctx.store.dir_by_path(c, ctx.info, wi, prefix)
        if d is None:
            continue
        if ctx.folder_rule(w, prefix) is not None:
            continue
        if ex and ex.match(w, prefix, None):
            continue
        t = ctx.tally(c, d, None)
        if t[ON] > 0:
            out.append((wi, d, t[ON], t[OB]))
    return out


def summaries(ctx: Ctx, c) -> dict:
    """Gruppen mit Zahlen, Notiz und Ausschlüssen: {"groups": [...], "hidden": [...]}."""
    state = ctx.store.sugg_state(ctx.s)
    key = (ctx_version(ctx), state["gen"])
    cache = getattr(ctx, "_sugg_cache", None)
    if cache is not None and cache[0] == key:
        return cache[1]
    shown, hidden = [], []
    guard = Guard(ctx, c)
    for gid, title, action, reason, text in GROUPS:
        n = b = nd = 0
        examples: list[str] = []
        ex = Excl(state, gid)
        if gid in PATH_GROUPS:
            for wi, d, on, ob in _path_items(ctx, c, gid, ex):
                n += on
                b += ob
                examples.append(f"{ctx.info.root_label(wi)}/{d[D_PATH]}/")
        else:
            for it in _file_items(ctx, c, gid, guard, ex):
                if it[2] is None:
                    nd += 1  # leerer Ordner
                else:
                    n += 1
                b += it[3]
                if len(examples) < 3:
                    examples.append(join(it[1], it[2]) if it[2] is not None else it[1] + "/")
        gs = group_state(state, gid)
        if n or nd or ex.total or gs["hidden"]:
            g = {"id": gid, "title": title, "action": action, "explanation": text, "n": n, "folders": nd, "b": b,
                 "examples": examples, "note": gs["note"], "hidden": bool(gs["hidden"]),
                 "excluded": ex.total, "rules": len(ex.rules)}
            (hidden if gs["hidden"] else shown).append(g)
    out = {"groups": shown, "hidden": hidden}
    ctx._sugg_cache = (key, out)
    return out


def ctx_version(ctx: Ctx) -> int:
    return getattr(ctx, "version", 0)


def _note_of(ctx: Ctx, key: tuple) -> str | None:
    r = ctx.rows.get(key)
    return r.note if r is not None else None


def items(ctx: Ctx, c, gid: str, offset: int, limit: int, show: str = "open") -> dict:
    """Einträge einer Gruppe (``show="open"``) bzw. die ausgeschlossenen
    (``show="excluded"``, je mit der Regel, die sie ausschließt). Dazu immer
    die Ausschluss-Regeln der Gruppe mit Trefferzahl."""
    if gid not in GROUP_BY_ID:
        raise HttpError(404, "unbekannter Vorschlag")
    if show not in ("open", "excluded"):
        raise HttpError(400, "show ungültig")
    g = GROUP_BY_ID[gid]
    state = ctx.store.sugg_state(ctx.s)
    gs = group_state(state, gid)
    inf = ctx.info
    out = []
    total = 0
    ex = Excl(state, gid)

    def take(e: dict) -> None:
        nonlocal total
        if offset <= total < offset + limit:
            out.append(e)
        total += 1

    if gid in PATH_GROUPS:
        if show == "open":
            for wi, d, on, ob in _path_items(ctx, c, gid, ex):
                take({"type": "folder", "root": inf.root_id(wi), "root_label": inf.root_label(wi), "path": d[D_PATH], "n": on, "b": ob,
                      "note": _note_of(ctx, (inf.root_id(wi), d[D_PATH], "folder", ""))})
        else:
            _path_items(ctx, c, gid, ex)
            for (scope, root, path), n in ex.hits.items():
                take({"type": "folder", "root": root, "root_label": inf.root_label(root), "path": path, "n": None, "b": None,
                      "rule": {"scope": scope, "root": root, "path": path}})
    else:
        def entry(it, rule=None) -> dict:
            wi, dpath, name, s, m, k, t, _b, extra = it
            w = inf.root_id(wi)
            path = dpath if name is None else join(dpath, name)
            e = {
                "type": "folder" if name is None else "file",
                "root": w,
                "root_label": inf.root_label(wi),
                "path": path,
                "s": s,
                "m": m,
                "kind": kinds.KINDS[k] if k is not None and k >= 0 else None,
                "preview": t,
                "note": _note_of(ctx, (w, path, "folder" if name is None else "file", "")),
            }
            if extra:
                e["original"] = extra
            if rule is not None:
                e["rule"] = {"scope": rule[0], "root": rule[1], "path": rule[2]}
            return e

        if show == "open":
            for it in _file_items(ctx, c, gid, None, ex):
                take(entry(it))
        else:
            # Ausgeschlossene: dieselbe Gruppe ohne Ausschlüsse durchgehen, Treffer sammeln
            probe = Excl(state, gid)
            for it in _file_items(ctx, c, gid, None, None):
                rule = probe.match(inf.root_id(it[0]), it[1], it[2])
                if rule is not None:
                    take(entry(it, rule))
            ex = probe
    rules = []
    for r in ex.rules:
        k = (r["scope"], r["root"], r["path"])
        rules.append({**r, "n": ex.hits.get(k, 0)})
    return {
        "group": {"id": gid, "title": g[1], "action": g[2], "explanation": g[4], "note": gs["note"], "hidden": bool(gs["hidden"])},
        "items": out, "total": total, "offset": offset, "show": show, "rules": rules, "excluded": ex.total,
    }


def plan_apply(ctx: Ctx, c, gid: str, user: str, stats: dict):
    """Änderungen für „Alle übernehmen“ als Generator (key, neu-dict).

    Zählt ``stats["n"]`` (Dateien) und ``stats["b"]`` (Bytes) mit. Ein Generator,
    damit 50.000 Duplikat-Regeln nie gleichzeitig im Speicher liegen.
    """
    if gid not in GROUP_BY_ID:
        raise HttpError(404, "unbekannter Vorschlag")
    action = GROUP_BY_ID[gid][2]
    at = now_iso()
    now_epoch = int(time.time())
    stats.setdefault("n", 0)
    stats.setdefault("b", 0)

    def new(key):
        old = ctx.rows.get(key)
        return {"action": action, "note": old.note if old else None, "by": user, "at": at, "suggested": 1}

    if gid in PATH_GROUPS:
        for wi, d, on, ob in _path_items(ctx, c, gid):
            key = (ctx.info.root_id(wi), d[D_PATH], "folder", "")
            stats["n"] += on
            stats["b"] += ob
            yield key, new(key)
        return

    if gid in ("system", "installer"):
        kind = gid
        by_dir: dict[tuple[int, str], list] = {}
        skipped: set[tuple[int, str]] = set()
        for it in _file_items(ctx, c, gid, skipped=skipped):
            by_dir.setdefault((it[0], it[1]), []).append(it)
            stats["n"] += 1
            stats["b"] += it[3]
        for (wi, dpath), lst in by_dir.items():
            w = ctx.info.root_id(wi)
            st = ctx.piles.get((w, dpath, kind))
            loose = lst
            # Stapel-Regel nur, wenn im Ordner nichts geschützt/ausgeschlossen ist –
            # sie träfe sonst auch die übersprungenen Dateien
            if (st is None or not st.effective) and (wi, dpath) not in skipped:
                skey = (w, dpath, "pile", kind)
                yield skey, new(skey)
                # Was die Stapelregel nicht erfasst (groß oder jünger), bekommt eine eigene Regel
                loose = [it for it in lst if is_big(it[3], it[7]) or it[4] > now_epoch]
            for it in loose:
                key = (w, join(dpath, it[2]), "file", "")
                yield key, new(key)
        return

    # Datei-Gruppen (leer, duplikate): erst sammeln, dann schreiben — die Liste
    # enthält nur kompakte Schlüssel, damit sich Lesen und Schreiben nicht
    # gegenseitig beeinflussen (Duplikat-Original hängt von Entscheidungen ab).
    keys: list[tuple] = []
    for it in _file_items(ctx, c, gid):
        wi, dpath, name = it[0], it[1], it[2]
        w = ctx.info.root_id(wi)
        if name is None:
            keys.append((w, dpath, "folder", ""))
        else:
            keys.append((w, join(dpath, name), "file", ""))
            stats["n"] += 1
        stats["b"] += it[3]
    for key in keys:
        yield key, new(key)

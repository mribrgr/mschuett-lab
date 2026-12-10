"""Spiel: Verlauf (Journal), Ringe, Räume, Wochenserie, Abzeichen.

Grundregeln (Design-Brief):
- Gezählt wird eine *Entscheidung*: Behalten, Archiv oder Löschen zählen je 1,
  ein „Alle übernehmen“ zählt 1. Später und Einzeln ansehen zählen nicht,
  Umentscheiden zählt nicht doppelt, Rückgängig nimmt die Zählung zurück.
- Kein Ring, kein Abzeichen und keine Zahl hängt davon ab, WELCHE Aktion
  gewählt wurde. Löschen wird nie belohnt.
- Heute, Serie und Abzeichen gehören der Person; Gesamt und Räume der Sammlung.

Tage und Wochen laufen in Europe/Berlin. Die Sommerzeit wird hier selbst
gerechnet (letzter Sonntag im März/Oktober, 01:00 UTC), damit der Dienst keine
Zeitzonen-Datenbank im Container braucht.
"""

from __future__ import annotations

import calendar
import math
import re
import time
import zlib
from datetime import date, timedelta

from .cards import ACT_I, D_B, D_ID, D_MMIN, D_N, D_NAME, D_PATH, D_W, OB, ON, Ctx
from .store import EFFECTIVE, Store, split_path

ACTIVE_DAY = 10  # Entscheidungen, ab denen ein Tag „aktiv“ ist
WEEK_MIN_DAYS = 2  # aktive Tage, ab denen eine Woche zählt
ROUND = 20
DAILY_GOAL_DEFAULT = 20
TIME_TRAVEL_BEFORE = calendar.timegm((2010, 1, 1, 0, 0, 0))
BIG_WIN_BYTES = 5 * 1000 * 1000 * 1000
CARD_ACTIONS = ("keep", "delete", "archive", "private", "later")
YEAR_RE = re.compile(r"^(19[5-9]\d|20\d\d)$")
PROTECTED_ROOMS = ("documents", "secrets")
PHOTO_ROOTS = ("photos", "fotos")  # die Foto-Wurzel ist EIN breiter Raum

# ── Zeit (Europe/Berlin) ─────────────────────────────────────────────────────


def _last_sunday_utc(year: int, month: int) -> int:
    t = calendar.timegm((year, month, 31, 1, 0, 0))
    wd = time.gmtime(t).tm_wday  # Mo=0 … So=6
    return t - ((wd + 1) % 7) * 86400


def berlin_offset(ts: float) -> int:
    y = time.gmtime(ts).tm_year
    return 7200 if _last_sunday_utc(y, 3) <= ts < _last_sunday_utc(y, 10) else 3600


def day_of(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(ts + berlin_offset(ts)))


def week_id(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def monday_of(d: date) -> date:
    return d - timedelta(days=d.weekday())


# ── Journal ──────────────────────────────────────────────────────────────────

def journal(c, collection: str, user: str, action: str, *, counted: int = 0, n: int = 0, b: int = 0,
            item_type: str | None = None, root: str | None = None, path: str | None = None,
            kind: str | None = None, mmin: int | None = None, batch: int | None = None, ts: float | None = None) -> None:
    """Eine Zeile anhängen (im selben Transaktionsschritt wie die Entscheidung)."""
    ts = int(ts if ts is not None else time.time())
    c.execute(
        """INSERT INTO journal(collection, user, ts, day, action, counted, n, b, type, root, path, kind, mmin, batch)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (collection, user, ts, day_of(ts), action, counted, n, b, item_type, root, path, kind or None, mmin, batch),
    )


def mark_undone(c, batch: int) -> None:
    c.execute("UPDATE journal SET undone=1 WHERE batch=?", (batch,))


# ── Räume ────────────────────────────────────────────────────────────────────

ROOM_STYLE = {
    "audio": ("pink", "audio"), "musik": ("pink", "audio"), "music": ("pink", "audio"),
    "books": ("brown", "book"), "buecher": ("brown", "book"), "bücher": ("brown", "book"),
    "device-backups": ("slate", "device"), "backups": ("slate", "device"),
    "documents": ("blue", "document"), "dokumente": ("blue", "document"),
    "games": ("purple", "game"), "spiele": ("purple", "game"), "saves": ("violet", "game"),
    "lego": ("yellow", "lego"),
    "memories": ("orange", "camera"), "erinnerungen": ("orange", "camera"),
    "notes": ("teal", "notes"), "notes": ("teal", "notes"),
    "work": ("indigo", "work"), "work": ("indigo", "work"),
    "secrets": ("graphite", "lock"),
    "downloads": ("cyan", "download"),
    "projects": ("green", "code"), "projekte": ("green", "code"),
    "people": ("rose", "person"),
}
PALETTE = ("orange", "cyan", "green", "pink", "indigo", "yellow", "teal", "purple", "red", "sky")


def room_style(name: str) -> tuple[str, str]:
    low = name.lower()
    if low in ROOM_STYLE:
        return ROOM_STYLE[low]
    return PALETTE[zlib.crc32(low.encode()) % len(PALETTE)], "folder"


def _state(t: list[int]) -> tuple[str, float]:
    n = sum(t[0::2])
    b = sum(t[1::2])
    dec_b = b - t[OB]
    share = dec_b / b if b else (1.0 if n and not t[ON] else 0.0)
    if n and t[ON] == 0:
        return "done", 1.0
    if n - t[ON] == 0:
        return "untouched", 0.0
    if share >= 0.8:
        return "almost_done", share
    return "started", share


def _year_dirs(ctx: Ctx, c, root) -> list:
    out = []
    for ch in ctx.store.children(c, ctx.info, root[D_ID]):
        if YEAR_RE.match(ch[D_NAME]):
            out.append(ch)
        else:
            for gch in ctx.store.children(c, ctx.info, ch[D_ID]):
                if YEAR_RE.match(gch[D_NAME]):
                    out.append(gch)
    return sorted(out, key=lambda d: d[D_NAME])


def _cards_left(ctx: Ctx, c, wi: int, path: str, t: list[int]) -> int:
    if not t[ON]:
        return 0
    w = ctx.info.root_id(wi)
    if (w, path) in ctx.split or path == "":
        normal, later = ctx.queue_entries(c, (wi, path))
        return len(normal) + len(later)
    return 1


def rooms(ctx: Ctx, c, with_details: bool = True) -> list[dict]:
    """Jeder Ordner der obersten Ebene je Wurzel ist ein Raum; die Wurzel
    „fotos“ ist EIN breiter Raum mit Jahressäulen. Leere Räume fehlen."""
    out = []
    for root in ctx.roots(c):
        wi = root[D_W]
        w = ctx.info.root_id(wi)
        if w in PHOTO_ROOTS:
            t = ctx.tally(c, root, None)
            if not root[D_N]:
                continue
            state, share = _state(t)
            r = {
                "id": w, "root": w, "path": "", "name": ctx.info.root_label(wi),
                "color": "sky", "symbol": "image", "wide": True, "protected": False,
                "state": state, "share": round(share, 4),
            }
            if with_details:
                r.update(_room_numbers(t))
                r["cards"] = _cards_left(ctx, c, wi, "", t)
                years = []
                for yd in _year_dirs(ctx, c, root):
                    yt = ctx.tally(c, yd, ctx.folder_rule(w, split_path(yd[D_PATH])[0]))
                    yb = sum(yt[1::2])
                    years.append({"year": int(yd[D_NAME]), "share": round((yb - yt[OB]) / yb, 4) if yb else 0, "bytes": yb})
                r["years"] = years
            out.append(r)
            continue
        for ch in ctx.store.children(c, ctx.info, root[D_ID]):
            if not ch[D_N]:
                continue
            t = ctx.tally(c, ch, None)
            state, share = _state(t)
            color, symbol = room_style(ch[D_NAME])
            r = {
                "id": f"{w}/{ch[D_PATH]}", "root": w, "path": ch[D_PATH], "name": ch[D_NAME],
                "color": color, "symbol": symbol, "wide": False,
                "protected": ch[D_NAME].lower() in PROTECTED_ROOMS,
                "state": state, "share": round(share, 4),
            }
            if with_details:
                r.update(_room_numbers(t))
                r["cards"] = _cards_left(ctx, c, wi, ch[D_PATH], t)
            out.append(r)
    return out


def _room_numbers(t: list[int]) -> dict:
    n = sum(t[0::2])
    b = sum(t[1::2])
    return {"files": n, "bytes": b, "decided_files": n - t[ON], "decided_bytes": b - t[OB]}


def room_of(ctx: Ctx, root: str, path: str) -> str:
    if root in PHOTO_ROOTS:
        return root
    return f"{root}/{path.split('/', 1)[0]}" if path else root


# ── Zahlen der Person ────────────────────────────────────────────────────────


def _days(c, collection: str, user: str) -> dict[str, tuple[int, int, int, int]]:
    """tag → (entscheidungen, karten, dateien, bytes), ohne Zurückgenommenes."""
    out = {}
    q = """SELECT day, SUM(counted),
                  SUM(CASE WHEN action IN ('keep','delete','archive','private','later') AND type != 'group' THEN 1 ELSE 0 END),
                  SUM(n), SUM(b)
           FROM journal WHERE collection=? AND user=? AND undone=0 GROUP BY day"""
    for day, z, k, n, b in c.execute(q, (collection, user)):
        out[day] = (z or 0, k or 0, n or 0, b or 0)
    return out


def streak(days: dict, today: date) -> dict:
    """Sanfte Wochenserie: Woche zählt ab 2 aktiven Tagen (≥ 10 Entscheidungen).
    Pausenwochen: eine zum Start, eine je 4 gezählte Wochen, höchstens 2."""
    active = {date.fromisoformat(t) for t, v in days.items() if v[0] >= ACTIVE_DAY}
    weeks: dict[date, int] = {}
    for d in active:
        weeks[monday_of(d)] = weeks.get(monday_of(d), 0) + 1
    counted_weeks = {m for m, k in weeks.items() if k >= WEEK_MIN_DAYS}
    this_monday = monday_of(today)
    hist = []
    streak = best = 0
    pauses = 1
    since = 0
    if counted_weeks:
        m = min(counted_weeks)
        while m < this_monday:
            if m in counted_weeks:
                streak += 1
                since += 1
                if since == 4:
                    pauses = min(2, pauses + 1)
                    since = 0
                hist.append((m, "ok"))
            elif streak and pauses:
                pauses -= 1
                hist.append((m, "pause"))
            else:
                streak = 0
                since = 0
                hist.append((m, "empty"))
            best = max(best, streak)
            m += timedelta(days=7)
    this_counts = this_monday in counted_weeks
    shown = streak + (1 if this_counts else 0)
    best = max(best, shown)
    week_days = [(this_monday + timedelta(days=i)) in active for i in range(7)]
    history = [{"week": week_id(m), "status": s} for m, s in hist[-7:]]
    history.append({"week": week_id(this_monday), "status": "ok" if this_counts else "open"})
    return {
        "weeks": shown, "best": best, "pauses": pauses,
        "this_week": {"counts": this_counts, "active_days": sum(week_days), "days": week_days, "id": week_id(this_monday)},
        "history": history,
    }


# ── Abzeichen ────────────────────────────────────────────────────────────────

# id, Name, Regel. Keine Bedingung hängt an der gewählten Aktion.
BADGES = (
    ("first-step", "Eingezogen", "Die erste Entscheidung"),
    ("first-round", "Erste Runde", "20 Karten gesichtet"),
    ("good-day", "Guter Tag", "20 Entscheidungen an einem Tag"),
    ("hundred", "Hundert", "100 Entscheidungen"),
    ("five-hundred", "Fünfhundert", "500 Entscheidungen"),
    ("thousand", "Tausendsassa", "1.000 Entscheidungen"),
    ("first-room", "Erster Raum", "Ein Raum ist aufgeräumt"),
    ("half-home", "Halbe Wohnung", "Die Hälfte der Räume aufgeräumt"),
    ("all-reviewed", "Alles gesichtet", "Jede Datei hat eine Entscheidung"),
    ("time-travel", "Zeitreise", "Etwas von vor 2010 entschieden"),
    ("later-is-now", "Später ist jetzt", "Den Später-Stapel geleert"),
    ("system-gone", "Systemkram weg", "Alle Systemdateien entschieden"),
    ("lego-box", "LEGO-Kiste", "Der LEGO-Raum ist aufgeräumt"),
    ("stick-with-it", "Dranbleiber", "3 Wochen in Folge dabei"),
    ("together", "Zu zweit", "Ihr habt beide hier entschieden"),
    ("big-win", "Großer Wurf", "5 GB mit einer Entscheidung geklärt"),
)
BADGE_BY_ID = {a[0]: a for a in BADGES}


class GameState:
    """Alles, was Ringe/Abzeichen brauchen — einmal je Anfrage berechnet."""

    def __init__(self, ctx: Ctx, c, user: str, now: float | None = None, room_list: list[dict] | None = None):
        self.ctx = ctx
        self.c = c
        self.s = ctx.s
        self.user = user
        self.now = now if now is not None else time.time()
        self.today = date.fromisoformat(day_of(self.now))
        self.days = _days(c, self.s, user)
        self.decisions = sum(v[0] for v in self.days.values())
        self.cards = sum(v[1] for v in self.days.values())
        self.best_day = max((v[0] for v in self.days.values()), default=0)
        self.streak = streak(self.days, self.today)
        self.fs = ctx.progress(c)
        self.rooms = room_list if room_list is not None else rooms(ctx, c, with_details=False)
        self.rooms_done = sum(1 for r in self.rooms if r["state"] == "done")

    def today_numbers(self) -> dict:
        z, k, n, b = self.days.get(self.today.isoformat(), (0, 0, 0, 0))
        return {"decisions": z, "cards": k, "files": n, "bytes": b}

    def _one(self, sql: str, args=()) -> int:
        r = self.c.execute(sql, args).fetchone()
        return (r[0] or 0) if r else 0

    def progress(self, aid: str) -> tuple[int, int] | None:
        """(ist, ziel) — None, wenn das Abzeichen hier nicht möglich ist."""
        s, u = self.s, self.user
        if aid == "first-step":
            return self.decisions, 1
        if aid == "first-round":
            return self.cards, ROUND
        if aid == "good-day":
            return self.best_day, ROUND
        if aid in ("hundred", "five-hundred", "thousand"):
            return self.decisions, {"hundred": 100, "five-hundred": 500, "thousand": 1000}[aid]
        if aid == "first-room":
            return self.rooms_done, 1
        if aid == "half-home":
            return self.rooms_done, max(1, math.ceil(len(self.rooms) / 2))
        if aid == "all-reviewed":
            fs = self.fs
            return (100 if fs["files"] and fs["decided_files"] == fs["files"] else
                    int(100 * fs["decided_bytes"] / fs["bytes"]) if fs["bytes"] else 0), 100
        if aid == "time-travel":
            hit = self._one("SELECT 1 FROM journal WHERE collection=? AND user=? AND counted>0 AND undone=0 AND mmin < ? LIMIT 1",
                            (s, u, TIME_TRAVEL_BEFORE))
            return hit, 1
        if aid == "later-is-now":
            mx = self._one("SELECT v FROM game_values WHERE collection=? AND k='later_max'", (s,))
            if mx < 5:
                return 0, 1
            return (1 if self.ctx.n_later == 0 else 0), 1
        if aid == "system-gone":
            from . import suggest

            inf = self.ctx.info
            total = self._one(f"SELECT count(*) FROM {inf.f} WHERE k=?", (suggest.SYS,))
            if not total:
                return None
            n_open = sum(1 for _ in suggest._file_items(self.ctx, self.c, "system"))
            return (1 if n_open == 0 else 0), 1
        if aid == "lego-box":
            lego = [r for r in self.rooms if r["name"].lower() == "lego"]
            if not lego:
                return None
            return (1 if lego[0]["state"] == "done" else 0), 1
        if aid == "stick-with-it":
            return self.streak["weeks"], 3
        if aid == "together":
            return self._one("SELECT count(DISTINCT user) FROM journal WHERE collection=? AND counted>0 AND undone=0", (s,)), 2
        if aid == "big-win":
            return self._one("SELECT max(b) FROM journal WHERE collection=? AND user=? AND counted>0 AND undone=0", (s, u)), BIG_WIN_BYTES
        return None


def earned(c, collection: str, user: str) -> dict[str, str]:
    return {r[0]: r[1] for r in c.execute("SELECT id, at FROM badges WHERE collection=? AND user=?", (collection, user))}


def check_badges(store: Store, gs: GameState) -> list[dict]:
    """Neu erfüllte Abzeichen eintragen (einmalig, bleiben auch nach Rückgängig)."""
    s, u = gs.s, gs.user
    with store.db() as c:
        have = earned(c, s, u)
    _update_later_max(store, gs)
    news = []
    for aid, name, rule in BADGES:
        if aid in have:
            continue
        p = gs.progress(aid)
        if p is None:
            continue
        current, goal = p
        if current >= goal:
            news.append({"id": aid, "name": name, "rule": rule})
    if news:
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(gs.now))
        with store.write_lock, store.db() as c:
            c.executemany(
                "INSERT OR IGNORE INTO badges(collection, user, id, at) VALUES (?,?,?,?)",
                [(s, u, a["id"], at) for a in news],
            )
    return news


def _update_later_max(store: Store, gs: GameState) -> None:
    cur = gs.ctx.n_later
    if cur <= 0:
        return
    with store.write_lock, store.db() as c:
        c.execute(
            """INSERT INTO game_values(collection, k, v) VALUES (?, 'later_max', ?)
               ON CONFLICT(collection, k) DO UPDATE SET v = max(v, excluded.v)""",
            (gs.s, cur),
        )


# ── Antworten ────────────────────────────────────────────────────────────────


def game_state(store: Store, ctx: Ctx, c, user: str, names: dict[str, str], now: float | None = None) -> dict:
    room_list = rooms(ctx, c, with_details=True)
    gs = GameState(ctx, c, user, now, room_list)
    news = check_badges(store, gs)
    have = earned(c, ctx.s, user)
    badges = []
    for aid, name, rule in BADGES:
        p = gs.progress(aid) if aid not in have else None
        if aid not in have and p is None:
            continue
        e = {"id": aid, "name": name, "rule": rule, "earned": have.get(aid)}
        if p is not None:
            e["current"], e["goal"] = min(p[0], p[1]), p[1]
        badges.append(e)
    fs = gs.fs
    mo = monday_of(gs.today)
    so = mo + timedelta(days=6)
    week = [
        {"user": u, "name": names.get(u, u), "decisions": z or 0}
        for u, z in c.execute(
            """SELECT user, SUM(counted) FROM journal WHERE collection=? AND undone=0 AND day BETWEEN ? AND ?
               GROUP BY user ORDER BY user""",
            (ctx.s, mo.isoformat(), so.isoformat()),
        )
    ]
    persons = gs._one("SELECT count(DISTINCT user) FROM journal WHERE collection=? AND counted>0 AND undone=0", (ctx.s,))
    return {
        "user": user,
        "day": gs.today.isoformat(),
        "today": gs.today_numbers(),
        "total": {
            "files": fs["files"], "bytes": fs["bytes"],
            "decided_files": fs["decided_files"], "decided_bytes": fs["decided_bytes"],
            "share": round(fs["decided_bytes"] / fs["bytes"], 4) if fs["bytes"] else 0,
        },
        "person": {"decisions": gs.decisions, "cards": gs.cards},
        "rooms": room_list,
        "rooms_done": gs.rooms_done,
        "rooms_total": len(room_list),
        "streak": gs.streak,
        "badges": badges,
        "new_badges": news,
        "together": {"week": week, "total": sum(x["decisions"] for x in week)} if persons >= 2 else None,
        "constants": {"active_day": ACTIVE_DAY, "week_min_days": WEEK_MIN_DAYS, "round": ROUND, "daily_goal_default": DAILY_GOAL_DEFAULT},
    }


def room_states(ctx: Ctx, c) -> dict[str, str]:
    return {r["id"]: r["state"] for r in rooms(ctx, c, with_details=False)}


def new_block(store: Store, ctx: Ctx, user: str, before: dict[str, str] | None, celebrate: bool = True) -> dict:
    """Kleiner Block für die POST-Antworten: neue Abzeichen, fertige Räume, Heute-Zahl."""
    with store.db() as c:
        room_list = rooms(ctx, c, with_details=False)
        gs = GameState(ctx, c, user, room_list=room_list)
        news = check_badges(store, gs) if celebrate else []
        finished = []
        if celebrate and before is not None:
            for r in room_list:
                if r["state"] == "done" and before.get(r["id"]) != "done":
                    with_n = dict(r)
                    finished.append(with_n)
        if finished:
            # Zahlen für die Feier (Aufteilung der Aktionen im Raum)
            for r in finished:
                wi = ctx.info.root_index(r["root"])
                d = store.dir_by_path(c, ctx.info, wi, r["path"])
                if d is not None:
                    t = ctx.tally(c, d, None)
                    r.update(_room_numbers(t))
                    r["actions"] = {k: t[2 * i + 1] for k, i in ACT_I.items()}
        return {
            "badges": news,
            "rooms_finished": finished,
            "today": gs.today_numbers()["decisions"],
            "rooms": {"done": gs.rooms_done, "total": len(room_list)},
            "total_share": round(gs.fs["decided_bytes"] / gs.fs["bytes"], 4) if gs.fs["bytes"] else 0,
        }


def scope_open(ctx: Ctx, c, item_type: str, wi: int, path: str) -> tuple[int, int, int | None]:
    """Offene (Dateien, Bytes) im Wirkungsbereich einer Entscheidung + mmin."""
    w = ctx.info.root_id(wi)
    st = ctx.store
    if item_type == "folder":
        d = st.dir_by_path(c, ctx.info, wi, path)
        if d is None:
            return 0, 0, None
        t = ctx.tally(c, d, ctx.folder_rule(w, split_path(path)[0]) if path else None)
        return t[ON], t[OB], d[D_MMIN]
    dpath = path if item_type == "pile" else split_path(path)[0]
    d = st.dir_by_path(c, ctx.info, wi, dpath)
    if d is None:
        return 0, 0, None
    t = ctx.tally(c, d, ctx.folder_rule(w, split_path(dpath)[0]) if dpath else None)
    return t[ON], t[OB], None


def counts(old_action: str | None, new_action: str | None) -> int:
    """Zählt eine Entscheidung? Nur neu wirksam, kein Umentscheiden."""
    return 1 if new_action in EFFECTIVE and old_action not in EFFECTIVE else 0


__all__ = [
    "journal", "mark_undone", "rooms", "room_states", "game_state", "new_block", "scope_open",
    "counts", "day_of", "berlin_offset", "streak", "BADGES", "CARD_ACTIONS", "room_of",
]

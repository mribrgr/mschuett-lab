"""Händler-Sync: die Stückzahl jedes offenen BrickLink-Shops — im eigenen Land so oft es geht,
überall sonst mindestens stündlich.

Quelle ist BrickLinks Shopverzeichnis — eine Seite je Land (`browseStores.asp`) mit jedem offenen
Shop und seiner Stückzahl, dazu einmal am Tag die Länderliste (`browse.asp`). Kein API-Key, keine
Shopseiten (die stehen hinter einer Bot-Prüfung, und die umgehen wir nicht). Kein Tagesbudget mehr:
das Volumen klärt Mauritius selbst mit dem BrickLink-Support (2026-12-04); gezählt wird weiter.

Abgerufen wird NICHT von hier: dieser Dienst spricht von netcup aus mit der Store API, und
BrickLinks Schutz würde beides über dieselbe IP zusammenwerfen. Ein schlanker Abrufer auf dem NAS
(homelab nas-bricklink, eigene IP) fragt `GET /api/sellers/next`, holt genau diese Seite und
reicht die Antwort unverändert (gzip) über `POST /api/sellers/ingest` zurück. Alles Denken —
was wann fällig ist, Takt, Rückzug bei Bot-Prüfung, Auswerten — passiert hier.

Gespeichert werden Änderungen: je Shop, wann (Fenster t0 → t1 zwischen zwei Abrufen) sich seine
Stückzahl von → nach geändert hat. Zuerst in SQLite (Puffer), stündlich als Parquet in den Lake
(`sellers/changes`). Daraus ordnet tools.py rekonstruierte Bestellungen des Ledgers Shops zu.
"""

from __future__ import annotations

import functools
import gzip
import html
import logging
import re
import threading
import time
import zlib
from datetime import datetime, timezone
from typing import Any
from urllib.parse import unquote

from .context import Context

log = logging.getLogger("bricklink-data.sellers")

BROWSE = "/browse.asp"
COUNTRY = "/browseStores.asp?countryID={c}&groupState=Y"
DATASET = "sellers/changes"
COLUMNS = {
    "country": "VARCHAR",
    "username": "VARCHAR",
    "name": "VARCHAR",
    "t0": "TIMESTAMP",
    "t1": "TIMESTAMP",
    "qty_before": "BIGINT",
    "qty_after": "BIGINT",
}
# Antwortkopf + Anfrage, grob: zählt mit, damit das Budget den echten Netzverkehr abbildet.
OVERHEAD = 1500

_COUNTRY_RX = re.compile(
    r"browseStores\.asp\?countryID=([A-Z]{2})[^'\"]*['\"]\s*>\s*<img[^>]*alt=['\"]([^'\"]*)['\"][^>]*>[^<]*</a>\s*</td>\s*"
    r"<td[^>]*>\s*<span>([\d,.]+)</span>",
    re.I,
)
_STORE_RX = re.compile(r"""store\.asp\?p=([^'"&>]+)['"]\s*>(.*?)</A>\s*-\s*([\d,.]+)""", re.S | re.I)
_OPEN_RX = re.compile(r"<B>([\d,.]+)</B>\s*Open Stores?", re.I)
_TAG_RX = re.compile(r"<[^>]+>")


def _n(text: str) -> int:
    return int(re.sub(r"[^\d]", "", text) or 0)


def parse_countries(text: str) -> dict[str, dict[str, Any]]:
    """browse.asp → {Ländercode: {"name", "stores"}}."""
    return {code: {"name": html.unescape(name), "stores": _n(n)} for code, name, n in _COUNTRY_RX.findall(text)}


def parse_country(text: str) -> tuple[int | None, list[tuple[str, str, int]]]:
    """browseStores.asp → (angegebene Zahl offener Shops, [(Benutzername, Shopname, Stückzahl)])."""
    m = _OPEN_RX.search(text)
    stores: dict[str, tuple[str, str, int]] = {}
    for user, name, qty in _STORE_RX.findall(text):
        user = unquote(html.unescape(user)).strip()
        stores[user] = (user, html.unescape(_TAG_RX.sub("", name)).strip(), _n(qty))
    return (_n(m.group(1)) if m else None), list(stores.values())


def verdict(status: int, text: str) -> str | None:
    """None = Inhalt. "bot" = BrickLinks Bot-Prüfung (405, Human Verification, AWS-WAF-Seite): der Takt
    dieses Ausgangs war zu schnell. "other" = Umleitung oder Fehler (302, 5xx …): kein Ratenlimit —
    am 03. und 04.12. kam um ~06:50 UTC auf allen IPs zugleich ein 302 —, also kurz warten, Takt bleibt."""
    if status == 405 or "Human Verification" in text or "awsWafCookieDomainList" in text:
        return "bot"
    return None if status == 200 else "other"


def challenged(status: int, text: str) -> bool:
    return verdict(status, text) is not None


def _text(body: bytes) -> str:
    if body[:2] == b"\x1f\x8b":
        body = gzip.decompress(body)
    else:
        try:
            body = zlib.decompress(body)
        except zlib.error:
            pass
    return body.decode("utf-8", errors="replace")


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).date().isoformat()


def traffic(ctx: Context, ts: float | None = None) -> dict[str, int]:
    return (ctx.state.get("sellers:traffic") or {}).get(_day(ts or time.time()), {"bytes": 0, "requests": 0})


def _add_traffic(ctx: Context, ts: float, wire: int) -> dict[str, int]:
    all_days = ctx.state.get("sellers:traffic") or {}
    t = all_days.get(_day(ts), {"bytes": 0, "requests": 0})
    t = {"bytes": t["bytes"] + wire + OVERHEAD, "requests": t["requests"] + 1}
    all_days[_day(ts)] = t
    # Verlauf für die System-Seite; ältere Tage stehen in den Läufen nicht mehr, hier 60 Tage.
    ctx.state.set("sellers:traffic", dict(sorted(all_days.items())[-60:]))
    return t


AGENT = "nas"
LEASE = 300  # so lange gehört eine ausgegebene Seite dem Abrufer, der sie bekam


# Der Server beantwortet Anfragen parallel (ThreadingHTTPServer). Zwei Abrufer, die im selben
# Augenblick fragen oder abliefern, liefen sonst gegen denselben Zustand: beide bekamen DE, und am
# 2026-12-03 00:13 UTC schrieben beide den Puffer in den Lake (1013 Änderungen doppelt).
_LOCK = threading.RLock()


def _serial(fn):
    @functools.wraps(fn)
    def run(*args, **kwargs):
        with _LOCK:
            return fn(*args, **kwargs)
    return run


def _key(name: str, agent: str) -> str:
    """Zustand je Ausgang (eigene IP: eigene Bot-Prüfung, eigener Takt). Der erste Abrufer behält
    die Schlüssel von vor der Aufteilung."""
    return f"sellers:{name}" if agent == AGENT else f"sellers:{name}:{agent}"


def heartbeat(ctx: Context, agent: str, version: str | None) -> None:
    agents = ctx.state.get("sellers:agents") or {}
    agents[agent] = {"at": time.time(), "version": version}
    ctx.state.set("sellers:agents", agents)


def _live_agents(ctx: Context, now: float) -> list[str]:
    """Abrufer, auf die sich der Takt verteilt: in den letzten 10 min gemeldet, nicht im Rückzug und in
    den letzten 10 min nicht ohne Verbindung (ein Ausgang, dessen Tunnel nicht steht — etwa das Lab nach
    einer Spot-Verdrängung —, zählt nicht als Kapazität)."""
    alive = sorted(a for a, v in (ctx.state.get("sellers:agents") or {}).items() if now - v.get("at", 0) < 600)
    offline = ctx.state.get("sellers:offline") or {}
    good = [a for a in alive if now - offline.get(a, 0) > 600 and (ctx.state.get(_key("pause", a)) or {}).get("until", 0) <= now]
    return good or alive or [AGENT]


@_serial
def next_path(ctx: Context, now: float | None = None, agent: str = AGENT) -> dict[str, Any]:
    """Was der Abrufer als Nächstes holen soll — oder wie lange er warten soll und warum.

    Takt: gelernt je Ausgang (`_pace`), Ziel je Land aus `intervals` — das eigene Land (shop_country)
    vor allen anderen: dort laufen die eigenen Bestellungen, jedes kürzere Fenster macht die Zuordnung
    eindeutiger.

    Mehrere Abrufer (je eigene IP: NAS direkt, über den Router bei Max, über das Agent-Lab) teilen sich
    die Länder: wer fragt, bekommt das fälligste noch nicht vergebene. Takt und Rückzug gelten je Abrufer."""
    s = ctx.settings
    now = now or time.time()
    interval = s.sellers_rest_minutes * 60
    countries = ctx.state.get("sellers:countries") or {}
    active = [c for c, v in countries.items() if v.get("stores")]
    base = {"pace": round(_pace(ctx, agent=agent, now=now)["seconds"], 1), "host": "https://www.bricklink.com"}
    if not s.sellers_enabled:
        return {**base, "path": None, "wait": interval, "reason": "aus"}
    pause = ctx.state.get(_key("pause", agent)) or {}
    if pause.get("until", 0) > now:
        return {**base, "path": None, "wait": round(pause["until"] - now),
                "reason": f"Rückzug bis {datetime.fromtimestamp(pause['until'], timezone.utc):%H:%M} UTC: {pause.get('reason')}"}
    last = ctx.state.get("sellers:last") or {}
    lease = {k: v for k, v in (ctx.state.get("sellers:lease") or {}).items() if v[1] > now and v[0] != agent}
    targets = intervals(ctx, now)
    # Länderliste einmal am Tag (und vor allem anderen).
    if (now - (ctx.state.get("sellers:browse_at") or 0) > 86400 or not countries) and BROWSE not in lease:
        path = BROWSE
    else:
        free = [c for c in active if COUNTRY.format(c=c) not in lease]
        # Am meisten überfällig im Verhältnis zu seinem Ziel-Takt zuerst; das eigene Land vor allen.
        ratio = sorted(((now - last.get(c, 0)) / targets.get(c, interval), c) for c in free)
        if not ratio or ratio[-1][0] < 1:
            wait = min((last.get(c, 0) + targets.get(c, interval) - now for c in free), default=60)
            return {**base, "path": None, "wait": max(5, round(wait)), "reason": "nichts fällig"}
        home = s.shop_country
        free_home = home in free and now - last.get(home, 0) >= targets.get(home, interval)
        path = COUNTRY.format(c=home if free_home else ratio[-1][1])
    leases = {k: v for k, v in (ctx.state.get("sellers:lease") or {}).items() if v[1] > now}
    leases[path] = [agent, now + LEASE]
    ctx.state.set("sellers:lease", leases)
    return {**base, "path": path, "wait": 0, "reason": "fällig"}


SAFETY = 1.5  # „eine Stufe drüber“: Abstand = Abstand der letzten Prüfung × 1,5
# Die Grenzen 73,6 s und 110,5 s kamen von je einem HTTP 302 um ~06:50 UTC (03. und 04.12., auf beiden
# IPs binnen Sekunden — ein Ereignis bei BrickLink, kein Ratenlimit). Letzte echte Bot-Prüfung (405):
# bei 49,1 s Abstand; bei 73,6 s liefen beide IPs danach 13,6 h ohne Prüfung. Einmal darauf zurück.
LIMIT_FIX = ("2026-12-04", 49.1)


def intervals(ctx: Context, now: float | None = None) -> dict[str, float]:
    """Ziel-Takt je Land (Sekunden). Kapazität = Summe über die liefernden Abrufer (3600 / Abstand),
    mit 10 % Luft. Verteilt wird nach Vorrang (Mauritius, 2026-12-04: zuerst Deutschland, der Rest der
    Welt reicht stündlich):
      1. das eigene Land bis zum Grundtakt `sellers_interval_minutes`;
      2. die übrigen Länder bis `sellers_rest_minutes` — reicht es nicht, nach √(Shops): große Märkte
         oft, Länder mit einem Shop selten;
      3. alles, was dann noch übrig ist, wieder ins eigene Land (nie öfter als `sellers_home_min_seconds`)."""
    s = ctx.settings
    now = now or time.time()
    countries = {c: v["stores"] for c, v in (ctx.state.get("sellers:countries") or {}).items() if v.get("stores")}
    if not countries:
        return {}
    cap = 0.9 * sum(3600.0 / _pace(ctx, agent=a, now=now)["seconds"] for a in _live_agents(ctx, now))  # Abrufe je Stunde
    rest_most = 60.0 / s.sellers_rest_minutes
    rate: dict[str, float] = {}
    home = s.shop_country
    if home in countries:
        rate[home] = min(60.0 / s.sellers_interval_minutes, cap)
        cap -= rate[home]
    rest = {c: n ** 0.5 for c, n in countries.items() if c != home}
    while rest and cap > 1e-9:  # Wasserstand: wer den Ziel-Takt erreicht, gibt den Überschuss weiter
        total = sum(rest.values())
        share = {c: cap * w / total for c, w in rest.items()}
        capped = {c for c, r in share.items() if r >= rest_most}
        if not capped:
            rate.update(share)
            cap = 0.0
            break
        for c in capped:
            rate[c] = rest_most
            cap -= rest_most
            del rest[c]
    if home in countries and cap > 1e-9:
        rate[home] = min(3600.0 / s.sellers_home_min_seconds, rate[home] + cap)
    out = {}
    for c in countries:
        r = rate.get(c)
        if not r:
            out[c] = 86400.0
        else:
            out[c] = 3600.0 / r if c == home else max(s.sellers_rest_minutes * 60.0, 3600.0 / r)
    return out


def _fixed(p: dict[str, Any]) -> dict[str, Any]:
    """Gespeicherten Takt eines Ausgangs auf den heutigen Stand bringen (alte Felder, LIMIT_FIX)."""
    if "limit" not in p:  # Stand von vor der Grenze: ein erhöhter Abstand kam von einer Prüfung
        p = {**p, "limit": p["seconds"] / SAFETY if p["seconds"] > 25.0 else 0.0}
    if p.get("fix") != LIMIT_FIX[0]:
        if p["limit"] > LIMIT_FIX[1]:
            p = {**p, "limit": LIMIT_FIX[1], "seconds": LIMIT_FIX[1] * SAFETY, "ok": 0}
        p = {**p, "fix": LIMIT_FIX[0]}
    return p


def _state_pace(ctx: Context, agent: str) -> dict[str, Any]:
    key = _key("pace", agent)
    raw = ctx.state.get(key)
    if raw is None:
        # Neuer Ausgang: mit der höchsten Grenze anfangen, die ein anderer Ausgang gelernt hat — nicht
        # bei 25 s antesten (BrickLinks Prüfung kam bisher unter ~50 s, auf jeder IP gleich).
        known = [_fixed(v)["limit"] for a in (ctx.state.get("sellers:agents") or {})
                 if a != agent and (v := ctx.state.get(_key("pace", a)))]
        limit = max(known, default=0.0)
        p = {"seconds": limit * SAFETY if limit else 25.0, "ok": 0, "limit": limit, "fix": LIMIT_FIX[0]}
    else:
        p = _fixed(raw)
        if p == raw:
            return p
    ctx.state.set(key, p)
    return p


def _pace(ctx: Context, event: str | None = None, agent: str = AGENT, now: float | None = None) -> dict[str, Any]:
    """Abstand zwischen zwei Abrufen EINES Abrufers (eigene IP), gelernt ohne die Grenze immer
    wieder anzutesten:
      • nie unter `sellers_pace_seconds` (Vorgabe 60 s — ohne gelernte Grenze nicht tiefer);
      • Bot-Prüfung bei Abstand a → Grenze = max(Grenze, a); neuer Abstand = Grenze × 1,5 (≤ 15 min);
      • je 60 saubere Abrufe in Folge → ×0,9, aber nie unter Grenze × 1,5.
    Nur echte Bot-Prüfungen zählen (`verdict` "bot"), Umleitungen und Serverfehler nicht. Die Grenze
    steigt nur; zurücksetzen hieße bewusst neu antesten."""
    s = ctx.settings
    floor = s.sellers_pace_seconds
    p = _state_pace(ctx, agent)
    current = max(floor, p["seconds"])
    if event == "challenge":
        limit = max(p["limit"], current)
        p = {**p, "seconds": min(s.sellers_interval_minutes * 60.0, limit * SAFETY), "ok": 0, "limit": limit}
    elif event == "ok":
        p = {**p, "ok": p.get("ok", 0) + 1}
        if p["ok"] >= 60:
            p = {**p, "seconds": max(floor, p["limit"] * SAFETY, p["seconds"] * 0.9), "ok": 0}
    if event:
        if event in ("challenge", "ok"):
            ctx.state.set(_key("pace", agent), p)
        _hourly(ctx, agent, event, max(floor, p["seconds"]), p["limit"], now)
    return {**p, "seconds": max(floor, p["seconds"]), "floor": round(floor, 1), "limit": round(p["limit"], 1)}


def _hourly(ctx: Context, agent: str, event: str, pace: float, limit: float, now: float | None) -> None:
    """Stundenbilanz je Abrufer (Abrufe, Prüfungen, Abstand, Grenze) — Grundlage, um einen
    sicheren festen Abstand zu finden. 30 Tage."""
    hour = datetime.fromtimestamp(now or time.time(), timezone.utc).strftime("%Y-%m-%dT%H")
    h = ctx.state.get("sellers:hourly") or {}
    a = h.setdefault(hour, {}).setdefault(agent, {"ok": 0, "challenge": 0, "offline": 0})
    a[event] = a.get(event, 0) + 1
    a["pace"], a["limit"] = round(pace, 1), round(limit, 1)
    ctx.state.set("sellers:hourly", dict(sorted(h.items())[-720:]))


def _pause(ctx: Context, now: float, reason: str, agent: str = AGENT, first: float = 1800, most: float = 86400) -> float:
    """Exponentieller Rückzug je Abrufer: nach einer Bot-Prüfung 30 min, 1 h, 2 h … höchstens 24 h; nach
    Umleitung/Fehler 10 min, 20 min … höchstens 2 h. Ein erfolgreicher Abruf setzt zurück."""
    p = ctx.state.get(_key("pause", agent)) or {}
    streak = int(p.get("streak", 0)) + 1
    until = now + min(most, first * 2 ** (streak - 1))
    ctx.state.set(_key("pause", agent), {"until": until, "streak": streak, "reason": reason, "at": now})
    log.warning("Händler-Sync (%s) zieht sich zurück bis %s: %s", agent, datetime.fromtimestamp(until, timezone.utc).isoformat(), reason)
    return until


@_serial
def ingest(ctx: Context, path: str, at: float, status: int, wire: int, body: bytes, agent: str = AGENT,
           location: str | None = None) -> dict[str, Any]:
    """Eine vom Abrufer geholte Seite übernehmen. Rückgabe: weitermachen oder anhalten."""
    now = time.time()
    t = _add_traffic(ctx, at, wire)
    leases = ctx.state.get("sellers:lease") or {}
    if leases.pop(path, None) is not None:
        ctx.state.set("sellers:lease", leases)
    text = _text(body) if body else ""
    offline = ctx.state.get("sellers:offline") or {}
    if status == 0:
        ctx.state.set("sellers:offline", {**offline, agent: now})
        # Keine Verbindung (Tunnel startet noch, Netz weg) ist keine Antwort von BrickLink: kein
        # Rückzug, kein langsamerer Takt — in einer Minute derselbe Versuch.
        _pace(ctx, "offline", agent, now)
        ctx.state.set(_key("pause", agent), {**(ctx.state.get(_key("pause", agent)) or {}), "until": now + 60,
                                             "reason": "keine Verbindung", "at": now})
        return {"ok": False, "stop": True, "pause_until": now + 60}
    if agent in offline:
        ctx.state.set("sellers:offline", {a: v for a, v in offline.items() if a != agent})
    kind = verdict(status, text)
    if kind:
        reason = f"HTTP {status}" + (f" → {location[:120]}" if location else "") + (" Bot-Prüfung" if kind == "bot" else "")
        if kind == "bot":
            p = _pace(ctx, "challenge", agent, now)
            until = _pause(ctx, now, reason, agent)
        else:
            p = _pace(ctx, "other", agent, now)
            until = _pause(ctx, now, reason, agent, first=600, most=7200)
        # kind/reason/pace/limit: der Abrufer meldet eine Bot-Prüfung per ntfy (homelab nas-bricklink).
        return {"ok": False, "stop": True, "pause_until": until, "kind": kind, "reason": reason,
                "pace": round(p["seconds"], 1), "limit": round(p["limit"], 1)}
    sizes = ctx.state.get("sellers:sizes") or {}
    sizes[path] = wire
    ctx.state.set("sellers:sizes", sizes)
    if (ctx.state.get(_key("pause", agent)) or {}).get("streak"):
        ctx.state.set(_key("pause", agent), {})
    _pace(ctx, "ok", agent, now)
    if path == BROWSE:
        countries = parse_countries(text)
        if not countries:
            _pause(ctx, now, "Länderliste leer (Seitenaufbau geändert?)")
            return {"ok": False, "stop": True}
        ctx.state.set("sellers:countries", countries)
        ctx.state.set("sellers:browse_at", at)
        return {"ok": True, "stop": False, "countries": len(countries), "traffic": t}
    m = re.match(r"/browseStores\.asp\?countryID=([A-Z]{2})", path)
    if not m:
        return {"ok": False, "stop": False, "error": "unbekannte Seite"}
    country = m.group(1)
    expected, stores = parse_country(text)
    # Unvollständige Seite (abgebrochen, Aufbau geändert): lieber kein Vergleich als falsche Verkäufe.
    if expected is None or abs(len(stores) - expected) > 0.005 * expected:
        last = ctx.state.get("sellers:last") or {}
        last[country] = at  # nicht sofort erneut holen
        ctx.state.set("sellers:last", last)
        ctx.state.set("sellers:problem", {"at": at, "country": country, "expected": expected, "parsed": len(stores)})
        return {"ok": False, "stop": False, "error": f"{country}: {len(stores)} von {expected} Shops gelesen"}
    before = ctx.state.seller_qty(country)
    changes = []
    for user, name, qty in stores:
        old = before.get(user)
        if old is None or old[1] != qty:
            changes.append((country, user, name, old[2] if old else None, at, old[1] if old else None, qty))
    gone = {u for u, (_n, q, _a) in before.items() if q is not None} - {u for u, _n, _q in stores}
    changes += [(country, u, before[u][0], before[u][2], at, before[u][1], None) for u in gone]
    first = not before  # erster Abruf des Landes: Ausgangsstand, keine Änderung
    ctx.state.seller_update(country, at, stores, [] if first else changes)
    last = ctx.state.get("sellers:last") or {}
    if last.get(country):
        # Tatsächlicher Abstand je Land (für die System-Seite: hält das 15-Minuten-Raster?).
        gaps = ctx.state.get("sellers:gaps") or {}
        gaps[country] = round(at - last[country])
        ctx.state.set("sellers:gaps", gaps)
    last[country] = at
    ctx.state.set("sellers:last", last)
    flushed = flush(ctx)
    return {"ok": True, "stop": False, "country": country, "stores": len(stores), "changes": 0 if first else len(changes),
            "flushed": flushed, "traffic": t}


@_serial
def flush(ctx: Context, force: bool = False) -> int:
    """Puffer → Lake, sobald die älteste Änderung eine Stunde alt ist (≈ 24 Dateien am Tag)."""
    rows = ctx.state.seller_changes()
    if not rows or (not force and time.time() - rows[0][4] < 3600):
        return 0
    upto = rows[-1][4]
    day = _day(upto)

    def ts(v: float | None) -> str | None:
        return datetime.fromtimestamp(v, timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f") if v else None

    ctx.lake.write(DATASET, day, COLUMNS, [(c, u, n, ts(t0), ts(t1), b, a) for c, u, n, t0, t1, b, a in rows],
                   part=f"changes-{time.time_ns()}")
    ctx.state.seller_changes_clear(upto)
    ctx.state.set("sellers:version", (ctx.state.get("sellers:version") or 0) + 1)
    return len(rows)


def status(ctx: Context) -> dict[str, Any]:
    now = time.time()
    last = ctx.state.get("sellers:last") or {}
    countries = ctx.state.get("sellers:countries") or {}
    s = ctx.settings
    live = _live_agents(ctx, now)
    return {
        "enabled": s.sellers_enabled,
        "countries": len(countries),
        "stores_listed": sum(v.get("stores", 0) for v in countries.values()),
        **ctx.state.seller_counts(),
        "last_fetch": max(last.values(), default=None),
        "oldest_country_age_min": round((now - min(last.values())) / 60, 1) if last else None,
        "traffic_today": traffic(ctx, now),
        "traffic_history": ctx.state.get("sellers:traffic") or {},
        "interval_minutes": s.sellers_interval_minutes,
        "rest_minutes": s.sellers_rest_minutes,
        "problem": ctx.state.get("sellers:problem"),
        "agents": {
            a: {**v, **{k: w for k, w in _pace(ctx, agent=a, now=now).items() if k in ("limit", "floor")},
                "pace": _pace(ctx, agent=a, now=now)["seconds"], "live": a in live,
                "offline_at": (ctx.state.get("sellers:offline") or {}).get(a),
                "pause": ctx.state.get(_key("pause", a)) or {}}
            for a, v in sorted((ctx.state.get("sellers:agents") or {}).items())
        },
        "cadence": _cadence(ctx),
        "plan": _plan_summary(ctx),
        "hourly": dict(sorted((ctx.state.get("sellers:hourly") or {}).items())[-48:]),
    }


def _plan_summary(ctx: Context) -> dict[str, Any]:
    t = intervals(ctx)
    if not t:
        return {}
    s = ctx.settings
    home = s.shop_country
    rest = sorted(v for c, v in t.items() if c != home)
    return {"home_s": round(t[home]) if home in t else None, "home_min": round(t.get(home, 0) / 60, 1),
            "median_min": round(rest[len(rest) // 2] / 60, 1) if rest else None, "max_min": round(rest[-1] / 60, 1) if rest else None,
            "at_target": sum(1 for v in rest if v <= s.sellers_rest_minutes * 60 + 1), "countries": len(rest)}


def _cadence(ctx: Context) -> dict[str, Any]:
    """Abstand der letzten beiden Abrufe je Land, in Minuten: eigenes Land, Median, langsamstes."""
    gaps = ctx.state.get("sellers:gaps") or {}
    if not gaps:
        return {}
    vals = sorted(gaps.values())
    home = ctx.settings.shop_country
    return {"home": round(gaps[home] / 60, 1) if home in gaps else None, "home_s": gaps.get(home), "median": round(vals[len(vals) // 2] / 60, 1),
            "max": round(vals[-1] / 60, 1), "countries": len(vals)}

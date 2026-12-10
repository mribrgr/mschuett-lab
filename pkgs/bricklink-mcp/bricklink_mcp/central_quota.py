"""Zentrales BrickLink-Kontingent (bricklink-data) — ein Zähler für beide Dienste.

BrickLink erlaubt 5000 Store-API-Calls pro Key und BrickLink-Tag (Wechsel 06:00 UTC =
Mitternacht US Central). bricklink-data führt den Zähler; der MCP fragt VOR jedem Call
`POST /api/quota/acquire?store=&n=&class=interactive` (200 = ja, 429 = nein). Für den MCP
sind 300 Calls/Tag reserviert, die Hintergrundjobs dort halten sie frei.

Ist bricklink-data nicht erreichbar, gilt ein lokales Notbudget (Standard 100/BrickLink-Tag),
damit Versandmarkierungen nie an einem Ausfall hängen. Das Notbudget zählt nach demselben
BrickLink-Tag — sonst fiele es über zwei UTC-Tage doppelt an.

Abgeschaltet (BRICKLINK_QUOTA_URL leer) bleibt alles wie vorher: lokaler Zähler in state.db.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from .state import Quota, State

log = logging.getLogger("bricklink-mcp.quota")


class CentralQuota:
    def __init__(self, url: str, state: State, emergency_budget: int = 100, timeout: float = 2.0) -> None:
        self._url = (url or "").rstrip("/")
        self._state = state
        self._emergency = emergency_budget
        self._timeout = timeout

    @property
    def enabled(self) -> bool:
        return bool(self._url)

    def acquire(self, store: str, n: int = 1) -> None:
        """Wirft Quota, wenn das Kontingent erschöpft ist. Bucht lokal immer mit (Anzeige, Notbremse)."""
        if not self._url:
            self._state.spend(store, n)
            return
        query = urllib.parse.urlencode({"store": store, "n": n, "class": "interactive"})
        req = urllib.request.Request(f"{self._url}?{query}", data=b"", method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                detail = ""
                try:
                    detail = json.loads(exc.read() or b"{}").get("detail", "")
                except ValueError:
                    pass
                raise Quota(
                    f"BrickLink-Tageskontingent für {store!r} erschöpft (zentral, bricklink-data)"
                    + (f": {detail}" if detail else "") + ". Morgen nach 07:00 Uhr wieder."
                ) from exc
            log.warning("Kontingent-Dienst antwortet %s — lokales Notbudget", exc.code)
            self._state.spend_emergency(store, n, self._emergency)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            log.warning("Kontingent-Dienst nicht erreichbar (%s) — lokales Notbudget", exc)
            self._state.spend_emergency(store, n, self._emergency)
        # Lokal mitbuchen: api_quota zeigt den eigenen Verbrauch, BRICKLINK_DAILY_BUDGET ist
        # dann nur noch Notbremse gegen einen Fehler im eigenen Code.
        self._state.spend(store, n)

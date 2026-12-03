"""Live-Check der Zugänge: Web-Token (Session + Konto) und Store API (ein Preis-Guide-Call).

Für „warum ist der Tageslauf rot" und als Rauchtest nach einem Deploy. Kostet einen
API-Call pro Shop und schreibt nichts in den Lake.
"""

from __future__ import annotations

from typing import Any

from bricklink_mcp.store import StoreApi
from bricklink_mcp.web import WebSession

from .context import Context
from .priceguide import _Budget, _store_block

# Brick 2 x 4 in Schwarz: gibt es immer, verkauft sich immer.
SAMPLE = ("PART", "3001", 11)


def run(ctx: Context) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for store in ctx.settings.bl.stores:
        entry: dict[str, Any] = {}
        if not store.has_web:
            entry["web"] = "kein Web-Token hinterlegt"
        else:
            try:
                web = WebSession(ctx.settings.bl, client_token=store.web_token, context=f"Shop {store.label}")
                account, _uid = web.account()
                entry["web"] = "ok" if account.casefold() == store.username.casefold() else f"FALSCHES Konto: {account}"
            except Exception as exc:  # noqa: BLE001 - der Befund ist die Meldung
                entry["web"] = f"{type(exc).__name__}: {exc}"[:300]
        if not store.usable:
            entry["api"] = "keine API-Credentials"
        else:
            try:
                data = StoreApi(ctx.settings.bl, _Budget(ctx), store).price_guide(
                    *SAMPLE, "sold", "N", currency_code=ctx.settings.currency
                )
                block = _store_block(data or {})
                entry["api"] = "ok"
                entry["sample"] = {
                    "item": "/".join(map(str, SAMPLE)),
                    "sold_lots": block["lots"],
                    "sold_units": block["units"],
                    "qty_avg": block["qty_avg"],
                    "months": len(block["monthly"]),
                    "fields": sorted((data or {}).keys()),
                }
            except Exception as exc:  # noqa: BLE001
                entry["api"] = f"{type(exc).__name__}: {exc}"[:300]
        out[store.slug] = entry
    return out

"""Einstellungen aus der Umgebung. Shops und Web-Token kommen aus bricklink_mcp.Config
(dieselben BRICKLINK_STORE_*-Variablen), damit es nur eine Quelle dafür gibt."""

from __future__ import annotations

import os
from dataclasses import dataclass

from bricklink_mcp.config import Config

# Reihenfolge = Spaltenreihenfolge im Preis-Guide-Snapshot.
BLOCKS = ("inv_new", "inv_used", "ord_new", "ord_used")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _int(name: str, default: int) -> int:
    raw = _env(name)
    return int(raw) if raw else default


def _float(name: str, default: float) -> float:
    raw = _env(name)
    return float(raw) if raw else default


@dataclass(frozen=True)
class Settings:
    bl: Config
    data_dir: str
    host: str
    port: int
    # Tageslauf ab dieser UTC-Stunde. 7 = nach BrickLinks Kontingent-Reset (Mitternacht
    # US Central), damit der Lauf das frische Tagesbudget bekommt.
    run_hour_utc: int
    # Store-API-Requests pro Shop und Tag für DIESEN Dienst. Das harte Limit (5000) teilt er
    # sich mit bricklink-mcp, die Aufteilung steht in modules/_bricklink.nix.
    api_budget: int
    # Gesamtdeckel je Shop und BrickLink-Tag über ALLE Verbraucher, die über acquire buchen
    # (dieser Dienst + interaktive MCP-Calls). Von 5000 bleibt das Notbudget des MCP ab, das er
    # ohne acquire verbraucht, wenn dieser Dienst nicht erreichbar ist.
    api_cap: int
    # So viele Calls halten die Hintergrund-Jobs je Shop und Tag für interaktive Calls frei.
    interactive_reserve: int
    # Blöcke, die die Store-API-Rotation für den Katalog AUSSERHALB des eigenen Sortiments
    # holt (je Block ein Request).
    api_blocks: tuple[str, ...]
    # Eigenes Sortiment frühestens nach so vielen Tagen erneut (vier Blöcke je Item-Farbe).
    own_refresh_days: int
    currency: str
    # EIGENE Affiliate-Keys (von BrickLink ausgestellt). Leer = Batch-Weg aus, Store-API-Rotation.
    # Mehrere möglich (komma-/semikolongetrennt): jeder hat eigenes Tageslimit, rotiert.
    affiliate_keys: tuple[str, ...]
    affiliate_base: str
    affiliate_batch: int
    # Obergrenze für den JSON-Body eines Requests; BrickLinks nginx lehnt ab 1 MiB mit 413 ab.
    affiliate_max_body: int
    # Max. price_guide_batch-Requests PRO Key in jedem gleitenden 24-h-Fenster. 0 = kein Deckel.
    affiliate_daily_requests: int
    affiliate_pause: float
    # Entdeckung aller Farbkombinationen (discover.py).
    discover_interval_days: int
    discover_reserve: int
    discover_max_requests: int
    discover_flush_requests: int
    # Entdeckte Kombinationen bleiben so lange im Tages-Universum, wie sie zuletzt aktiv waren.
    combo_keep_days: int
    # Verkaufs-Ledger (sales.py) über die Store API.
    sales_refresh_share: float
    sales_refresh_min_days: int
    sales_max_age_days: int
    sales_market_top: int
    sales_reserve: int
    # Reihenfolge der Erstabrufe innerhalb eines Rangs: revenue | units | sales (sales.targets).
    sales_order: str
    # Nachlauf (UTC-Stunde, < 6 = vor BrickLinks Tageswechsel um 06:00 UTC): verbraucht, was vom
    # Tag übrig ist, auch die ungenutzte interaktive Reserve. -1 = aus.
    sales_leftover_hour_utc: int
    # So viele interaktive Calls je Key bleiben auch im Nachlauf bis 06:00 UTC frei.
    sales_leftover_keep: int
    # Nachlauf: so viele der im Shop-Land meistverkauften Ziele zuerst nachführen, wenn der
    # Händler-Sync läuft (frische Ledger-Zeilen für die Zuordnung von Bestellungen zu Shops).
    sales_hot_refresh: int
    sales_flush: int
    sales_flush_rows: int
    sales_keep_days: int
    api_pause: float
    catalog_pause: float
    raw_keep_days: int
    # Katalog-Tagesstände (für catalog_changes reicht der Vortag; Historie für Trends).
    catalog_keep_days: int
    # Tägliche konsistente Kopie von state.db (UTC-Stunde; vor Veleros 02:00-Lauf).
    state_backup_hour_utc: int
    # Aufbewahrung in Tagen, 0 = unbegrenzt. Vorgabe überall 0: Mauritius 2026-11-29 „erstmal
    # alles unendlich aufheben", Löschregeln später. (API-ToU: Inhalte nur „for reasonable
    # periods" speichern — bei der späteren Entscheidung mitbedenken.)
    priceguide_keep_days: int
    orders_start_year: int
    # Abgleich der eigenen Shops (Web-Exporte + offene Bestellungen per API) zwischen den
    # Tagesläufen, für die Lese-API des MCP. 0 = nur im Tageslauf.
    shop_sync_minutes: int
    # ROI-Prognose (roi.py). Land der eigenen Shops = Markt der Verkäufer dieses Landes.
    shop_country: str
    roi_window_days: int
    roi_backtest_days: int
    roi_closed_gap_days: int
    # BrickLink-Verkaufsgebühr: 3 % bis 500 USD je Bestellung, darüber 2 %/1 %
    # (bricklink.com/help.asp?helpID=38, Stand der Seite 2024-04-23, gelesen 2026-11-29).
    # Bei den üblichen Bestellgrößen (Median ~3 €) gilt praktisch 3 %.
    roi_sell_fee: float
    # Zahlungsanbieter (PayPal o.ä.) — noch nicht recherchiert, daher 0 bis gesetzt.
    roi_payment_fee: float
    # Marktfenster der Werkzeuge und der Preisquantile (Tage, je Ziel bis zu seinem letzten Abruf).
    market_days: int
    # Ab so vielen Verkäufen im Fenster gilt eine Preisverteilung als belastbar.
    price_min_sales: int
    # Nachkaufen „Geht bald aus“: euer Nachkauf-Vorlauf in Tagen (auf der Seite verstellbar). Die
    # übrigen Schwellen der Werkzeuge leiten sich aus den Daten ab (tools.py).
    reorder_days: int
    # Set-Inhalte (sets.py): Store-API-Calls je Tag im Hintergrund-Budget (einmalig ~14.500 Sets mit
    # Verkäufen, wertvollste zuerst — 500/Tag: die umsatzstärksten 2.000 in 4 Tagen); erneut nach N Tagen (0 = nie).
    sets_daily: int
    sets_refresh_days: int
    # Beziehungsgraph (relations.py): Co-Purchase-Graph aus dem Ledger. Fenster (Tage), größter Korb, der in
    # Paare zerlegt wird (größere zählen für die Abdeckung, nicht für Kanten), Nachbarn je Teil, Mindest-Support.
    relations_days: int
    relations_max_basket: int
    relations_topk: int
    relations_min_support: int
    # Händler-Sync (sellers.py): Shopverzeichnis aller Länder. Abgerufen wird vom NAS (andere IP
    # als die Store API), der sich mit diesem Token ausweist; ohne Token ist der Sync aus.
    seller_token: str
    sellers_enabled: bool
    # Vorrang hat das eigene Land (shop_country): mindestens alle `sellers_interval_minutes`, danach
    # die übrigen Länder bis `sellers_rest_minutes`, der Rest der Kapazität wieder ins eigene Land
    # (nie öfter als `sellers_home_min_seconds`). Kein Tagesbudget (seit 2026-12-04, Mauritius).
    sellers_interval_minutes: int
    sellers_rest_minutes: int
    sellers_home_min_seconds: float
    # Mindestabstand zwischen zwei Abrufen EINES Ausgangs (der Abrufer hält ihn ein); ohne gelernte
    # Grenze wird nicht darunter angetestet (BrickLinks Prüfung kam bei 33–49 s).
    sellers_pace_seconds: float
    # Offene Bestellungen zusätzlich per Store API über den Web-Export legen (Status live,
    # PURGED, Bestellungen außerhalb des Exports).
    shop_api_overlay: bool
    orders_refresh_days: int
    duckdb_memory: str

    @classmethod
    def from_env(cls) -> "Settings":
        blocks = tuple(
            b for b in (x.strip() for x in _env("BRICKLINK_DATA_API_BLOCKS", "ord_new,ord_used").split(","))
            if b in BLOCKS
        )
        return cls(
            bl=Config.from_env(),
            data_dir=_env("BRICKLINK_DATA_DIR", "/data"),
            host=_env("BRICKLINK_DATA_HOST", "0.0.0.0"),
            port=_int("BRICKLINK_DATA_PORT", 8090),
            run_hour_utc=_int("BRICKLINK_DATA_RUN_HOUR_UTC", 7),
            api_budget=_int("BRICKLINK_DATA_API_BUDGET", 2800),
            api_cap=_int("BRICKLINK_DATA_API_CAP", 4900),
            interactive_reserve=_int("BRICKLINK_DATA_INTERACTIVE_RESERVE", 300),
            api_blocks=blocks or ("ord_new", "ord_used"),
            own_refresh_days=_int("BRICKLINK_DATA_OWN_REFRESH_DAYS", 14),
            currency=_env("BRICKLINK_DATA_CURRENCY", "EUR"),
            affiliate_keys=tuple(
                k.strip() for k in _env("BRICKLINK_AFFILIATE_APIKEY").replace(";", ",").split(",") if k.strip()
            ),
            affiliate_base=_env(
                "BRICKLINK_AFFILIATE_BASE", "https://api.bricklink.com/api/affiliate/v1"
            ),
            # Höchstzahl Einträge je Request. BrickLink hat kein Zähl-Limit, nur die Body-Größe
            # (Mauritius, 2026-11-29: 22.309 Einträge = 1.048.524 B ok, ab 1 MiB 413) — die
            # Body-Grenze unten ist die eigentliche Schranke (~18.000 Einträge je Request).
            affiliate_batch=_int("BRICKLINK_DATA_AFFILIATE_BATCH", 50000),
            affiliate_max_body=_int("BRICKLINK_DATA_AFFILIATE_MAX_BODY", 900 * 1024),
            affiliate_daily_requests=_int("BRICKLINK_AFFILIATE_DAILY_REQUESTS", 0),
            # Mindestabstand zwischen zwei Requests: „höchstens ein großer Request pro 5 s".
            affiliate_pause=_float("BRICKLINK_DATA_AFFILIATE_PAUSE", 5.0),
            discover_interval_days=_int("BRICKLINK_DATA_DISCOVER_INTERVAL_DAYS", 30),
            # Requests, die im 24-h-Fenster je Key für den nächsten Tageslauf frei bleiben.
            discover_reserve=_int("BRICKLINK_DATA_DISCOVER_RESERVE", 300),
            discover_max_requests=_int("BRICKLINK_DATA_DISCOVER_MAX_REQUESTS", 2000),
            discover_flush_requests=_int("BRICKLINK_DATA_DISCOVER_FLUSH_REQUESTS", 100),
            combo_keep_days=_int("BRICKLINK_DATA_COMBO_KEEP_DAYS", 365),
            # Anteil des Budgets fürs Nachführen schon abgefragter Ziele, solange Erstabrufe offen sind.
            # Klein, weil jede Liste ≥ 6 Monate zurückreicht: Nachführen später verliert nichts,
            # ein voller Erstdurchlauf macht die Bestell-Rekonstruktion erst vollständig.
            sales_refresh_share=_float("BRICKLINK_DATA_SALES_REFRESH_SHARE", 0.15),
            # Frühestens nach so vielen Tagen erneut abrufen, auch wenn der Affiliate-Stand neue
            # Verkäufe zeigt (bei Top-Teilen täglich der Fall).
            sales_refresh_min_days=_int("BRICKLINK_DATA_SALES_REFRESH_MIN_DAYS", 7),
            # Ziele ohne erkennbare Änderung spätestens nach so vielen Tagen erneut (Fenster: 6 Monate).
            sales_max_age_days=_int("BRICKLINK_DATA_SALES_MAX_AGE_DAYS", 60),
            # 0 = alle Ziele mit Verkäufen; >0 begrenzt den Markt auf die meistverkauften.
            sales_market_top=_int("BRICKLINK_DATA_SALES_MARKET_TOP", 0),
            # Store-Calls je Shop und Tag, die für andere Jobs frei bleiben (der 30-Minuten-
            # Shop-Abgleich braucht ~50 am Tag).
            sales_reserve=_int("BRICKLINK_DATA_SALES_RESERVE", 150),
            sales_order=_env("BRICKLINK_DATA_SALES_ORDER", "revenue"),
            sales_leftover_hour_utc=_int("BRICKLINK_DATA_SALES_LEFTOVER_HOUR_UTC", 5),
            sales_leftover_keep=_int("BRICKLINK_DATA_SALES_LEFTOVER_KEEP", 50),
            sales_hot_refresh=_int("BRICKLINK_DATA_SALES_HOT_REFRESH", 300),
            sales_flush=_int("BRICKLINK_DATA_SALES_FLUSH", 500),
            # Spätestens bei so vielen gepufferten Zeilen schreiben (~30 MB im Speicher).
            sales_flush_rows=_int("BRICKLINK_DATA_SALES_FLUSH_ROWS", 100000),
            sales_keep_days=_int("BRICKLINK_DATA_SALES_KEEP_DAYS", 0),
            api_pause=_float("BRICKLINK_DATA_API_PAUSE", 0.2),
            catalog_pause=_float("BRICKLINK_DATA_CATALOG_PAUSE", 3.0),
            raw_keep_days=_int("BRICKLINK_DATA_RAW_KEEP_DAYS", 0),
            catalog_keep_days=_int("BRICKLINK_DATA_CATALOG_KEEP_DAYS", 0),
            state_backup_hour_utc=_int("BRICKLINK_DATA_STATE_BACKUP_HOUR_UTC", 1),
            priceguide_keep_days=_int("BRICKLINK_DATA_PRICEGUIDE_KEEP_DAYS", 0),
            orders_start_year=_int("BRICKLINK_DATA_ORDERS_START_YEAR", 2015),
            shop_sync_minutes=_int("BRICKLINK_DATA_SHOP_SYNC_MINUTES", 30),
            shop_country=_env("BRICKLINK_DATA_SHOP_COUNTRY", "DE"),
            roi_window_days=_int("BRICKLINK_DATA_ROI_WINDOW_DAYS", 180),
            roi_backtest_days=_int("BRICKLINK_DATA_ROI_BACKTEST_DAYS", 90),
            roi_closed_gap_days=_int("BRICKLINK_DATA_ROI_CLOSED_GAP_DAYS", 10),
            roi_sell_fee=_float("BRICKLINK_DATA_ROI_SELL_FEE", 0.03),
            roi_payment_fee=_float("BRICKLINK_DATA_ROI_PAYMENT_FEE", 0.0),
            market_days=_int("BRICKLINK_DATA_MARKET_DAYS", 90),
            price_min_sales=_int("BRICKLINK_DATA_PRICE_MIN_SALES", 5),
            reorder_days=_int("BRICKLINK_DATA_REORDER_DAYS", 60),
            sets_daily=_int("BRICKLINK_DATA_SETS_DAILY", 500),
            sets_refresh_days=_int("BRICKLINK_DATA_SETS_REFRESH_DAYS", 0),
            relations_days=_int("BRICKLINK_DATA_RELATIONS_DAYS", 365),
            relations_max_basket=_int("BRICKLINK_DATA_RELATIONS_MAX_BASKET", 50),
            relations_topk=_int("BRICKLINK_DATA_RELATIONS_TOPK", 40),
            relations_min_support=_int("BRICKLINK_DATA_RELATIONS_MIN_SUPPORT", 2),
            seller_token=_env("BRICKLINK_DATA_SELLER_TOKEN"),
            sellers_enabled=bool(_env("BRICKLINK_DATA_SELLER_TOKEN")) and _env("BRICKLINK_DATA_SELLERS", "1") not in ("0", "false", "no"),
            sellers_interval_minutes=_int("BRICKLINK_DATA_SELLERS_INTERVAL_MINUTES", 15),
            sellers_rest_minutes=_int("BRICKLINK_DATA_SELLERS_REST_MINUTES", 60),
            sellers_home_min_seconds=_float("BRICKLINK_DATA_SELLERS_HOME_MIN_SECONDS", 30.0),
            sellers_pace_seconds=_float("BRICKLINK_DATA_SELLERS_PACE_SECONDS", 60.0),
            shop_api_overlay=_env("BRICKLINK_DATA_SHOP_API_OVERLAY", "1") not in ("0", "false", "no"),
            orders_refresh_days=_int("BRICKLINK_DATA_ORDERS_REFRESH_DAYS", 120),
            duckdb_memory=_env("BRICKLINK_DATA_DUCKDB_MEMORY", "384MB"),
        )

# Geteilte BrickLink-Fakten für bricklink-mcp und bricklink-data (kein Modul, daher `_`).
let
  apiDailyLimit = 5000;
  # Zentrales Kontingent: bricklink-data zählt ALLE Store-API-Calls je Shop und BrickLink-Tag
  # (06:00 UTC); der MCP holt vor jedem Call POST /api/quota/acquire (class=interactive).
  # Erst einschalten, wenn der MCP das tut — vorher verbraucht er mcpBudget ungezählt.
  centralQuota = true;
  # Calls, die der MCP ohne Freigabe machen darf, wenn bricklink-data nicht antwortet
  # (je BrickLink-Tag). Die sieht bricklink-data nicht, daher vom Deckel abgezogen.
  mcpEmergencyBudget = 100;
  apiCap = apiDailyLimit - mcpEmergencyBudget;
in
{
  # EINZIGE Quelle der Shops (Reihenfolge = Reihenfolge im Chat). `slug` ist Tool-Parameter,
  # Env-Präfix und age-Dateiname (secrets/bricklink-api-<slug>.age).
  stores = [
    {
      slug = "steinaberfein";
      label = "SteinAberFein";
      # Web-Token in eigener Datei (bricklink-web-token.age); neue Shops: WEB_TOKEN im Shop-Secret.
      hasSeparateWebToken = true;
    }
    {
      # Shop „Dinoland", Verkäuferkonto `dinoliebe` (USERNAME im Secret).
      slug = "dinoland";
      label = "Dinoland";
    }
  ];

  # Store API: 5000 Calls/Tag pro Konto, darüber sperrt BrickLink den Key (API-ToU 2023-02-02).
  # Beide Dienste nutzen dieselben Keys.
  inherit apiDailyLimit centralQuota mcpEmergencyBudget apiCap;
  # Ohne zentrales Kontingent zählt der MCP selbst, in UTC-Tagen — ein BrickLink-Tag kann
  # zwei MCP-Budgets sehen: 2 × mcpBudget + dataBudget muss unter dem Limit bleiben.
  mcpBudget = 1000;
  # Mit zentralem Kontingent bis zum Deckel; die Hintergrund-Jobs halten dabei
  # interactiveReserve für den MCP frei (abzüglich dessen, was er heute schon gebucht hat).
  dataBudget = if centralQuota then apiCap else 2800;
  interactiveReserve = 300;

  # Affiliate-Batch-Weg (bricklink-data): EIGENER, von BrickLink autorisierter Key.
  # Vorgaben Mauritius (2026-11-29): 2500 Requests je Key im GLEITENDEN 24-h-Fenster (kurz
  # bursten erlaubt), höchstens ein großer Request pro 5 s, Body < 1 MiB (nginx → 413).
  # Pacing und Body-Grenze stehen als Defaults in pkgs/bricklink-data/…/settings.py.
  affiliateDailyRequests = 2500;
}

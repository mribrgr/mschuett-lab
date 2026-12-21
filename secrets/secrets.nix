# Bearbeiten/Anlegen (aus DIESEM Verzeichnis):
#   EDITOR=nano nix run github:ryantm/agenix -- -e <name>.age
# Nach Key-Wechsel alles neu verschlüsseln:
#   nix run github:ryantm/agenix -- -r
# Ansehen/Ausgeben:
#   nix run github:ryantm/agenix -- -d <name>.age
let
  # Bewusst derselbe Recipient wie in nix-config, damit ein Key-Wechsel nicht
  # pro Welt vergessen wird.
  macbook = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICxGWKrG3PlTZxWzW071IxUEUbJfr6lXQqHC0m+uDdiK macbook-agenix";

  # Offline-Recovery-Identity (privat in Apple Passwords UND auf Papier), wie in
  # nix-config. Nach jedem Wechsel `agenix -r` in JEDER Welt — auch hier, im
  # SEPARATEN Repo.
  backup = "age1vu7ce5ggmh93kndr0fwmkcv843tfetkul5nt2h587ss6xw30ue8q34jv2u";

  # netcup-Host-Key: der Server entschlüsselt damit zur Aktivierungszeit selbst.
  netcup = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMfT7O/yvdtGLwe0+p1Vwft7Y/ED1w4YYT6OAyKjsZLG root@v2202505270128345138";

  all = [
    macbook
    backup
  ];
in
{
  # ⚠️ Alle sealed-secrets-Controller-Keys. OHNE diese Datei sind nach einem
  # Cluster-Neuaufbau ALLE SealedSecrets im Repo unentschlüsselbar. Enthält auch
  # den AKTIVEN Sealing-Key (`…key52k57`) — fehlt der, ist alles neu Versiegelte weg.
  #
  # ⚠️ v1.List, KEINE PEM-Konkatenation: kubeseal liest aus PEM nur den ERSTEN Key.
  # `netcup` als Recipient, damit der Host die Keys deklarativ einspielt; reines
  # Recovery-Material (die nächsten vier) hat auf dem Server nichts zu suchen.
  "sealed-secrets-master-keys.age".publicKeys = all ++ [ netcup ];

  # kubeconfig des ALTEN Clusters (cluster-admin), nach dem Neuaufbau wertlos.
  "kubeconfig-old-cluster.age".publicKeys = all;

  # ghcr.io-Pull-Secret (GitHub PAT) für die privaten Images von
  # bricklink-scraping. Erst wieder relevant, wenn bricklink reaktiviert wird.
  "ghcr-dockerconfig.age".publicKeys = all;

  # ArgoCD-Deploy-Key für das PRIVATE Repo mribrgr/bricklink-scraping (ebenso).
  "bricklink-scraping-deploykey.age".publicKeys = all;

  # Legacy-Deploy-Key für mribrgr/hardware (heute mschuett-lab, PUBLIC, braucht
  # keinen); nur aufbewahrt, bis das Erst-Deployment verifiziert ist.
  "argocd-legacy-repo-key.age".publicKeys = all;

  # OpenWebUI-Secrets (modules/openwebui.nix); die LLM-Keys liegen in
  # nix-config/base/secrets/.
  #
  # openwebui-oidc-secret: WIR setzen es — kanidm-provision schreibt es per
  # `basicSecretFile` in kanidm, dieselbe Datei speist OAUTH_CLIENT_SECRET.
  # Rotation = neu verschlüsseln + Deploy, kein Auslese-Schritt.
  "openwebui-oidc-secret.age".publicKeys = all ++ [ netcup ];
  # Session-Signing-Key von OpenWebUI. Rotation invalidiert alle Sessions.
  "openwebui-secret-key.age".publicKeys = all ++ [ netcup ];
  # SearXNG `server.secret_key`; ohne Wert startet SearXNG nicht.
  "searxng-secret.age".publicKeys = all ++ [ netcup ];

  # „Tidy" (modules/tidy.nix): OAuth2-Client-Secret, eine Zeile ohne Newline.
  # WIR setzen es — kanidm-provision schreibt es per `basicSecretFile` in kanidm,
  # dieselbe Datei speist den oauth2-proxy. Rotation = neu verschlüsseln + Deploy.
  "tidy-oidc-secret.age".publicKeys = all ++ [ netcup ];
  # kanidm-OAuth2-Client "bricklink" (Dashboard bricklink-data, oauth2-proxy auf dem NAS im
  # netbird-Mesh). GLEICHER Klartext wie homelab/secrets/bricklink-oidc-secret.age.
  "bricklink-oidc-secret.age".publicKeys = all ++ [ netcup ];
  # Händler-Sync (pkgs/bricklink-data/…/sellers.py): Token des Abrufers auf dem NAS für
  # /api/sellers/*. GLEICHER Klartext wie homelab/secrets/bricklink-seller-token.age.
  "bricklink-seller-token.age".publicKeys = all ++ [ netcup ];
  # kanidm-OAuth2-Client "llm-admin" (Admin-UI des LLM-Gateways, oauth2-proxy auf dem NAS im
  # netbird-Mesh). GLEICHER Klartext wie homelab/secrets/llm-admin-oidc-secret.age.
  "llm-admin-oidc-secret.age".publicKeys = all ++ [ netcup ];

  # Qdrant-API-Key: zweite Schicht hinter der CiliumNetworkPolicy, damit ein
  # Fehlgriff in der Policy nicht sofort Zugriff auf alle Vektoren bedeutet.
  "qdrant-api-key.age".publicKeys = all ++ [ netcup ];
  # Bewusst KEIN API-Key für den Modell-Gating-Sidecar: er signiert sich mit dem
  # WEBUI_SECRET_KEY selbst ein kurzlebiges Admin-JWT (sonst manueller UI-Schritt).

  # backup-store (modules/backup-store.nix), KEY=VALUE-Zeilen: GARAGE_RPC_SECRET,
  # GARAGE_ADMIN_TOKEN, `GARAGE_VELERO_*` (schreibend, BSL) und `GARAGE_NAS_*` (nur
  # lesend, NAS-Pull). Die S3-Keys NICHT von Garage erzeugen lassen (State ohne Quelle).
  #
  # ⚠️ `GARAGE_NAS_*` MUSS denselben Wert haben wie
  # nix-config/homelab/secrets/netcup-staging-s3.age (dort in rclone-Schreibweise).
  # Bei Rotation BEIDE Dateien anfassen — sonst spiegelt das NAS still nicht mehr.
  "backup-store-env.age".publicKeys = all ++ [ netcup ];

  # AWS-Credential-DATEI ([default] + aws_access_key_id/aws_secret_access_key) mit
  # dem GARAGE_VELERO_*-Key für die velero-BSL `staging` (velero liest keine Env).
  "velero-staging-credentials.age".publicKeys = all ++ [ netcup ];

  # bricklink-mcp (modules/bricklink-mcp.nix): EIN SECRET PRO SHOP, der Dateiname
  # trägt den Slug des `store`-Parameters. Inhalt dotenv mit FÜNF Zeilen:
  #   CONSUMER_KEY, CONSUMER_SECRET, TOKEN_VALUE, TOKEN_SECRET, USERNAME
  # USERNAME ist der Guard, der Schreibzugriffe auf GENAU DIESEN Shop begrenzt.
  #
  # ⚠️ Das Token-Paar gilt laut Doku nur von der registrierten IP: die netcup-
  # Public-IP aus nix-config/base/_network.nix registrieren.
  # Consumer-Paar anlegen: api.bricklink.com/pages/clone/api/register_consumer.page
  # — pro Shop mit dem BL-Konto DIESES Shops einloggen.
  "bricklink-api-steinaberfein.age".publicKeys = all ++ [ netcup ]; # mschuett
  "bricklink-api-dinoland.age".publicKeys = all ++ [ netcup ]; # mberger

  # bricklink-web-token: clientToken für den Katalog-Export (BrickStore-Pfad).
  # Erzeugen auf https://bricklink.com/v3/brickstore-access-management.page.
  # ⚠️ Nur 30 TAGE gültig und nur im Browser erneuerbar (inhärent interaktiv).
  # Abgelaufen fällt nur `catalog_refresh` aus; das Tool sagt dann, was zu tun ist.
  "bricklink-web-token.age".publicKeys = all ++ [ netcup ];

  # bricklink-affiliate-key: EIGENER, von BrickLink autorisierter Affiliate-Key für
  # price_guide_batch (bricklink-data). Mehrere Keys komma-/semikolongetrennt möglich.
  # Nur 50% des Tageslimits je Key nutzen (modules/_bricklink.nix affiliateDailyRequests).
  "bricklink-affiliate-key.age".publicKeys = all ++ [ netcup ];

  # amo-api-key: JWT-Zugang zu addons.mozilla.org zum Signieren der Erweiterung „BrickLink
  # Insights" (unlisted). Nur der Mac braucht es (`nix run .#sign-bricklink-insights`), nicht netcup.
  # dotenv: WEB_EXT_API_KEY=user:… / WEB_EXT_API_SECRET=…
  "amo-api-key.age".publicKeys = all;

  # bricklink-mcp-bearer: OpenWebUI → MCP, zweite Schranke hinter der CNP.
  # Erzeugen: `openssl rand -base64 32`. Derselbe Wert muss in OpenWebUI unter
  # Admin → Integrations → External Tool Servers stehen (UI-State, kein Repo-State).
  "bricklink-mcp-bearer.age".publicKeys = all ++ [ netcup ];

  # github-mcp-oauth-secret: Client-Secret der GitHub-OAuth-App „Open WebUI
  # chat.steinaberfein.de" (Konto mribrgr, github.com/settings/developers).
  # Rotieren: in der App „Generate a new client secret", hier neu verschlüsseln,
  # deployen, dann das alte Secret in der App löschen.
  "github-mcp-oauth-secret.age".publicKeys = all ++ [ netcup ];

  # mail-mcp-bearer: OpenWebUI → JEDER Mail-MCP, zweite Schranke hinter der CNP.
  # Erzeugen: `openssl rand -hex 32`.
  "mail-mcp-bearer.age".publicKeys = all ++ [ netcup ];
  # aol-mail-app-password: App-Passwort (NICHT das Kontopasswort) von
  # maximilianschuett@aol.com: login.aol.com → Kontosicherheit → „App-Passwort
  # generieren", Name „chat.steinaberfein.de". Verloren = widerrufen, neu erzeugen.
  # Inhalt ohne Leerzeichen und ohne Zeilenende.
  "aol-mail-app-password.age".publicKeys = all ++ [ netcup ];
  # gmail-app-password: Google-App-Passwort von steinaberfeinbl@gmail.com für IMAP
  # (myaccount.google.com/apppasswords, Name „chat.steinaberfein.de"). Setzt die
  # Bestätigung in zwei Schritten voraus; eine Änderung des Kontopassworts widerruft es.
  "gmail-app-password.age".publicKeys = all ++ [ netcup ];

  # gatus-oidc-secret: kanidm-OAuth2-Client "gatus"; Gatus zeigt es vor,
  # kanidm-provision setzt es. Erzeugen: `openssl rand -base64 32`.
  "gatus-oidc-secret.age".publicKeys = all ++ [ netcup ];
  # web-mberger-oidc-secret: kanidm-OAuth2-Client "web-mberger" (oauth2-proxy im
  # agentlab). Derselbe Klartext liegt in nix-config/lab/secrets/ — zusammen rotieren.
  "web-mberger-oidc-secret.age".publicKeys = all ++ [ netcup ];

  # gatus-ntfy-topic: bewusst derselbe Topic wie nix-config/base/secrets/
  # ntfy-nas-topic.age (beim Rotieren beide), ein zweiter Kanal verrottete still.
  "gatus-ntfy-topic.age".publicKeys = all ++ [ netcup ];

  # Heartbeat-Push-Tokens bewusst je Standort: wer ein gemeinsames abgreift, kann
  # mit success=true JEDEN Ausfall verdecken. Erzeugen: `openssl rand -hex 32`.
  "gatus-token-nas.age".publicKeys = all ++ [ netcup ];
  "gatus-token-mac.age".publicKeys = all ++ [ netcup ];
  "gatus-token-cluster.age".publicKeys = all ++ [ netcup ];
  # Max' Router: dasselbe Token liegt als nix-config/mschuett/secrets/
  # gatus-token-router.age (zusammen rotieren); der Mac setzt es beim Deploy ein.
  "gatus-token-mschuett-router.age".publicKeys = all ++ [ netcup ];
  # Agent-Lab (Batch-Spot, nix-config/lab/hosts/lab-spot): dasselbe Token liegt als
  # nix-config/lab/secrets/gatus-token-lab.age (zusammen rotieren); Push nach jeder Sicherung.
  "gatus-token-lab.age".publicKeys = all ++ [ netcup ];
}

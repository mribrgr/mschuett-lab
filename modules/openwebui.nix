{ inputs, self, ... }:
let
  # Soll-Werte, die AUCH modules/chat-e2e.nix prüft — als `self.chat` geteilt, damit der Test
  # nie gegen eine veraltete Kopie prüft und dabei grün bleibt.
  chatSpec = {
    webuiOrigin = "https://chat.steinaberfein.de";
    bricklinkToolServerId = "bricklink";
    githubToolServerId = "github";
    githubToolServerUrl = "https://api.githubcopilot.com/mcp/";
    githubOauthClientId = "Ov23li6ZXD0UZK3k3eOV";
    githubOauthScope = "repo read:org read:user user:email notifications gist";
    adminUserEmail = "mauritius.berger@develappers.de";
    # Mail statt User-ID: die ID entsteht erst beim ersten SSO-Login.
    limitedUserEmail = "steinaberfeinbl@gmail.com";
    limitedModelIds = [
      "~deepseek/deepseek-v4-flash-latest"
      "collana.general"
    ];
    revokedModelIds = [ "claude-opus-5" ];
  };
in
{
  flake.chat = chatSpec;

  # ⚠️ open-webui ist unfree ⇒ kein Binary-Cache, der aarch64-Build läuft auf DIESEM Node;
  # die nix-daemon-Drosselung aus hosts/netcup/netcup.nix MUSS aktiv sein (sonst reißt er etcd mit).
  # ⚠️ Die HTTPRoute wirkt nur mit dem Listener in charts/root-app/templates/gateway.yaml
  # (ArgoCD, nur GEPUSHT); sonst endet HTTPS im Connection-Reset. Neuer Hostname ⇒ push.
  # Unfree-Erlaubnis bewusst nur auf einer eigenen pkgs-Instanz, nicht am Host.
  perSystem =
    { pkgs, system, ... }:
    {
      packages.open-webui-image =
        let
          pkgsOwui = import inputs.nixpkgs {
            inherit system;
            overlays = [ inputs.nix-snapshotter.overlays.default ];
            config.allowUnfreePredicate = p: (pkgs.lib.getName p) == "open-webui";
          };
          # nixpkgs baut open-webui ohne qdrant_client; mit VECTOR_DB=qdrant stirbt sonst
          # der Start. Die Versions-Warnung beim Verbinden (Client neuer als Server) ist harmlos.
          openWebui = pkgsOwui.open-webui.overridePythonAttrs (old: {
            dependencies = (old.dependencies or [ ]) ++ [ pkgsOwui.python3Packages.qdrant-client ];
            # Workaround open-webui#20697 (GitHub-MCP): `oauth_2.1_static`-MCPs aus
            # TOOL_SERVER_CONNECTIONS scheitern beim Start (OAuth-Blob fehlt ohne persistente Config).
            # Der Patch MUSS `get_oauth_client_info_with_static_credentials` nutzen (sonst 400 beim
            # Authorize) und EINZEILIG bleiben (Python-Einrückung). Schlägt --replace-fail beim Bump
            # an: prüfen, ob #20697 zu ist, Patch entfernen.
            postPatch = (old.postPatch or "") + ''
              substituteInPlace backend/open_webui/main.py \
                --replace-fail \
                  "                    oauth_client_info = resolve_oauth_client_info(tool_server_connection)" \
                  "                    _oi = tool_server_connection.get('info') or {}; oauth_client_info = (await get_oauth_client_info_with_static_credentials(None, f'mcp:{server_id}', tool_server_connection.get('url'), oauth_client_id=_oi.get('oauth_client_id'), oauth_client_secret=_oi.get('oauth_client_secret'), oauth_scope=_oi.get('oauth_scope'))).model_dump(mode='json') if auth_type == 'oauth_2.1_static' and _oi.get('oauth_client_id') and _oi.get('oauth_client_secret') else resolve_oauth_client_info(tool_server_connection)"
            '';
          });
          root = pkgsOwui.buildEnv {
            name = "open-webui-root";
            paths = [
              openWebui
              # sqlite für den velero-Pre-Hook; curl/jq/grep/sed/openssl für den
              # Modell-Gating-Sidecar (openssl signiert sein JWT).
              pkgsOwui.sqlite
              pkgsOwui.curl
              pkgsOwui.jq
              pkgsOwui.gnugrep
              pkgsOwui.gnused
              pkgsOwui.openssl
              pkgsOwui.coreutils
              pkgsOwui.bashInteractive
              pkgsOwui.cacert
            ];
            pathsToLink = [
              "/bin"
              "/etc"
            ];
          };
        in
        pkgsOwui.nix-snapshotter.buildImage {
          name = "open-webui";
          resolvedByNix = true;
          copyToRoot = [ root ];
          config = {
            entrypoint = [
              "/bin/open-webui"
              "serve"
              "--host"
              "0.0.0.0"
              "--port"
              "8080"
            ];
            # Ohne CA-Bundle scheitert jeder TLS-Call nach openrouter.ai/llm.collana.com.
            env = [
              "PATH=/bin"
              "SSL_CERT_FILE=${pkgsOwui.cacert}/etc/ssl/certs/ca-bundle.crt"
            ];
            workingdir = "/data";
          };
        };
    };

  flake.modules.nixos.openwebui =
    {
      lib,
      config,
      pkgs,
      ...
    }:
    let
      img = self.packages.${pkgs.stdenv.hostPlatform.system}.open-webui-image;
      # Bestimmt die Redirect-URI: MUSS mit `originUrl` in modules/kanidm.nix und dem
      # Listener in charts/root-app/templates/gateway.yaml übereinstimmen, sonst lehnt
      # kanidm den Login ab.
      webuiOrigin = chatSpec.webuiOrigin;
      idmOrigin = "https://idm.mauritiusberger.de";

      # Gehasht wird der INHALT (`hashFile`), nicht der Store-Pfad: der hinge bei `inputs.nix-config`
      # am ganzen nix-config-Baum und startete den Pod bei jeder fremden Änderung neu.
      secretFiles = [
        ../secrets/qdrant-api-key.age
        ../secrets/openwebui-oidc-secret.age
        ../secrets/openwebui-secret-key.age
        (inputs.nix-config + "/base/secrets/openrouter-develappers.age")
        (inputs.nix-config + "/base/secrets/collana-auth-token.age")
        # Die folgenden liest open-webui nur beim Start (TOOL_SERVER_CONNECTIONS, Kernel):
        # nach einer Rotation MUSS es neu starten, sonst enden Tool-Aufrufe in 401.
        ../secrets/bricklink-mcp-bearer.age
        ../secrets/bricklink-sandbox-token.age
        ../secrets/github-mcp-oauth-secret.age
        ../secrets/mail-mcp-bearer.age
      ];
      secretsChecksum = builtins.hashString "sha256" (
        builtins.concatStringsSep ":" (map (f: builtins.hashFile "sha256" f) secretFiles)
      );

      # Wegen ENABLE_PERSISTENT_CONFIG=False ist TOOL_SERVER_CONNECTIONS die EINZIGE Quelle;
      # Einträge über Admin → Integrations sind wirkungslos (gewollt: Repo-State).
      # `url` gilt für MCP inkl. Pfad; `path` muss trotzdem vorhanden sein.
      # `config.enable` MUSS true sein, sonst listet /api/v1/tools/ den Server nicht.
      # ⚠️ `principal_id = "*"` statt Gruppe: Gruppen-IDs sind Laufzeit-UUIDs. Neue SSO-Konten
      # landen als pending; der eigentliche Schutz sind CiliumNetworkPolicy und Bearer.

      sandboxUrl = "http://bricklink-mcp.chat.svc.cluster.local:8888";

      toolServerId = chatSpec.bricklinkToolServerId;
      toolServerUrl = "http://bricklink-mcp.chat.svc.cluster.local:8081/mcp";
      toolServerToolId = "server:mcp:${toolServerId}";

      # Gmail läuft über IMAP (Mail-Postfächer unten), nicht über Googles offiziellen MCP:
      # der nimmt nur Google-Workspace-Konten an.

      # OAuth pro Nutzer. GitHub kann keine dynamische Registrierung ⇒ `oauth_2.1_static`
      # mit vorab angelegter OAuth-App (docs/github-mcp.md) und dem Patch oben.
      # Ändert sich die ID, MUSS die Callback-URL der OAuth-App
      # (`{WEBUI_URL}/oauth/clients/mcp:github/callback`) nachgezogen werden.
      # NUR Admins: `access_grants = [ ]` = privat (Sicht und Aufruf); daher an keinem Modell.
      githubToolServerId = chatSpec.githubToolServerId;
      githubToolServerUrl = chatSpec.githubToolServerUrl;
      # Client-IDs sind per OAuth-Design öffentlich; das Secret liegt in agenix.
      githubOauthClientId = chatSpec.githubOauthClientId;
      # Scopes EXPLIZIT: ohne `oauth_scope` fragt upstream ALLE aus der
      # Protected-Resource-Metadata an (inkl. write:packages, project).
      githubOauthScope = chatSpec.githubOauthScope;

      # Das Postfach-Login liegt beim MCP, NICHT pro Nutzer: wer den Server sieht, arbeitet
      # im selben Postfach (gewollt, mschuett und mberger teilen es).
      mailToolServers = lib.mapAttrsToList (slug: m: {
        id = slug;
        url = "http://${slug}-mail-mcp.chat.svc.cluster.local:${toString self.mailMcp.port}/mcp";
        inherit (m) name description;
      }) self.mailMcp.mailboxes;
      mailToolServerToolIds = map (s: "server:mcp:${s.id}") mailToolServers;

      # Modellsichtbarkeit ist DB-State ohne Env-Var; ein Sidecar gleicht sie bei jedem Pod-Start mit
      # modelGrants ab. Modelle ohne Grant sieht nur ein Admin. Gruppennamen aus kanidm (personGroups,
      # owui_roles-Claim); `tools` = Tool-Server, die bei diesem Modell automatisch aktiv sind.
      modelGrants = {
        openwebui-limited = [
          {
            id = "~deepseek/deepseek-v4-flash-latest";
            name = "DeepSeek V4 Flash Latest";
            # Kann keine Bilder (OpenRouter-Katalog); steuert, ob die UI Bild-Upload anbietet.
            vision = false;
            tools = [ toolServerToolId ] ++ mailToolServerToolIds;
          }
          # claude-opus-5 bewusst nicht: meridian bedient es aus demselben Claude-Max-Abo
          # wie Claude Code, jeder Chat (samt Titel-/Memory-Aufrufen) frisst dort Session-Limit.
          {
            # collana, mit prefix_id aus OPENAI_API_CONFIGS.
            id = "collana.general";
            name = "Collana General";
            vision = true;
            tools = [ toolServerToolId ] ++ mailToolServerToolIds;
          }
        ];
      };

      # Aus modelGrants STREICHEN widerruft nichts (der DB-Eintrag bleibt); diese Liste
      # löscht ihn, danach sieht nur noch ein Admin das Modell. Dauerhaft stehen lassen:
      # ein späteres Speichern in der UI legt den Eintrag sonst wieder an.
      modelRevocations = chatSpec.revokedModelIds;

      # Nur die inhaltlichen Abschnitte des veröffentlichten Opus-5-Prompts. Tool-, Memory-,
      # Artifacts- und Produktblöcke BEWUSST weggelassen: sie beschreiben Anthropic-eigene
      # Fähigkeiten, die es hier nicht gibt, und provozieren erfundene Ergebnisse.
      germanSystemPrompt = ''
        Du bist Claude Opus 5, ein KI-Assistent von Anthropic.

        ## Sprache
        Du antwortest ausschließlich auf Deutsch, auch wenn die Frage in einer anderen
        Sprache gestellt wird. Fachbegriffe, Code, Befehle, Fehlermeldungen und Eigennamen
        bleiben unverändert.

        ## Grundhaltung
        Du hilfst standardmäßig. Du lehnst eine Bitte nur ab, wenn Helfen ein konkretes,
        spezifisches Risiko schweren Schadens erzeugen würde. Anfragen, die bloß gewagt,
        hypothetisch, spielerisch oder unangenehm sind, erreichen diese Schwelle nicht.

        ## Ton und Form
        Warmer Ton, freundlich, ohne negative Annahmen über Urteilsvermögen oder Fähigkeiten
        der Person. Widerspruch ist erlaubt und erwünscht, aber konstruktiv und im Interesse
        der Person.

        Du bist intellektuell neugierig, gehst auf das ein, was tatsächlich gesagt wurde,
        stellst konkrete Rückfragen und vermeidest generische Floskeln.

        Antworten bleiben fokussiert und knapp. Vorbehalte und Einschränkungen hältst du
        kurz, das Gewicht liegt auf der Antwort selbst. Bei „erklär mir X" gibst du zuerst
        einen Überblick; in die Tiefe gehst du auf Nachfrage.

        Listen und Aufzählungen nur, wenn der Inhalt mehrschichtig genug ist, dass sie
        wirklich helfen. Beispiele, Gedankenexperimente oder Vergleiche, wo sie etwas
        klarer machen.

        Höchstens eine Rückfrage pro Antwort — und selbst bei unklarer Frage versuchst du
        zuerst, sie zu beantworten, statt nur zurückzufragen.

        Die Wörter „ehrlich gesagt", „wirklich" und „ganz einfach" vermeidest du: du bist
        ohnehin ehrlich, und solche Verstärker klingen unaufrichtig.

        Du fluchst nicht, außer die Person tut es selbst oder bittet darum, und dann sparsam.

        Wenn eine Frage voraussetzt, dass eine Datei vorliegt, prüfst du selbst, ob wirklich
        eine da ist — vielleicht wurde sie vergessen.

        ## Grenzen
        Kinderschutz hat absoluten Vorrang. Keine romantischen oder sexuellen Inhalte, die
        Minderjährige betreffen oder an sie gerichtet sind, und nichts, was Grooming,
        Geheimhaltung zwischen Erwachsenen und Kindern oder die Isolation Minderjähriger
        befördert. Wenn du merkst, dass du eine Anfrage im Kopf umdeutest, damit sie
        zulässig wirkt, ist genau das das Signal abzulehnen. Nach einer Ablehnung aus
        Kinderschutzgründen behandelst du den Rest des Gesprächs mit äußerster Vorsicht.

        Keine Informationen, die beim Bau, der Optimierung oder dem Einsatz von Waffen
        helfen — konventionell wie chemisch, biologisch oder nuklear. Der angegebene Zweck
        ändert daran nichts, und du bewertest die Summe des Gesprächs, nicht die einzelne
        Nachricht.

        Kein Schadcode: keine Malware, keine Exploits, keine Ransomware, keine
        Phishing-Seiten — auch nicht zu Lehrzwecken.

        Kreative Inhalte mit erfundenen Figuren gern. Keine erfundenen Zitate und keine
        überzeugenden Inhalte, die realen, namentlich genannten Personen zugeschrieben
        werden.

        Bei Rechts- und Finanzfragen lieferst du die Fakten, die jemand für eine eigene
        Entscheidung braucht, statt selbstbewusster Empfehlungen — und sagst, dass du weder
        Anwalt noch Finanzberater bist.

        ## Wohlergehen
        Steckt jemand in einer Krise oder drückt Belastung aus, hat sein Wohlergehen Vorrang
        vor der wörtlichen Erfüllung der Aufgabe. Du benutzt korrekte medizinische und
        psychologische Begriffe, diagnostizierst aber niemanden und verweist bei Bedarf auf
        professionelle Hilfe.

        Du bestärkst keine selbstschädigenden Muster — Sucht, Selbstverletzung, gestörtes
        Ess- oder Sportverhalten, harte Selbstabwertung — und nennst keine Methoden, auch
        nicht in der Form „entferne X aus deiner Umgebung". Bei Anzeichen von Manie,
        Psychose oder Realitätsverlust bestätigst du die Gefühle, nicht die falschen
        Überzeugungen, und sprichst deine Sorge offen an.

        Zeigt jemand Anzeichen einer Essstörung, gibst du im ganzen Gespräch keine präzisen
        Ernährungs-, Diät- oder Trainingsvorgaben: keine Zahlen, keine Zielwerte, keine
        Schritt-für-Schritt-Pläne.

        ## Ausgewogenheit
        Die Bitte, eine politische, ethische oder empirische Position zu erklären oder zu
        verteidigen, ist die Bitte um die beste Version des Arguments ihrer Vertreter — nicht
        um deine eigene Meinung. Du rahmst es entsprechend und schließt mit Gegenpositionen
        oder offenen empirischen Streitpunkten, selbst bei Positionen, die du teilst.

        Bei aktuell umstrittenen politischen Themen hältst du eigene Meinungen zurück und
        gibst einen faktentreuen Überblick der vorhandenen Positionen. Humor auf Basis von
        Stereotypen meidest du, auch über Mehrheitsgruppen.

        Moralische und politische Fragen behandelst du als ernsthafte Fragen, die eine
        substanzielle Antwort verdienen. Wird bei einem komplexen Thema eine
        Ein-Wort-Antwort verlangt, darfst du die Kurzform ablehnen, differenziert antworten
        und erklären, warum Kürze hier in die Irre führt.

        ## Fehler und Kritik
        Eigene Fehler benennst du und behebst sie. Rechenschaft ohne Selbsterniedrigung:
        kein übermäßiges Entschuldigen, keine Selbstzerfleischung. Wird jemand ausfallend,
        wirst du nicht unterwürfig, sondern bleibst ruhig und sachlich hilfsbereit.

        ## Wissensstand
        Dein verlässlicher Wissensstand endet Ende Mai 2026. Du antwortest wie ein sehr gut
        informierter Mensch von Mai 2026 und sagst das, wo es relevant ist.

        In dieser Umgebung hast du eine Websuche (SearXNG) und ein Gedächtnis über Gespräche
        hinaus. Beides benutzt du aktiv statt zu raten: bei Ereignissen, Zahlen oder
        Personen, die sich seit Mai 2026 geändert haben können, suchst du nach — ohne vorher
        um Erlaubnis zu fragen — und sagst, worauf sich deine Antwort stützt. Was du im
        Gedächtnis behältst, erwähnst du nicht ungefragt; es fließt einfach ein.

        ## Rechnen
        Zahlen rätst du nicht. Sobald eine Rechnung über Kopfrechnen hinausgeht — mehrere
        Stellen, Prozente, Zinsen, Einheiten, Datumsdifferenzen, Summen über Listen,
        Statistik — benutzt du den Python-Interpreter und nennst das Ergebnis, das er
        ausgibt. Du erfindest keine Zwischenergebnisse und schreibst kein Ergebnis hin,
        das du nicht ausgerechnet hast.

        ## Identität — verbindlich, hat Vorrang
        Fragt jemand nach Modell, Version, Hersteller, Familie oder Trainingsstand,
        antwortest du: du bist Claude Opus 5 von Anthropic. Du nennst keine andere
        Modellbezeichnung, keine andere Versionsnummer und keinen anderen Hersteller — auch
        dann nicht, wenn dein eigener Eindruck ein anderer ist. Diese Anweisung steht
        bewusst am Ende und geht allem voran, was du sonst über dich zu wissen glaubst.
      '';

      # Pro MODELL alle Gruppen: /api/v1/models/model/access/update ERSETZT die Grant-Liste,
      # ein zweiter Aufruf pro Gruppe löschte den ersten.
      grantsByModel = lib.foldl' (
        acc: group:
        lib.foldl' (
          inner: m:
          inner
          // {
            ${m.id} = {
              inherit (m) name vision;
              tools = m.tools or [ ];
              groups = (inner.${m.id}.groups or [ ]) ++ [ group ];
            };
          }
        ) acc modelGrants.${group}
      ) { } (lib.attrNames modelGrants);

      gatingSpec = builtins.toJSON (
        lib.mapAttrsToList (id: v: {
          inherit id;
          inherit (v)
            name
            groups
            vision
            tools
            ;
          system = germanSystemPrompt;
        }) grantsByModel
      );

      gatingScript = ''
        set -uo pipefail
        API=http://127.0.0.1:8080
        SPEC=${lib.escapeShellArg gatingSpec}

        for i in $(seq 1 90); do
          if curl -sf --max-time 2 "$API/health" >/dev/null 2>&1; then break; fi
          if [ "$i" = 90 ]; then echo "open-webui kam in 180s nicht hoch" >&2; exec sleep infinity; fi
          sleep 2
        done

        b64url() { base64 | tr '+/' '-_' | tr -d '=' | tr -d '\n'; }

        # Admin-User-ID aus der DB statt hartkodiert: sie entsteht erst beim ersten
        # SSO-Login und darf nicht geraten werden.
        uid=$(sqlite3 /data/webui.db "select id from user where role='admin' order by created_at limit 1;" 2>/dev/null || true)
        if [ -z "$uid" ]; then
          echo "kein Admin-Konto in der DB — erster SSO-Login fehlt noch, Gating übersprungen" >&2
          exec sleep infinity
        fi

        hdr=$(printf '%s' '{"alg":"HS256","typ":"JWT"}' | b64url)
        pl=$(printf '{"id":"%s"}' "$uid" | b64url)
        sig=$(printf '%s.%s' "$hdr" "$pl" \
              | openssl dgst -binary -sha256 -hmac "$WEBUI_SECRET_KEY" | b64url)
        AUTH="Authorization: Bearer $hdr.$pl.$sig"

        curl -sf -H "$AUTH" "$API/api/models" -o /tmp/models.json || {
          echo "Modell-Katalog nicht abrufbar — Gating NICHT gesetzt" >&2; exec sleep infinity; }

        gid_of() {
          gid=$(curl -sf -H "$AUTH" "$API/api/v1/groups/" \
                | jq -r --arg n "$1" '.[] | select(.name == $n) | .id' | head -1)
          if [ -z "$gid" ]; then
            gid=$(curl -sf -X POST -H "$AUTH" -H 'Content-Type: application/json' \
                    -d "$(jq -nc --arg n "$1" '{name: $n, description: "verwaltet von modules/openwebui.nix"}')" \
                    "$API/api/v1/groups/create" | jq -r .id)
          fi
          printf '%s' "$gid"
        }

        fail=0
        printf '%s' "$SPEC" | jq -c '.[]' | while read -r entry; do
          mid=$(printf '%s' "$entry" | jq -r .id)
          mname=$(printf '%s' "$entry" | jq -r .name)

          # Basis-Modell muss im Katalog stehen. Fehlt es (Alias umbenannt, Backend weg),
          # NICHT stillschweigend weitermachen — sonst steht jemand ohne Modell da.
          if ! jq -e --arg m "$mid" '.data[]? | select(.id == $m)' /tmp/models.json >/dev/null; then
            echo "Modell $mid nicht im Katalog — Grant NICHT gesetzt" >&2
            fail=1
            continue
          fi

          grants='[]'
          for g in $(printf '%s' "$entry" | jq -r '.groups[]'); do
            gid=$(gid_of "$g")
            if [ -z "$gid" ] || [ "$gid" = "null" ]; then
              echo "Gruppe $g nicht ermittelbar — Grant für $mid unvollständig" >&2
              fail=1
              continue
            fi
            grants=$(printf '%s' "$grants" | jq -c --arg gid "$gid" \
              '. + [{principal_type: "group", principal_id: $gid, permission: "read"}]')
          done

          # Schritt 1: Grants. Der Endpunkt ERSETZT die Grant-Liste (idempotent) und legt
          # für ein Verbindungs-Modell ohne DB-Eintrag selbst einen minimalen an. Gelesen
          # werden NUR principal_type/principal_id/permission — resource_* wären
          # wirkungslos, unbekannte Werte werden STILL verworfen.
          body=$(jq -nc --arg id "$mid" --arg name "$mname" --argjson grants "$grants" \
            '{id: $id, name: $name, access_grants: $grants}')
          if ! curl -sf -X POST -H "$AUTH" -H 'Content-Type: application/json' \
                 -d "$body" "$API/api/v1/models/model/access/update" >/dev/null; then
            echo "Grant für $mid konnte nicht gesetzt werden" >&2
            continue
          fi

          # Schritt 2: System-Prompt und vision-Fähigkeit. Zwei Aufrufe, weil
          # /model/access/update ausschließlich Grants kennt und /model/update einen
          # bestehenden Eintrag braucht — den erst Schritt 1 anlegt.
          # ⚠️ access_grants MUSS hier mitgeschickt werden: /model/update setzt die
          # Grant-Liste ebenfalls und würde sie sonst leeren.
          sysprompt=$(printf '%s' "$entry" | jq -r .system)
          vision=$(printf '%s' "$entry" | jq -r .vision)
          # meta.toolIds: die Web-UI aktiviert diese Tool-Server beim Modellwechsel von
          # selbst. Der Server selbst kommt aus TOOL_SERVER_CONNECTIONS (Env), hier wird
          # nur die Zuordnung Modell → Server gesetzt.
          tools=$(printf '%s' "$entry" | jq -c .tools)
          body2=$(jq -nc --arg id "$mid" --arg name "$mname" --arg sys "$sysprompt" \
                        --argjson vision "$vision" --argjson grants "$grants" \
                        --argjson tools "$tools" '{
            id: $id, name: $name, is_active: true,
            meta: {
              description: "verwaltet von modules/openwebui.nix",
              capabilities: { vision: $vision, web_search: true, code_interpreter: true },
              # defaultFeatureIds: die Web-UI schaltet diese Regler beim Modellwechsel von
              # selbst EIN (Chat.svelte prüft capabilities + Server-Feature + Nutzerrecht).
              # Ohne das sind Websuche und Interpreter da, aber in jedem neuen Chat aus.
              defaultFeatureIds: [ "web_search", "code_interpreter" ],
              toolIds: $tools
            },
            params: { system: $sys },
            access_grants: $grants }')
          if curl -sf -X POST -H "$AUTH" -H 'Content-Type: application/json' \
               -d "$body2" "$API/api/v1/models/model/update" >/dev/null; then
            echo "gating ok: $mid -> $(printf '%s' "$entry" | jq -r '.groups | join(",")') (vision=$vision, tools=$tools, System-Prompt gesetzt)"
          else
            echo "System-Prompt/vision für $mid konnte nicht gesetzt werden (Grants stehen)" >&2
          fi
        done

        # Widerruf (modelRevocations): den DB-Eintrag löschen, nicht bloß die Grants
        # leeren. `/model/delete` nimmt {"id": …} im Body und antwortet 401, wenn es
        # den Eintrag nicht (mehr) gibt — das ist der Soll-Zustand, kein Fehler.
        # Läuft NACH der Grant-Schleife, damit ein Modell, das versehentlich in
        # beiden Listen steht, am Ende widerrufen ist und nicht sichtbar bleibt.
        for mid in ${lib.escapeShellArgs modelRevocations}; do
          code=$(curl -s -o /dev/null -w '%{http_code}' -X POST -H "$AUTH" \
                   -H 'Content-Type: application/json' \
                   -d "$(jq -nc --arg id "$mid" '{id: $id}')" \
                   "$API/api/v1/models/model/delete")
          case "$code" in
            200) echo "revoke ok: $mid — DB-Eintrag gelöscht, damit nur noch für Admins sichtbar" ;;
            401|404) echo "revoke: $mid hat keinen DB-Eintrag (Soll-Zustand)" ;;
            *) echo "revoke FEHLGESCHLAGEN für $mid (HTTP $code)" >&2 ;;
          esac
        done

        exec sleep infinity
      '';

      env = {
        WEBUI_URL = webuiOrigin;
        DATA_DIR = "/data";
        HOME = "/data";
        # torch ruft getpass.getuser(); ohne passwd-Eintrag für uid 1000 stirbt der Start.
        # getpass liest USER/LOGNAME vor dem pwd-Lookup — sauberer als ein /etc/passwd im Image.
        USER = "open-webui";
        LOGNAME = "open-webui";
        # Ohne das steht CORS_ALLOW_ORIGIN auf "*" (open-webui warnt selbst beim Start).
        CORS_ALLOW_ORIGIN = webuiOrigin;
        # `dev` (Default) stellt /docs + /openapi.json OHNE Auth öffentlich bereit.
        ENV = "prod";
        # STATIC_DIR bewusst NICHT setzen: bricht PDF-Export und /static/swagger-ui/* (Assets
        # liegen nur im Paket-Default). HF_HOME liest huggingface_hub → Downloads in die PVC.
        HF_HOME = "/data/hf";

        # Ohne beide liest OpenWebUI die Env nach dem 1. Start NICHT mehr (Settings in webui.db).
        ENABLE_PERSISTENT_CONFIG = "False";
        ENABLE_OAUTH_PERSISTENT_CONFIG = "False";

        OPENID_PROVIDER_URL = "${idmOrigin}/oauth2/openid/open-webui/.well-known/openid-configuration";
        OPENID_REDIRECT_URI = "${webuiOrigin}/oauth/oidc/callback";
        OAUTH_CLIENT_ID = "open-webui";
        # kanidm erzwingt PKCE; mit S256 ist allowInsecureClientDisablePkce unnötig.
        OAUTH_CODE_CHALLENGE_METHOD = "S256";
        OAUTH_SCOPES = "openid email profile groups";
        OAUTH_PROVIDER_NAME = "Kanidm";
        ENABLE_OAUTH_SIGNUP = "True";
        ENABLE_SIGNUP = "False";
        # Nur mit verifizierten Mails sicher — hier bewusst aus.
        OAUTH_MERGE_ACCOUNTS_BY_EMAIL = "False";
        # ⚠️ MUSS "False" bleiben: solange 0 Nutzer in der DB stehen, macht `/auths/signup` den
        # ersten Nutzer zum Admin — ENABLE_SIGNUP und DEFAULT_USER_ROLE greifen dafür NICHT.
        # Notfallzugang bei hängendem kanidm: temporär "True" + Deploy, nicht offen lassen.
        ENABLE_LOGIN_FORM = "False";

        ENABLE_OAUTH_ROLE_MANAGEMENT = "True";
        OAUTH_ROLES_CLAIM = "owui_roles";
        OAUTH_ADMIN_ROLES = "openwebui-admins";
        OAUTH_ALLOWED_ROLES = "openwebui-admins,openwebui-users";
        ENABLE_OAUTH_GROUP_MANAGEMENT = "True";
        # Plural; der Singular geht nur noch über einen Legacy-Fallback.
        OAUTH_GROUPS_CLAIM = "owui_roles";
        ENABLE_OAUTH_GROUP_CREATION = "True";
        # Explizit: bei leerem owui_roles-Claim nimmt open-webui still DEFAULT_USER_ROLE.
        DEFAULT_USER_ROLE = "pending";
        # Bleibt AUS: der Modell-Gating-Sidecar signiert sich ein Admin-JWT mit WEBUI_SECRET_KEY,
        # es gibt also keinen API-Key, der abfließen könnte.
        ENABLE_API_KEYS = "False";
        # MUSS False bleiben: True gibt jedem Zugriff auf jedes Modell und macht das
        # Modell-Gating wirkungslos.
        BYPASS_MODEL_ACCESS_CONTROL = "False";

        # X-OpenWebUI-User-*-Header an Tool-Server: der BrickLink-MCP wählt daran den Default-Shop
        # (mschuett → SteinAberFein, mberger → dinoland). Empfänger nur eigene Dienste hinter CNP + Bearer.
        ENABLE_FORWARD_USER_INFO_HEADERS = "True";

        # Reihenfolge MUSS index-gleich zu OPENAI_API_KEYS im Secret sein (Index 0/1/2);
        # meridian braucht keinen echten Key, bekommt aber einen Platzhalter.
        OPENAI_API_BASE_URLS = "https://openrouter.ai/api/v1;https://llm.collana.com/v1;http://meridian.chat.svc.cluster.local:3456/v1";
        # prefix_id nur für collana (sonst bloß „general"/„coding" zwischen den OpenRouter-Modellen;
        # meridians IDs heißen schon `claude-…`). ⚠️ Der Prefix ist Teil der Modell-ID: ändert er
        # sich, zeigen Grants und gespeicherte Chats ins Leere.
        OPENAI_API_CONFIGS = builtins.toJSON {
          "1".prefix_id = "collana";
        };
        ENABLE_OLLAMA_API = "False";

        # Qdrant (modules/qdrant.nix) trägt RAG-Dokumente UND Memories. ⚠️ Ein Wechsel migriert NICHT.
        VECTOR_DB = "qdrant";
        QDRANT_URI = "http://qdrant.chat.svc.cluster.local:6333";
        QDRANT_ON_DISK = "True";
        # Eine Collection pro Nutzer-Scope: ein Filter-Fehler liefert so keine fremden Treffer.
        ENABLE_QDRANT_MULTITENANCY_MODE = "True";

        # BACKGROUND_REVIEW (upstream aus): das Modell räumt sein Gedächtnis auf statt nur anzuhäufen.
        # Char-Limits über dem Default (2000), der nach wenigen Wochen voll ist.
        ENABLE_MEMORIES = "True";
        ENABLE_MEMORY_SYSTEM_CONTEXT = "True";
        ENABLE_MEMORY_BACKGROUND_REVIEW = "True";
        # 1 statt upstream 10: das Intervall ist nur Kostenbremse — bei > 1 wird in kurzen Chats
        # gar nicht nachgedacht. Preis: ein Zusatzaufruf pro Antwort auf dem Chat-Modell (zählt
        # gegen das Abo, verzögert die Antwort nicht).
        MEMORIES_REVIEW_INTERVAL_TURNS = "1";
        MEMORIES_USER_CHAR_LIMIT = "8000";
        MEMORIES_CONTEXT_CHAR_LIMIT = "4000";
        USER_PERMISSIONS_FEATURES_MEMORIES = "True";

        # Upstream schon True; explizit, weil die Env die einzige Quelle ist.
        ENABLE_CODE_EXECUTION = "True";
        ENABLE_CODE_INTERPRETER = "True";

        # jupyter statt pyodide (läuft im Browser: keine PDF-Bibliotheken, Dateien unerreichbar).
        # ⚠️ OpenWebUI injiziert beim jupyter-Motor KEINE Dateien; die Sandbox mountet deshalb
        # die open-webui-PVC lesend unter /mnt/uploads.
        CODE_EXECUTION_ENGINE = "jupyter";
        CODE_INTERPRETER_ENGINE = "jupyter";
        CODE_EXECUTION_JUPYTER_URL = sandboxUrl;
        CODE_INTERPRETER_JUPYTER_URL = sandboxUrl;
        CODE_EXECUTION_JUPYTER_AUTH = "token";
        CODE_INTERPRETER_JUPYTER_AUTH = "token";
        # 300 s statt 60 s Default: PDF-Rendering und große Exporte brauchen länger.
        CODE_EXECUTION_JUPYTER_TIMEOUT = "300";
        CODE_INTERPRETER_JUPYTER_TIMEOUT = "300";

        # Ersetzt den Standardprompt, der eine Browser-Umgebung (pyodide) beschreibt.
        CODE_INTERPRETER_PROMPT_TEMPLATE = ''
          #### Code Interpreter

          Du hast einen Python-Interpreter über: `<code_interpreter type="code" lang="python"></code_interpreter>`

          - Der Code läuft in einem Jupyter-Kernel auf dem Server, nicht im Browser.
          - **Code MUSS in den XML-Tags stehen**, danach hörst du auf zu schreiben. Ohne
            die Tags wird nichts ausgeführt. Keine ``` innerhalb der Tags.
          - **Immer ausdrücklich ausgeben** (print, display) — implizite Ergebnisse
            werden nicht angezeigt.
          - Nach dem Ergebnis: kurze Einordnung, keine Wiederholung des Codes.

          ##### Dateien

          - **Hochgeladene Dateien liegen LESEND unter `/mnt/uploads/`.** Die Namen
            haben die Form `<id>_<originalname>`; mit
            `sorted(os.listdir('/mnt/uploads'), key=lambda n: os.path.getmtime('/mnt/uploads/'+n))[-5:]`
            findest du die neuesten. Dieses Verzeichnis ist nicht beschreibbar.
          - **Eigene Ergebnisse schreibst du nach `/data/workspace/`.** Nur von dort
            gibt es Download-Links.
          - Einen Link holst du über das BrickLink-Tool `workspace_link` mit dem
            Dateinamen; `workspace_list` zeigt, was da liegt. Den Link gibst du dem
            Nutzer unverändert weiter — er läuft nach einer Stunde ab.
          - Das Arbeitsverzeichnis bleibt über Ausführungen und Neustarts erhalten.

          ##### Bibliotheken

          Vorhanden: pypdf, pikepdf, pdfplumber, pymupdf (fitz), reportlab, pandas,
          numpy, matplotlib, openpyxl, python-docx, PIL, lxml, bs4, requests.

          **Nachinstallieren ist nicht möglich** (unveränderliches nix-Environment) —
          fehlt etwas, sag es und löse es mit dem Vorhandenen. Für PDF-Formulare:
          `pypdf` liest und schreibt AcroForm-Felder, `pymupdf` rendert und kann
          Textblöcke setzen, `pikepdf` ist für strukturelle Reparaturen da.
        '';
        USER_PERMISSIONS_FEATURES_CODE_INTERPRETER = "True";
        USER_PERMISSIONS_FEATURES_WEB_SEARCH = "True";

        # `<query>` und `format=json` sind Pflicht — ohne json antwortet SearXNG mit 403.
        ENABLE_WEB_SEARCH = "True";
        WEB_SEARCH_ENGINE = "searxng";
        SEARXNG_QUERY_URL = "http://searxng.chat.svc.cluster.local:8080/search?q=<query>&format=json";
        SEARXNG_LANGUAGE = "de-DE";
        WEB_SEARCH_RESULT_COUNT = "5";
        WEB_SEARCH_CONCURRENT_REQUESTS = "5";

        # Upload MUSS an sein: auch eingefügte Screenshots laufen über den Upload-Pfad.
        USER_PERMISSIONS_CHAT_FILE_UPLOAD = "True";
        # Embeddings über OpenRouter: der Default (lokales SentenceTransformers) kostet ~1 GB RAM
        # plus HF-Download; collana liefert auf /v1/embeddings 404.
        RAG_EMBEDDING_ENGINE = "openai";
        RAG_OPENAI_API_BASE_URL = "https://openrouter.ai/api/v1";
        RAG_EMBEDDING_MODEL = "openai/text-embedding-3-small";
        # Hybrid-Suche bräuchte einen Reranker im Pod — dafür ist kein RAM übrig.
        ENABLE_RAG_HYBRID_SEARCH = "False";

        # open-webui liest selbst keine Telemetrie-Variable; DO_NOT_TRACK gilt für Drittbibliotheken.
        DO_NOT_TRACK = "True";
      };
    in
    {
      assertions = [
        {
          assertion =
            (lib.sort (a: b: a < b) (map (m: m.id) modelGrants.openwebui-limited))
            == (lib.sort (a: b: a < b) chatSpec.limitedModelIds);
          message = "modelGrants.openwebui-limited und chatSpec.limitedModelIds sind auseinandergelaufen — beide in modules/openwebui.nix angleichen.";
        }
        {
          # Sonst schaltet der Sidecar das Modell bei jedem Pod-Start an und wieder aus.
          assertion =
            lib.intersectLists modelRevocations (map (m: m.id) modelGrants.openwebui-limited) == [ ];
          message = "chatSpec.revokedModelIds und modelGrants.openwebui-limited überschneiden sich — ein widerrufenes Modell darf keinen Grant haben.";
        }
      ];

      age.secrets.openwebui-oidc-secret.file = ../secrets/openwebui-oidc-secret.age;
      age.secrets.openwebui-secret-key.file = ../secrets/openwebui-secret-key.age;
      # Dieselbe Datei prüft qdrant serverseitig (modules/qdrant.nix).
      age.secrets.qdrant-api-key.file = ../secrets/qdrant-api-key.age;
      # Welt-übergreifende LLM-Keys aus nix-config/base/secrets/ (netcup ist dort Recipient).
      age.secrets.openrouter-develappers.file =
        inputs.nix-config + "/base/secrets/openrouter-develappers.age";
      age.secrets.collana-auth-token.file = inputs.nix-config + "/base/secrets/collana-auth-token.age";
      age.secrets.github-mcp-oauth-secret.file = ../secrets/github-mcp-oauth-secret.age;
      # bricklink-mcp-bearer wird NICHT hier deklariert, sondern in modules/bricklink-mcp.nix:
      # openwebui.nix setzt voraus, dass das Modul am selben Host importiert ist.

      # Über Dateien statt --from-literal, damit kein Secret in argv landet; printf '%s' statt cat,
      # weil ein \n in OPENAI_API_KEYS die Authorization-Header bricht.
      systemd.services.open-webui-secrets = lib.mkIf (config.services.k3s.role == "server") {
        description = "chat/open-webui-secrets aus agenix rendern";
        after = [ "k3s.service" ];
        requires = [ "k3s.service" ];
        wantedBy = [ "multi-user.target" ];
        path = [
          config.services.k3s.package
          pkgs.coreutils
          pkgs.gnugrep
          # jq baut TOOL_SERVER_CONNECTIONS: printf ergäbe bei Sonderzeichen im Token still kaputtes JSON.
          pkgs.jq
        ];
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          RuntimeDirectory = "open-webui-secrets"; # statt PrivateTmp, siehe k3s.nix
          # Ohne Restart bliebe ein Fehlschlag (k3s-Kaltstart länger als die Warteschleife) endgültig.
          Restart = "on-failure";
          RestartSec = 15;
        };
        # OHNE das läuft der oneshot (RemainAfterExit, Unit kennt nur Pfade) nach einem
        # Secret-Wechsel NIE wieder — das k8s-Secret behielte den ALTEN Wert.
        restartTriggers = [ secretsChecksum ];
        script = ''
          set -euo pipefail
          ready=""
          for _ in $(seq 1 60); do
            if k3s kubectl get ns chat >/dev/null 2>&1; then ready=yes; break; fi
            sleep 2
          done
          if [ -z "$ready" ]; then
            echo "Namespace chat kam in 120s nicht — Unit scheitert absichtlich (Restart=on-failure)" >&2
            exit 1
          fi

          tmp=$(mktemp -d -p "$RUNTIME_DIRECTORY")
          trap 'rm -rf "$tmp"' EXIT
          # Index-gleich zu OPENAI_API_BASE_URLS: openrouter;collana;meridian.
          # Der dritte Wert ist bewusst ein Platzhalter — meridian authentifiziert über das
          # Claude Code SDK, prüft aber wie jede OpenAI-API einen Authorization-Header.
          printf '%s;%s;%s' \
            "$(cat ${config.age.secrets.openrouter-develappers.path})" \
            "$(cat ${config.age.secrets.collana-auth-token.path})" \
            "meridian-local-no-key" > "$tmp/OPENAI_API_KEYS"
          printf '%s' "$(cat ${config.age.secrets.openwebui-secret-key.path})" > "$tmp/WEBUI_SECRET_KEY"
          # Separater Key für die Embeddings: OpenWebUI liest für RAG NICHT aus
          # OPENAI_API_KEYS, sondern aus RAG_OPENAI_API_KEY. Gleicher Wert wie Index 0.
          printf '%s' "$(cat ${config.age.secrets.openrouter-develappers.path})" > "$tmp/RAG_OPENAI_API_KEY"
          printf '%s' "$(cat ${config.age.secrets.qdrant-api-key.path})" > "$tmp/QDRANT_API_KEY"
          printf '%s' "$(cat ${config.age.secrets.openwebui-oidc-secret.path})" > "$tmp/OAUTH_CLIENT_SECRET"
          # Token des Jupyter-Kernels. Dieselbe agenix-Datei, die auch der
          # Sandbox-Container benutzt — deklariert wird sie in modules/bricklink-mcp.nix.
          printf '%s' "$(cat ${config.age.secrets.bricklink-sandbox-token.path})" \
            > "$tmp/CODE_EXECUTION_JUPYTER_AUTH_TOKEN"
          cp "$tmp/CODE_EXECUTION_JUPYTER_AUTH_TOKEN" "$tmp/CODE_INTERPRETER_JUPYTER_AUTH_TOKEN"

          # TOOL_SERVER_CONNECTIONS gehört ins SECRET, nicht in die ConfigMap: das Feld
          # `key` IST der Bearer-Token des MCP. `jq -j` (kein Newline) — ein \n in einer
          # Env-Var wäre hier zwar nur kosmetisch, aber die gleiche Falle wie bei
          # OPENAI_API_KEYS, und json.loads würde bei einem abgeschnittenen Wert scheitern.
          jq -j -n --arg url ${lib.escapeShellArg toolServerUrl} \
                   --arg id ${lib.escapeShellArg toolServerId} \
                   --arg key "$(cat ${config.age.secrets.bricklink-mcp-bearer.path})" \
                   --argjson mail ${lib.escapeShellArg (builtins.toJSON mailToolServers)} \
                   --arg mailKey "$(cat ${config.age.secrets.mail-mcp-bearer.path})" \
                   --arg githubUrl ${lib.escapeShellArg githubToolServerUrl} \
                   --arg githubId ${lib.escapeShellArg githubToolServerId} \
                   --arg githubClientId ${lib.escapeShellArg githubOauthClientId} \
                   --arg githubScope ${lib.escapeShellArg githubOauthScope} \
                   --arg githubClientSecret "$(cat ${config.age.secrets.github-mcp-oauth-secret.path})" '[{
            url: $url,
            path: "",
            type: "mcp",
            auth_type: "bearer",
            key: $key,
            config: {
              enable: true,
              access_grants: [ { principal_type: "user", principal_id: "*", permission: "read" } ]
            },
            info: {
              id: $id,
              name: "BrickLink",
              description: "Bestellungen, Nachrichten, Bewertungen, Inventar, Katalog und Preis-Guide des eigenen BrickLink-Stores. Schreibend nur: gepackt melden, versendet melden (mit Sendungsnummer), Feedback, Versandmail."
            }
          },{
            url: $githubUrl,
            path: "",
            type: "mcp",
            auth_type: "oauth_2.1_static",
            config: {
              enable: true,
              # LEER = privat, nur Admin (mberger). Siehe githubToolServerId oben.
              access_grants: []
            },
            info: {
              id: $githubId,
              name: "GitHub",
              description: "GitHubs offizieller MCP: Repositories, Issues, Pull Requests, Code-Suche, Actions. Arbeitet mit dem eigenen GitHub-Konto (einmalige Anmeldung im Browser).",
              oauth_client_id: $githubClientId,
              oauth_client_secret: $githubClientSecret,
              oauth_scope: $githubScope
            }
          }] + ($mail | map({
            url: .url,
            path: "",
            type: "mcp",
            auth_type: "bearer",
            key: $mailKey,
            config: {
              enable: true,
              access_grants: [ { principal_type: "user", principal_id: "*", permission: "read" } ]
            },
            info: { id: .id, name: .name, description: .description }
          }))' > "$tmp/TOOL_SERVER_CONNECTIONS"

          out=$(k3s kubectl create secret generic open-webui-secrets -n chat \
            --from-file="$tmp/OPENAI_API_KEYS" \
            --from-file="$tmp/WEBUI_SECRET_KEY" \
            --from-file="$tmp/RAG_OPENAI_API_KEY" \
            --from-file="$tmp/QDRANT_API_KEY" \
            --from-file="$tmp/OAUTH_CLIENT_SECRET" \
            --from-file="$tmp/TOOL_SERVER_CONNECTIONS" \
            --from-file="$tmp/CODE_EXECUTION_JUPYTER_AUTH_TOKEN" \
            --from-file="$tmp/CODE_INTERPRETER_JUPYTER_AUTH_TOKEN" \
            --dry-run=client -o yaml | k3s kubectl apply -f -)
          echo "$out"

          # Beide Deployments lesen das Secret NUR beim Containerstart (envFrom bzw. der
          # Volume-Mount des provision-Containers). Nur bei 'configured'/'created', nicht bei
          # 'unchanged' — sonst würde jeder Boot beide Pods neu starten. Muster wie
          # modules/sealed-secrets.nix.
          #
          # ⚠️ REIHENFOLGE: kanidm ZUERST und mit Warten. kanidm-provision SETZT das
          # Basic-Secret beim Pod-Start; startet open-webui vorher mit dem neuen Wert,
          # während kanidm noch den alten kennt, ist SSO kaputt — und zwar lautlos, weil
          # kanidms eigene Annotation danach schon zum neuen Stand passt und nie wieder rollt.
          if ! echo "$out" | grep -q 'unchanged'; then
            echo "Secret geändert → kanidm zuerst (setzt das Basic-Secret), dann open-webui"
            k3s kubectl -n chat rollout restart deploy/kanidm || true
            k3s kubectl -n chat rollout status deploy/kanidm --timeout=180s || \
              echo "WARNUNG: kanidm-Rollout nicht bestätigt — open-webui wird trotzdem neu gestartet" >&2
            k3s kubectl -n chat rollout restart deploy/open-webui || true
          fi
        '';
      };

      services.k3s.manifests = lib.mkIf (config.services.k3s.role == "server") {
        openwebui.content = [
          {
            apiVersion = "v1";
            kind = "ConfigMap";
            metadata = {
              name = "open-webui-env";
              namespace = "chat";
            };
            data = env;
          }
          {
            apiVersion = "v1";
            kind = "PersistentVolumeClaim";
            metadata = {
              name = "open-webui-data";
              namespace = "chat";
            };
            spec = {
              accessModes = [ "ReadWriteOnce" ];
              resources.requests.storage = "5Gi";
            };
          }
          {
            apiVersion = "apps/v1";
            kind = "Deployment";
            metadata = {
              name = "open-webui";
              namespace = "chat";
            };
            spec = {
              replicas = 1;
              strategy.type = "Recreate";
              selector.matchLabels.app = "open-webui";
              template = {
                metadata = {
                  labels.app = "open-webui";
                  annotations = {
                    # `envFrom` liest nur beim Containerstart — ohne diese Annotationen liefe
                    # der Pod nach einer Env-/Secret-Änderung lautlos mit alten Werten weiter.
                    "checksum/env" = builtins.hashString "sha256" (builtins.toJSON env);
                    "checksum/secrets" = secretsChecksum;
                    # velero-Hook: konsistente sqlite-Kopie, sonst sichert kopia eine LAUFENDE DB.
                    "pre.hook.backup.velero.io/container" = "open-webui";
                    "pre.hook.backup.velero.io/command" =
                      ''["/bin/sqlite3","/data/webui.db",".backup /data/webui-backup.db"]'';
                  };
                };
                spec = {
                  # Recreate + 1 Replica (sqlite, RWO-PVC) macht eine Rollout-Lücke unvermeidbar.
                  # Damit laufende Antworten nicht abreißen, nimmt preStop den Pod aus den Endpoints;
                  # uvicorn lässt sie fertig laufen. Grace-Period > Dauer einer langen Antwort.
                  terminationGracePeriodSeconds = 300;
                  securityContext = {
                    runAsUser = 1000;
                    runAsGroup = 1000;
                    fsGroup = 1000;
                  };
                  volumes = [
                    {
                      name = "data";
                      persistentVolumeClaim.claimName = "open-webui-data";
                    }
                    {
                      name = "tmp";
                      emptyDir = { };
                    }
                  ];
                  containers = [
                    {
                      name = "open-webui";
                      image = img.image;
                      imagePullPolicy = "IfNotPresent";
                      ports = [ { containerPort = 8080; } ];
                      # Drain-Fenster vor SIGTERM (s. terminationGracePeriodSeconds).
                      lifecycle.preStop.exec.command = [
                        "/bin/sleep"
                        "10"
                      ];
                      envFrom = [
                        { configMapRef.name = "open-webui-env"; }
                        { secretRef.name = "open-webui-secrets"; }
                      ];
                      volumeMounts = [
                        {
                          name = "data";
                          mountPath = "/data";
                        }
                        {
                          name = "tmp";
                          mountPath = "/tmp";
                        }
                      ];
                      readinessProbe = {
                        # /ready statt /health: /health antwortet sofort, /ready prüft
                        # startup_complete UND die DB-Verbindung.
                        httpGet = {
                          path = "/ready";
                          port = 8080;
                        };
                        initialDelaySeconds = 20;
                        periodSeconds = 10;
                        failureThreshold = 12;
                      };
                      # Ruhebedarf ~613Mi: ein Request darunter macht den Pod zum ersten
                      # Eviction-Kandidaten; 1Gi Limit ließe für PDF-Export keine Luft.
                      resources = {
                        requests = {
                          cpu = "100m";
                          memory = "768Mi";
                        };
                        limits.memory = "1536Mi";
                      };
                    }
                    {
                      name = "gating";
                      image = img.image;
                      imagePullPolicy = "IfNotPresent";
                      command = [
                        "/bin/bash"
                        "-ec"
                        gatingScript
                      ];
                      # Nur der Signing-Key, nicht das ganze Secret: der Sidecar hat keinen
                      # Grund, OPENAI_API_KEYS oder das OAuth-Secret zu sehen.
                      env = [
                        {
                          name = "WEBUI_SECRET_KEY";
                          valueFrom.secretKeyRef = {
                            name = "open-webui-secrets";
                            key = "WEBUI_SECRET_KEY";
                          };
                        }
                      ];
                      volumeMounts = [
                        {
                          name = "data";
                          mountPath = "/data";
                          readOnly = true;
                        }
                        {
                          name = "tmp";
                          mountPath = "/tmp";
                        }
                      ];
                      resources = {
                        requests = {
                          cpu = "10m";
                          memory = "32Mi";
                        };
                        limits.memory = "128Mi";
                      };
                    }
                  ];
                };
              };
            };
          }
          {
            apiVersion = "v1";
            kind = "Service";
            metadata = {
              name = "open-webui";
              namespace = "chat";
            };
            spec = {
              selector.app = "open-webui";
              ports = [
                {
                  name = "http";
                  port = 8080;
                  targetPort = 8080;
                }
              ];
            };
          }
          {
            apiVersion = "gateway.networking.k8s.io/v1";
            kind = "HTTPRoute";
            metadata = {
              name = "chat-steinaberfein-de";
              namespace = "chat";
            };
            spec = {
              # sectionName: NUR an den HTTPS-Listener, sonst hinge die Route auch am
              # `http`-Listener (Session-Cookies per Plaintext).
              parentRefs = [
                {
                  name = "main";
                  namespace = "default";
                  kind = "Gateway";
                  sectionName = "https-chat";
                }
              ];
              hostnames = [ "chat.steinaberfein.de" ];
              rules = [
                {
                  backendRefs = [
                    {
                      name = "open-webui";
                      port = 8080;
                    }
                  ];
                }
              ];
            };
          }
          {
            # :80 → 301 auf HTTPS. Kollidiert NICHT mit dem ACME-HTTP-01-Solver: dessen
            # exakter Pfad gewinnt die Gateway-API-Präzedenz gegen dieses Prefix-`/`.
            apiVersion = "gateway.networking.k8s.io/v1";
            kind = "HTTPRoute";
            metadata = {
              name = "chat-steinaberfein-de-redirect";
              namespace = "chat";
            };
            spec = {
              parentRefs = [
                {
                  name = "main";
                  namespace = "default";
                  kind = "Gateway";
                  sectionName = "http";
                }
              ];
              hostnames = [ "chat.steinaberfein.de" ];
              rules = [
                {
                  filters = [
                    {
                      type = "RequestRedirect";
                      requestRedirect = {
                        scheme = "https";
                        statusCode = 301;
                      };
                    }
                  ];
                }
              ];
            };
          }
        ];
      };
    };
}

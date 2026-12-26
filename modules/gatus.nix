{ inputs, self, ... }:
{
  # Gatus steht bewusst außerhalb des überwachten Fehlerbereichs (Cluster, NAS,
  # Mac). Kern sind `external-endpoints` mit `heartbeat`: ausbleibender Push = Alarm.
  #
  # Keine aktiven Checks ins Heimnetz: netcup ins netbird-Mesh zu holen (Setup-Key,
  # Masquerade Pod → `wt0`) brächte nichts, was ein Heartbeat nicht liefert.
  #
  # Chat-Backends nicht direkt prüfen: ihre CiliumNetworkPolicies lassen nur
  # open-webui zu (chat-e2e deckt sie ab). Direkt im Cluster geprüft wird nur, was
  # weder Policy noch öffentlichen Weg hat; Öffentliches läuft übers Gateway.
  #
  # Öffentliche Checks entstehen aus jedem HTTPS-Listener am Gateway default/main
  # (Sidecar `discovery`; Listener kommen auch aus ArgoCD), hier stehen nur
  # Abweichungen. Ein entfernter Listener verschwindet still von der Seite: gewollt.
  perSystem =
    { pkgs, system, ... }:
    {
      packages.gatus-image =
        let
          pkgsSnap = import inputs.nixpkgs {
            inherit system;
            overlays = [ inputs.nix-snapshotter.overlays.default ];
          };
          root = pkgs.buildEnv {
            name = "gatus-root";
            paths = [
              pkgs.gatus
              pkgs.cacert
              pkgs.coreutils
              pkgs.bashInteractive
            ];
            pathsToLink = [
              "/bin"
              "/etc"
            ];
          };
        in
        pkgsSnap.nix-snapshotter.buildImage {
          name = "gatus";
          resolvedByNix = true;
          copyToRoot = [ root ];
          config = {
            entrypoint = [ "/bin/gatus" ];
            env = [
              "PATH=/bin"
              "SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"
              # Verzeichnis, nicht Datei: statische Config (ConfigMap unter
              # /config/static) + discovered.yaml vom Sidecar.
              "GATUS_CONFIG_PATH=/config"
            ];
          };
        };

      # Schreibt /out/discovered.yaml als JSON (ist gültiges YAML).
      packages.gatus-discovery-image =
        let
          pkgsSnap = import inputs.nixpkgs {
            inherit system;
            overlays = [ inputs.nix-snapshotter.overlays.default ];
          };
          program = pkgs.writeText "gatus-discovery.jq" ''
            ($cfg[0]) as $c
            | [ .spec.listeners[]
                | select(.protocol == "HTTPS")
                | .hostname // empty
                | select(startswith("*") | not) ]
            | unique
            | map(select(. as $h | $c.exclude | any(. == $h) | not))
            | map(. as $h | ($c.overrides[$h] // {}) as $o | ($o.name // $h) as $n | {
                name: $n,
                group: ($o.group // $c.group),
                url: ("https://" + $h + ($o.path // "/")),
                interval: ($o.interval // $c.interval),
                conditions: (($o.conditions // $c.conditions) + $c.extraConditions)
              }
              + (if $o.alert == false then {} else
                  { alerts: [ { type: "ntfy", description: ($n + " (https://" + $h + ") antwortet nicht") } ] } end)
              + (if $o.client then { client: $o.client } else {} end))
            | { endpoints: . }
          '';
          discovery = pkgs.writeShellApplication {
            name = "gatus-discovery";
            runtimeInputs = [
              pkgs.curl
              pkgs.jq
              pkgs.coreutils
            ];
            text = ''
              sa=/var/run/secrets/kubernetes.io/serviceaccount
              url="https://kubernetes.default.svc/apis/gateway.networking.k8s.io/v1/namespaces/$GATEWAY_NAMESPACE/gateways/$GATEWAY_NAME"
              out="$OUT_DIR/discovered.yaml"

              render() {
                local gw new
                gw=$(curl -sf --max-time 10 --cacert "$sa/ca.crt" \
                  -H "Authorization: Bearer $(cat "$sa/token")" "$url") \
                  || { echo "gatus-discovery: Gateway $GATEWAY_NAMESPACE/$GATEWAY_NAME nicht lesbar" >&2; return 1; }
                new=$(jq -S --slurpfile cfg "$DISCOVERY_CONFIG" -f ${program} <<<"$gw") || return 1
                # Eine leere Liste schreibt NICHT: ein Gateway mitten im
                # ArgoCD-Sync ohne Listener würde sonst alle öffentlichen Checks
                # still von der Seite nehmen. Lieber der letzte gute Stand.
                if [ "$(jq '.endpoints | length' <<<"$new")" -eq 0 ]; then
                  echo "gatus-discovery: keine HTTPS-Listener gefunden, behalte alten Stand" >&2
                  return 1
                fi
                # Nur bei echter Änderung schreiben: jede neue mtime lässt Gatus
                # alle Checks neu starten.
                if [ -f "$out" ] && [ "$(cat "$out")" = "$new" ]; then
                  return 0
                fi
                # .tmp hat keine yaml-Endung, Gatus ignoriert sie; mv ist atomar.
                printf '%s\n' "$new" > "$out.tmp"
                mv "$out.tmp" "$out"
                echo "gatus-discovery: $(jq -r '[.endpoints[].url] | join(" ")' <<<"$new")"
              }

              if [ "''${1:-}" = "--once" ]; then
                # Darf den Pod-Start nie blockieren: ohne Datei läuft Gatus mit
                # der statischen Config, der Sidecar holt den Rest nach.
                render || true
                exit 0
              fi
              while :; do
                render || true
                sleep "$INTERVAL"
              done
            '';
          };
          root = pkgs.buildEnv {
            name = "gatus-discovery-root";
            paths = [
              discovery
              pkgs.bashInteractive
              pkgs.coreutils
            ];
            pathsToLink = [ "/bin" ];
          };
        in
        pkgsSnap.nix-snapshotter.buildImage {
          name = "gatus-discovery";
          resolvedByNix = true;
          copyToRoot = [ root ];
          config = {
            entrypoint = [ "/bin/gatus-discovery" ];
            env = [ "PATH=/bin" ];
          };
        };
    };

  flake.modules.nixos.gatus =
    {
      lib,
      config,
      pkgs,
      ...
    }:
    let
      img = self.packages.${pkgs.stdenv.hostPlatform.system}.gatus-image;
      discoveryImg = self.packages.${pkgs.stdenv.hostPlatform.system}.gatus-discovery-image;

      ns = "monitoring";
      host = "status.mauritiusberger.de";
      idmOrigin = "https://idm.mauritiusberger.de";

      gateway = {
        namespace = "default";
        name = "main";
      };

      # `[STATUS] < 400`, weil Apps mit Login (grocy, paperless) auf / mit 302
      # antworten — das IST ihr gesunder Zustand.
      discoveryConfig = {
        group = "public";
        interval = "5m";
        conditions = [ "[STATUS] < 400" ];
        # Hängt an JEDEN Check, auch an Overrides: fehlt `gatewayAPI.enabled`,
        # ignoriert cert-manager die Gateway-Annotation STILL, und sonst meldet
        # das nichts. 240h Vorlauf reicht für zwei Renewal-Versuche.
        extraConditions = [ "[CERTIFICATE_EXPIRATION] > 240h" ];
        # Gatus kann sein eigenes Fehlen nicht melden.
        exclude = [ host ];
        overrides = {
          # Namen und Schlüssel public_open-webui / public_kanidm wie vor der
          # Discovery — sonst wäre der Verlauf weg.
          "chat.steinaberfein.de" = {
            name = "open-webui";
            path = "/health";
            interval = "2m";
            conditions = [
              "[STATUS] == 200"
              "[RESPONSE_TIME] < 3000"
            ];
          };
          "idm.mauritiusberger.de" = {
            name = "kanidm";
            path = "/status";
            interval = "2m";
            conditions = [ "[STATUS] == 200" ];
          };
          # LLM-Gateway: ohne Key MUSS 401 kommen – das belegt die ganze Kette bis zum NAS.
          # 502/503 = Tunnel oder NAS weg.
          "llm.mauritiusberger.de" = {
            name = "llm-gateway";
            path = "/v1/models";
            interval = "2m";
            conditions = [ "[STATUS] == 401" ];
          };
          # ghostfolio steht absichtlich auf replicas 0: sichtbar rot, aber kein
          # ntfy. Wird es wieder hochgefahren, `alert = false` entfernen.
          "ghostfolio.mauritiusberger.de" = {
            path = "/api/v1/health";
            conditions = [ "[STATUS] == 200" ];
            alert = false;
          };
        }
        # Kurz-Adressen auf Lukas' Dienste (nur ein 302 am Gateway): geprüft werden
        # Redirect + Zertifikat, nicht das fremde Ziel. Neue Kurz-Adressen hier
        # eintragen, sonst folgt der Standard-Check dem Redirect.
        //
          lib.genAttrs
            [
              "jellyfin.mauritiusberger.de"
              "seerr.mauritiusberger.de"
              "netbird.mauritiusberger.de"
            ]
            (_: {
              group = "kurz-adressen";
              client.ignore-redirect = true;
              conditions = [ "[STATUS] == 302" ];
            });
      };
      discoveryJson = builtins.toJSON discoveryConfig;

      # Einmal als initContainer (`--once`: Gatus startet gleich mit allen
      # Checks), einmal als Sidecar — gleiche Mounts.
      discoveryContainer =
        extra:
        {
          name = "discovery";
          image = discoveryImg.image;
          imagePullPolicy = "IfNotPresent";
          env = [
            {
              name = "GATEWAY_NAMESPACE";
              value = gateway.namespace;
            }
            {
              name = "GATEWAY_NAME";
              value = gateway.name;
            }
            {
              name = "DISCOVERY_CONFIG";
              value = "/discovery/discovery.json";
            }
            {
              name = "OUT_DIR";
              value = "/out";
            }
            {
              name = "INTERVAL";
              value = "60";
            }
          ];
          volumeMounts = [
            {
              name = "config";
              mountPath = "/out";
            }
            {
              name = "discovery";
              mountPath = "/discovery";
              readOnly = true;
            }
            {
              name = "kube-api";
              mountPath = "/var/run/secrets/kubernetes.io/serviceaccount";
              readOnly = true;
            }
          ];
          resources = {
            requests = {
              cpu = "5m";
              memory = "16Mi";
            };
            limits.memory = "64Mi";
          };
        }
        // extra;

      oidcSecretFile = ../secrets/gatus-oidc-secret.age;
      ntfyTopicFile = ../secrets/gatus-ntfy-topic.age;
      tokenNasFile = ../secrets/gatus-token-nas.age;
      tokenMacFile = ../secrets/gatus-token-mac.age;
      tokenClusterFile = ../secrets/gatus-token-cluster.age;
      tokenRouterFile = ../secrets/gatus-token-mschuett-router.age;
      tokenLabFile = ../secrets/gatus-token-lab.age;

      # Agent-Lab läuft auf Spot: Verdrängungen (05.–10.12.: ~2×/Tag, 6–36 min) sind
      # Normalbetrieb, ein paar Stunden Ausfall stören nicht (Mauritius 2026-12-10). Die
      # Checks auf die Spot-URL pushen deshalb erst nach so vielen Minuten Ausfall am
      # Stück; Verlauf und Status-Seite bleiben. Der Assistent sieht Gatus nur über ntfy.
      spotRuheMin = 6 * 60;

      # ⚠️ `''${VAR}` ist Gatus' eigene Env-Substitution (beim Start aus envFrom),
      # KEINE nix-Interpolation — deshalb escaped.
      configYaml = ''
        # Verlauf überlebt einen Pod-Neustart; ohne das stünde nach jedem Deploy
        # eine leere Historie da und man könnte "war das schon gestern rot?"
        # nicht beantworten.
        storage:
          type: sqlite
          path: /data/data.db

        # Die Seite listet jeden überwachten Dienst und jeden Ausfall. Das ist
        # nichts fürs offene Netz, deshalb Kanidm davor. Wer hinein darf,
        # entscheidet die scopeMap in modules/kanidm.nix (Gruppe gatus-users) —
        # NICHT `allowed-subjects` hier: eine zweite Namensliste im YAML wäre
        # eine zweite Wahrheit, die beim nächsten Nutzer vergessen wird.
        security:
          oidc:
            issuer-url: ${idmOrigin}/oauth2/openid/gatus
            redirect-url: https://${host}/authorization-code/callback
            client-id: gatus
            client-secret: ''${GATUS_OIDC_CLIENT_SECRET}
            scopes:
              - openid

        # Derselbe ntfy-Kanal, über den der NAS seinen Tagesbericht schickt.
        # Bewusst kein eigener Topic: ein zweiter Kanal wird nie geprüft und
        # verrottet still.
        alerting:
          ntfy:
            topic: ''${GATUS_NTFY_TOPIC}
            url: https://ntfy.sh
            priority: 4
            # ⚠️ default-alert liefert NUR Voreinstellungen für Alerts, die am
            # Endpoint deklariert sind (config/config.go: Merge über ep.Alerts).
            # Ohne `alerts:` am Endpoint alarmiert Gatus NIE — so lief es vom
            # 28. auf den 29.09.: sechs rote NAS-Heartbeats, keine Meldung.
            default-alert:
              enabled: true
              # 2/2 statt 1/1: ein einzelner verlorener Request um 3 Uhr nachts
              # ist kein Ausfall. Zwei hintereinander schon.
              failure-threshold: 2
              success-threshold: 2
              send-on-resolved: true

        # Schreibt der Sidecar eine kaputte discovered.yaml (z.B. doppelter
        # Endpoint-Key), läuft Gatus mit der alten Config weiter, statt beim
        # Neuladen zu panicen.
        skip-invalid-config-update: true

        # Die Checks je HTTPS-Listener am Gateway (chat, idm, grocy, …)
        # stehen NICHT hier, sondern kommen aus /config/discovered.yaml — siehe
        # Modulkopf und `discoveryConfig`. Hier nur, was die Discovery nicht
        # sehen kann.
        endpoints:
          # ── Agent-Lab (Azure Batch Spot, nix-config/lab/hosts/lab-spot) ──
          # /ping ist der unauthentifizierte Health-Pfad des oauth2-proxy vor Hermes: 200 heißt
          # Primär-Knoten, Cilium-Gateway und Zertifikat stehen. Eine Spot-Verdrängung kostet
          # ~10 min (neuer Knoten + Restore) → Alarm erst nach `spotRuheMin` am Stück.
          - name: hermes
            group: agent-lab
            url: https://hermes.mberger.lab.mauritiusberger.de/ping
            interval: 2m
            conditions:
              - "[STATUS] == 200"
              - "[CERTIFICATE_EXPIRATION] > 240h"
            alerts:
              - type: ntfy
                failure-threshold: ${toString (spotRuheMin / 2)}
                description: "Agent-Lab (Spot) seit ${toString (spotRuheMin / 60)} h nicht erreichbar – Knoten verdrängt/neu gestartet oder Gateway kaputt"

          # Kein eigener Listener, sondern ein Pfad an chat.steinaberfein.de.
          # Der Datei-Sidecar läuft im bricklink-mcp-Pod und /healthz liegt vor
          # der Signatur-Prüfung (modules/bricklink-mcp.nix) — 200 heißt also:
          # Pod lebt, Route steht. Der MCP selbst ist per Policy nur für
          # open-webui offen; den deckt chat-e2e ab.
          - name: bricklink-mcp
            group: public
            url: https://chat.steinaberfein.de/bricklink-exports/healthz
            interval: 5m
            conditions:
              - "[STATUS] == 200"
            alerts:
              - type: ntfy
                description: "bricklink-mcp: Export-Download (chat.steinaberfein.de/bricklink-exports) antwortet nicht"

          # ── alibaba-dresden.de (Restaurant-Website bei KCS/Plesk, kein Pod hier) ──
          # Erreichbarkeit von außen, Formular-API und die eigene Nutzungsstatistik „Puls“
          # (PHP + SQLite bei KCS, Quelle ~/projects/alibaba/website/src/php/puls). /api/puls
          # rechnet bei jeder Abfrage die Anomalie-Prüfungen und lässt netcup über seine IP
          # ohne Token zu (PULS_ALLOW_IPS) — kein Geheimnis beim Webhoster nötig. Je Prüfung
          # ein Endpoint, damit der Alarm seine Ursache im Namen trägt.
          - name: website
            group: alibaba-dresden.de
            url: https://alibaba-dresden.de/
            interval: 2m
            conditions:
              - "[STATUS] == 200"
              - "[BODY] == pat(*Ali Baba*)"
              - "[RESPONSE_TIME] < 4000"
              - "[CERTIFICATE_EXPIRATION] > 240h"
            alerts:
              - type: ntfy
                description: "alibaba-dresden.de antwortet nicht (KCS) – Gäste sehen keine Website"

          - name: speisekarte
            group: alibaba-dresden.de
            url: https://alibaba-dresden.de/speisekarte/
            interval: 10m
            conditions:
              - "[STATUS] == 200"
              - "[BODY] == pat(*Speisekarte*)"
            alerts:
              - type: ntfy
                description: "alibaba-dresden.de/speisekarte/ fehlt oder ist kaputt"

          # www → Hauptdomain per 301; geprüft werden Redirect und das www-Zertifikat.
          - name: www-weiterleitung
            group: alibaba-dresden.de
            url: https://www.alibaba-dresden.de/
            interval: 30m
            client:
              ignore-redirect: true
            conditions:
              - "[STATUS] == 301"
              - "[CERTIFICATE_EXPIRATION] > 240h"
            alerts:
              - type: ntfy
                description: "www.alibaba-dresden.de: Weiterleitung oder Zertifikat kaputt"

          # Die PHP-Formular-API; `config` = alibaba-app/config.env gefunden (Mail-Einstellungen).
          - name: formular-api
            group: alibaba-dresden.de
            url: https://alibaba-dresden.de/api/health
            interval: 5m
            conditions:
              - "[STATUS] == 200"
              - "[BODY].ok == true"
              - "[BODY].config == true"
            alerts:
              - type: ntfy
                description: "Reservierungsformular (PHP bei KCS) antwortet nicht oder config.env fehlt – keine Online-Anfragen"

          # DNS liegt bei KCS (ns1/ns2.kcs-netz.de), Änderungen nur per Ticket — eine
          # verschwundene oder umgebogene Adresse soll trotzdem sofort auffallen.
          - name: dns
            group: alibaba-dresden.de
            url: "1.1.1.1"
            interval: 30m
            dns:
              query-name: alibaba-dresden.de
              query-type: A
            conditions:
              - "[DNS_RCODE] == NOERROR"
              - "[BODY] == 188.40.115.103"
            alerts:
              - type: ntfy
                description: "DNS alibaba-dresden.de zeigt nicht mehr auf KCS (188.40.115.103)"

          - name: statistik
            group: alibaba-dresden.de
            url: https://alibaba-dresden.de/api/puls
            interval: 10m
            conditions:
              - "[STATUS] == 200"
              - "[BODY].db.ok == true"
              # tägliche Sicherung neben der Datenbank (alibaba-app/puls-backup, 14 Tage) jünger als 2 Tage
              - "[BODY].backup.ok == true"
            alerts:
              - type: ntfy
                description: "Nutzungsstatistik (Puls) bei KCS: antwortet nicht, Datenbank kaputt oder tägliche Sicherung ausgeblieben"

          # Dashboard-Subdomain (Plesk-Docroot alibaba-2026/public_html/stats): ohne Sitzung leitet
          # sie zu Kanidm um (302) — das beweist PHP, Datenbank und OIDC-Discovery. Dazu ihr
          # eigenes Let's-Encrypt-Zertifikat.
          - name: dashboard
            group: alibaba-dresden.de
            url: https://stats.alibaba-dresden.de/
            interval: 30m
            client:
              ignore-redirect: true
            conditions:
              - "[STATUS] == 302"
              - "[CERTIFICATE_EXPIRATION] > 240h"
            alerts:
              - type: ntfy
                description: "stats.alibaba-dresden.de: Statistik-Dashboard oder sein Zertifikat kaputt"

          # Stille: 3 h kein Seitenaufruf in den aktiven Stunden, obwohl die letzten
          # Wochen um diese Zeit welche kamen (greift erst nach 7 Tagen Daten).
          - name: besucherfluss
            group: alibaba-dresden.de
            url: https://alibaba-dresden.de/api/puls
            interval: 10m
            conditions:
              - "[BODY].traffic.ok == true"
            alerts:
              - type: ntfy
                description: "alibaba-dresden.de: seit 3 h keine Besucher, sonst um diese Zeit schon – Website oder Statistik gestört?"

          - name: ansturm
            group: alibaba-dresden.de
            url: https://alibaba-dresden.de/api/puls
            interval: 10m
            conditions:
              - "[BODY].spike.ok == true"
            alerts:
              - type: ntfy
                description: "alibaba-dresden.de: ungewöhnlich viele Aufrufe oder Bot-Zugriffe (Details: stats.alibaba-dresden.de/?v=zustand)"

          - name: js-fehler
            group: alibaba-dresden.de
            url: https://alibaba-dresden.de/api/puls
            interval: 10m
            conditions:
              - "[BODY].errors.ok == true"
            alerts:
              - type: ntfy
                description: "alibaba-dresden.de: JavaScript-Fehler bei vielen Besuchern (Details: stats.alibaba-dresden.de)"

          # Jede gescheiterte Mail ist eine verlorene Reservierung → Schwelle 1.
          - name: anfragen
            group: alibaba-dresden.de
            url: https://alibaba-dresden.de/api/puls
            interval: 10m
            conditions:
              - "[BODY].forms.ok == true"
            alerts:
              - type: ntfy
                failure-threshold: 1
                description: "alibaba-dresden.de: Reservierungs-/Anfrage-Mail scheitert – Anfragen gehen verloren (Plesk → Protokolle)"

          - name: "404"
            group: alibaba-dresden.de
            url: https://alibaba-dresden.de/api/puls
            interval: 10m
            conditions:
              - "[BODY].notfound.ok == true"
            alerts:
              - type: ntfy
                failure-threshold: 1
                description: "alibaba-dresden.de: eine Seite wird oft nicht gefunden (404) – kaputter Link?"

          # ── Azure-Lab (nix-config/lab, eigener Cluster, eigenes Gateway) ───
          # Für die Discovery unsichtbar. /ping beantwortet oauth2-proxy selbst,
          # ohne Login — der Check sagt also: VM an, Gateway und Zertifikat
          # gut, Login-Proxy lebt. Ob Hermes dahinter antwortet, sagt er NICHT;
          # dafür bräuchte es eine skip_auth_route in lab/modules/user-web.nix.
          # Die URL liegt inzwischen auf demselben Spot-Knoten wie agent-lab/hermes.
          - name: hermes-dashboard
            group: lab
            url: https://hermes.mberger.lab.mauritiusberger.de/ping
            interval: 5m
            conditions:
              - "[STATUS] == 200"
              - "[CERTIFICATE_EXPIRATION] > 240h"
            alerts:
              - type: ntfy
                failure-threshold: ${toString (spotRuheMin / 5)}
                description: "Azure-Lab: hermes.mberger.lab.mauritiusberger.de seit ${toString (spotRuheMin / 60)} h nicht erreichbar (VM, Gateway oder oauth2-proxy)"

          # ── Im Cluster, ohne öffentlichen Weg ──────────────────────────────
          # Alles hier hat KEINE NetworkPolicy, der Check weicht also nichts
          # auf (Stand 2026-10-19 verifiziert). Die Namen sagen, wer betroffen
          # ist, wenn's rot wird — postgres und redis allein sagen das nicht.
          - name: argocd
            group: cluster
            url: http://argo-cd-argocd-server.default.svc/healthz
            interval: 2m
            conditions:
              - "[STATUS] == 200"
            alerts:
              - type: ntfy
                description: "ArgoCD-Server antwortet nicht — Deploys (Website, grocy, Gateway) hängen, laufende Apps sind nicht betroffen"

          - name: postgres (paperless, ghostfolio)
            group: cluster
            url: tcp://postgres.default.svc:5432
            interval: 2m
            conditions:
              - "[CONNECTED] == true"
            alerts:
              - type: ntfy
                description: "postgres in default nicht erreichbar — paperless und ghostfolio ohne Datenbank"

          - name: redis (paperless, ghostfolio)
            group: cluster
            url: tcp://redis.default.svc:6379
            interval: 2m
            conditions:
              - "[CONNECTED] == true"
            alerts:
              - type: ntfy
                description: "redis in default nicht erreichbar — paperless-Verarbeitung und ghostfolio stehen"

          # Garage-S3 als Zwischenablage velero → NAS (modules/backup-store.nix).
          # Ohne Credentials antwortet ein gesundes Garage mit 403 + S3-XML —
          # das beweist mehr als ein offener Port.
          - name: backup-store (velero-nas-mirror)
            group: cluster
            url: http://backup-store.backup-store.svc:3900/
            interval: 5m
            conditions:
              - "[STATUS] == 403"
            alerts:
              - type: ntfy
                description: "backup-store (Garage S3) antwortet nicht — velero nas-mirror und der NAS-Pull scheitern"

          # ── NetBird (Lukas' Server, netbird.lukashirsch.de) ─────────────────
          # Pull, weil der Server öffentlich ist. Über dieses Mesh läuft der
          # Mac↔NAS-Weg von unterwegs (DEPLOY_VIA=mesh) — fällt es aus, soll das
          # nicht erst beim nächsten Deploy auffallen. restic zum NAS nutzt das
          # Mesh NICHT: der ssh-Alias `nas` zeigt fest auf die LAN-IP, Backups
          # zum NAS laufen bewusst nur zu Hause (Entscheidung 2026-09-30).
          # Die Wurzel `/` ist nur das statische Dashboard (200 auch ohne
          # Backend), deshalb die zwei Dienste, die Peers wirklich brauchen:
          #   • management: `/api/users` ohne Token → 401 mit NetBird-JSON
          #     ({"message":…,"code":401}). Der JSON-Code beweist, dass der
          #     Management-Server selbst antwortet, nicht ein Proxy-Fehler.
          #   • relay: `/relay` ohne WebSocket-Upgrade → 426.
          # Signal fehlt bewusst: reines gRPC, dafür hat Gatus keinen Check,
          # der ohne NetBirds Protokoll auskommt.
          # Stand 2026-09-29 so beobachtet. 5m statt 2m: fremder Server,
          # sparsam pollen.
          - name: management
            group: netbird
            url: https://netbird.lukashirsch.de/api/users
            interval: 5m
            conditions:
              - "[STATUS] == 401"
              - "[BODY].code == 401"
              - "[CERTIFICATE_EXPIRATION] > 240h"
            alerts:
              - type: ntfy
                description: "NetBird-Management (netbird.lukashirsch.de) antwortet nicht"

          - name: relay
            group: netbird
            url: https://netbird.lukashirsch.de/relay
            interval: 5m
            conditions:
              - "[STATUS] == 426"
              - "[BODY] == pat(*WebSocket*)"
            alerts:
              - type: ntfy
                description: "NetBird-Relay (netbird.lukashirsch.de) antwortet nicht"

        # ── Totmann-Schalter ──────────────────────────────────────────────────
        # Kein Poller kommt hier heran: der NAS steht hinter einem Speedport
        # ohne Port-Forwarding, der Mac ist mal auf, mal zu. Also pushen sie, und
        # Gatus alarmiert, wenn der Push ausbleibt.
        #
        # POST /api/v1/endpoints/<group>_<name>/external?success=true
        # Header: Authorization: Bearer <token>
        #
        # Intervall = Push-Takt plus großzügiger Puffer. Zu knapp gewählt heißt
        # Fehlalarm bei jedem verpassten Lauf, und ein Wächter, dem man nicht
        # glaubt, ist keiner.
        #
        # failure-threshold 1 bei reinen Heartbeats, aus zwei Gründen:
        #   • Ein Fehler heißt hier schon „ein ganzes Intervall kein Push“ —
        #     beim NAS vier verpasste Pushes. Das Argument „ein verlorener
        #     Request ist kein Ausfall“ ist im Intervall bereits eingepreist.
        #   • Gatus schreibt nur JEDES ZWEITE Intervall einen Fehler: beim
        #     nächsten Tick zählt sein eigenes Fehlerergebnis als „Ergebnis
        #     innerhalb des Intervalls“ (watchdog/external_endpoint.go,
        #     HasEndpointStatusNewerThan). Mit Schwelle 2 bräuchte der
        #     NAS-Alarm drei Intervalle, der restic-Alarm bis zu 90 h.
        # Effektiv alarmiert Gatus damit nach 1–2 Intervallen Stille.
        external-endpoints:
          # Agent-Lab-Primär pusht nach JEDER erfolgreichen restic-Sicherung (alle 15 min).
          # 45m = drei verpasste: Knoten weg, Restore hängt oder Sicherung kaputt.
          - name: backup
            group: agent-lab
            token: ''${GATUS_TOKEN_LAB}
            heartbeat:
              interval: 45m
            alerts:
              - type: ntfy
                failure-threshold: 1
                description: "Agent-Lab: seit 45 min keine Zustandssicherung (Primär weg oder restic kaputt)"

          # Push alle 30 s aus einem Dauerdienst auf dem NAS
          # (homelab/modules/features/nas-heartbeat.nix, intervalSec). 2m =
          # vier verpasste Pushes; Alarm 2–4 min nach dem Ausfall, auch kurze
          # Ausfälle ab ~4 min fallen sicher auf (vorher 15 min/45m: nur lange).
          # Beim Ändern beide Seiten, NAS zuerst deployen.
          - name: nas
            group: home
            token: ''${GATUS_TOKEN_NAS}
            heartbeat:
              interval: 2m
            alerts:
              - type: ntfy
                failure-threshold: 1
                description: "NAS meldet sich nicht (Push alle 30 s)"

          # Home Assistant auf dem NAS und der Velux-Rollladen-Hub (ESPHome),
          # gepusht alle 60 s von nix-config/homelab/modules/features/
          # nas-home-assistant.nix — success=false mit Grund, wenn die lokale
          # Pruefung scheitert. Schwelle 3: ein HA-Neustart beim Deploy (~1 min)
          # soll nicht klingeln. Ein toter NAS faellt schon bei home_nas auf.
          - name: home-assistant
            group: home
            token: ''${GATUS_TOKEN_NAS}
            heartbeat:
              interval: 5m
            alerts:
              - type: ntfy
                failure-threshold: 3
                description: "Home Assistant auf dem NAS antwortet nicht"
          - name: velux-rollos
            group: home
            token: ''${GATUS_TOKEN_NAS}
            heartbeat:
              interval: 5m
            alerts:
              - type: ntfy
                failure-threshold: 3
                description: "Velux-Rollladen-Hub (ESPHome) nicht erreichbar"

          # Wöchentlicher Speedport-Neustart (Mo 04:00), Nachweis vom NAS
          # (nix-config/homelab/modules/features/nas-speedport-reboot.nix): täglich
          # 10:00 success=true, solange der letzte BELEGTE Neustart ≤ 8 Tage her ist,
          # sonst success=false mit Alter → sofort Alarm. 36h = ein verpasster
          # Tagespush plus Luft; schweigt der NAS ganz, meldet ohnehin home_nas.
          - name: speedport-reboot
            group: home
            token: ''${GATUS_TOKEN_NAS}
            heartbeat:
              interval: 36h
            alerts:
              - type: ntfy
                failure-threshold: 1
                success-threshold: 1
                description: "Router (Speedport) seit über 8 Tagen nicht nachweislich neu gestartet"

          # Die beiden restic-Ziele des Macs, gepusht vom Wrapper in
          # nix-config/base/modules/restic.nix — success=true nur bei rc=0.
          # Lauf ist täglich um 03:00.
          #
          # Nur melden, worum man sich kümmern kann (Entscheidung 2026-10-03,
          # ersetzt die vom 2026-09-30 „unterwegs → ein Alarm“): Ist das Ziel
          # nicht erreichbar (unterwegs bzw. offline), überspringt der Wrapper
          # den Lauf und pusht GAR NICHTS (`probe` in restic.nix). Ein Push mit
          # success=false heißt also: Ziel war da, Backup trotzdem kaputt, und
          # alarmiert sofort. Stille alarmiert erst nach 168h; weil Gatus nur
          # jedes zweite Intervall einen Fehler schreibt (s. oben), effektiv
          # nach 7–14 Tagen. Ein Wochenende mit zugeklapptem Mac oder eine
          # kurze Reise bleiben damit still, eine Woche Funkstille nicht.
          #
          # success-threshold 1: bei einem Lauf pro Tag hieße der Default 2,
          # dass die Entwarnung erst nach ZWEI guten Tagen käme.
          - name: restic-nas
            group: backup
            token: ''${GATUS_TOKEN_MAC}
            heartbeat:
              interval: 168h
            alerts:
              - type: ntfy
                failure-threshold: 1
                success-threshold: 1
                description: "restic-Backup Mac → NAS fehlgeschlagen (Ziel erreichbar) oder seit 7+ Tagen still"

          # chat-e2e läuft per systemd-Timer auf netcup alle 15 min
          # (modules/chat-e2e.nix). Der Heartbeat macht aus dem Test einen
          # Wächter: bisher fiel ein DAUERHAFT roter Testlauf nur auf, wenn
          # jemand ins Journal sah.
          - name: chat-e2e
            group: cluster
            token: ''${GATUS_TOKEN_CLUSTER}
            heartbeat:
              interval: 45m
            # Schwelle bleibt beim Default 2: hier kommen auch gepushte ROTE
            # Testläufe an (success=false alle 15 min), und ein einzelner
            # wackliger Lauf soll nicht aufs Handy.
            alerts:
              - type: ntfy
                description: "chat-e2e rot oder ausgeblieben"

          # Stündlich von modules/bricklink-data/cluster.nix: success=true nur, wenn
          # Katalog, Shops und Preis-Guide je einen erfolgreichen Lauf jünger als
          # 26 h haben. Zustand, kein wackliger Request → Schwelle 1.
          - name: bricklink-data
            group: cluster
            token: ''${GATUS_TOKEN_CLUSTER}
            heartbeat:
              interval: 3h
            alerts:
              - type: ntfy
                failure-threshold: 1
                success-threshold: 1
                description: "bricklink-data: Tageslauf überfällig (Web-Token abgelaufen? API-Budget?) oder Pusher still"

          # ── velero (Schedules im Chart: not-just-a-developer.com,
          # deploy/chart/values.yaml) ──────────────────────────────────────
          #   daily-backup 02:00 → Azure Blob, nas-mirror 03:00 → backup-store.
          # Gepusht STÜNDLICH von modules/velero-heartbeat.nix: success=true
          # nur, wenn der letzte abgeschlossene Lauf `Completed` und jünger als
          # 26 h ist. Ein Push meldet damit beides, kaputtes Backup und
          # ausgesetzten Schedule; 3h ohne Push heißt: der Pusher (oder netcup)
          # selbst ist weg. Ein Fehlschlag ist hier kein wackliger Request,
          # sondern Zustand → Schwelle 1 in beide Richtungen.
          - name: velero-azure
            group: backup
            token: ''${GATUS_TOKEN_CLUSTER}
            heartbeat:
              interval: 3h
            alerts:
              - type: ntfy
                failure-threshold: 1
                success-threshold: 1
                description: "velero daily-backup → Azure: letzter Lauf nicht Completed, älter als 26 h, oder Pusher still"

          - name: velero-nas-mirror
            group: backup
            token: ''${GATUS_TOKEN_CLUSTER}
            heartbeat:
              interval: 3h
            alerts:
              - type: ntfy
                failure-threshold: 1
                success-threshold: 1
                description: "velero nas-mirror → backup-store: letzter Lauf nicht Completed, älter als 26 h, oder Pusher still"

          # Dritter Schritt der Kette: der NAS zieht backup-store täglich um
          # 05:00 in seine Garage (homelab/modules/features/nas-velero-mirror.nix,
          # ExecStopPost). Holt verpasste Läufe nach (Persistent), daher 30h —
          # wie maxAgeHours des Tagesberichts. Effektiv Alarm nach 30–60 h Stille.
          - name: nas-velero-pull
            group: backup
            token: ''${GATUS_TOKEN_NAS}
            heartbeat:
              interval: 30h
            alerts:
              - type: ntfy
                failure-threshold: 1
                success-threshold: 1
                description: "NAS-Pull der velero-Backups fehlgeschlagen oder seit 30+ h still"

          # Finanz-Anbindungen auf dem NAS (homelab/modules/features/nas-finance/gatus.nix), zweimal täglich gegen
          # 06:00 und 18:00 UTC, je ein Push pro Lauf: abruf = alle Anbindungen geholt, abgleich = Zielstand
          # stimmt überein. 15h = ein Takt plus Streuung und Laufzeit. Der Lauf wiederholt sich erst
          # nach 12 h und beschreibt einen Zustand → Schwelle 1 in beide Richtungen.
          - name: abruf
            group: finanzen
            token: ''${GATUS_TOKEN_NAS}
            heartbeat:
              interval: 15h
            alerts:
              - type: ntfy
                failure-threshold: 1
                success-threshold: 1
                description: "Finanz-Abruf: eine Anbindung scheitert oder seit 15+ h kein Lauf (NAS: journalctl -u finance-abruf)"
          - name: abgleich
            group: finanzen
            token: ''${GATUS_TOKEN_NAS}
            heartbeat:
              interval: 15h
            alerts:
              - type: ntfy
                failure-threshold: 1
                success-threshold: 1
                description: "Finanz-Abgleich: Buchungen nicht synchron oder seit 15+ h kein Lauf (NAS: journalctl -u finance-ff-import)"

          # Max' Router (GL-MT3000, nix-config/mschuett/hosts/mschuett-router).
          # Cron pusht alle 2 min; ein Push kommt nur an, wenn Router, LAN-Uplink
          # per Richtfunk UND der Internetanschluss der Freundin laufen. Stille
          # heißt also „Max ist offline" — welches der drei Glieder, sagt der
          # Alarm nicht (dafür bräuchte es eine Prüfung von innen).
          #
          # 10m statt 2m wie beim NAS: auf dem Router läuft watchcat und startet
          # das WAN nach 10 min ohne Internet neu. Der Alarm soll erst kommen,
          # wenn diese Selbstheilung nicht gereicht hat, nicht bei jedem
          # Funk-Aussetzer. Effektiv Alarm nach 10–20 min Stille.
          - name: router
            group: mschuett
            token: ''${GATUS_TOKEN_MSCHUETT_ROUTER}
            heartbeat:
              interval: 10m
            alerts:
              - type: ntfy
                failure-threshold: 1
                description: "Max' Router meldet sich nicht (Router, Richtfunk oder Internet der Freundin weg)"

          # Persönlicher Assistent (nix-config docs/superpowers/specs/2026-12-05-persoenlicher-assistent-design.md §4.8).
          # Macs pushen per launchd alle 5 min (base/_memwatch.sh, Rolle client) – OHNE Heartbeat: ein schlafender
          # Mac pusht nicht und soll nicht alarmieren. Der NAS pusht alle 60 s (Rolle server) mit Heartbeat.
          - name: mbp-verbindung
            group: gedaechtnis
            token: ''${GATUS_TOKEN_MAC}
            alerts:
              - type: ntfy
                failure-threshold: 2
                description: "MacBook Pro: Weg zum Gedächtnis gestört (netbird, claude-mem-Worker oder Honcho) – Grund auf der Statusseite"
          - name: mbp-outbox
            group: gedaechtnis
            token: ''${GATUS_TOKEN_MAC}
            alerts:
              - type: ntfy
                failure-threshold: 2
                description: "MacBook Pro: claude-mem-Outbox staut sich oder verfällt"
          - name: mbp-verlust
            group: gedaechtnis
            token: ''${GATUS_TOKEN_MAC}
            alerts:
              - type: ntfy
                failure-threshold: 2
                description: "MacBook Pro: claude-mem hat Ereignisse nicht erfasst – Nachholen (cm-replay) ausstehend"
          - name: air-verbindung
            group: gedaechtnis
            token: ''${GATUS_TOKEN_MAC}
            alerts:
              - type: ntfy
                failure-threshold: 2
                description: "MacBook Air: Weg zum Gedächtnis gestört (netbird, claude-mem-Worker oder Honcho) – Grund auf der Statusseite"
          - name: air-outbox
            group: gedaechtnis
            token: ''${GATUS_TOKEN_MAC}
            alerts:
              - type: ntfy
                failure-threshold: 2
                description: "MacBook Air: claude-mem-Outbox staut sich oder verfällt"
          - name: air-verlust
            group: gedaechtnis
            token: ''${GATUS_TOKEN_MAC}
            alerts:
              - type: ntfy
                failure-threshold: 2
                description: "MacBook Air: claude-mem hat Ereignisse nicht erfasst – Nachholen (cm-replay) ausstehend"
          - name: nas-claude-mem
            group: gedaechtnis
            token: ''${GATUS_TOKEN_NAS}
            heartbeat:
              interval: 5m
            alerts:
              - type: ntfy
                failure-threshold: 3
                description: "claude-mem-Worker auf dem NAS nicht erreichbar"
          - name: nas-honcho
            group: gedaechtnis
            token: ''${GATUS_TOKEN_NAS}
            heartbeat:
              interval: 5m
            alerts:
              - type: ntfy
                failure-threshold: 3
                description: "Honcho auf dem NAS nicht erreichbar oder Datenbank-Abfrage scheitert"
      '';
    in
    {
      age.secrets = {
        gatus-oidc-secret.file = oidcSecretFile;
        gatus-ntfy-topic.file = ntfyTopicFile;
        gatus-token-nas.file = tokenNasFile;
        gatus-token-mac.file = tokenMacFile;
        gatus-token-cluster.file = tokenClusterFile;
        gatus-token-mschuett-router.file = tokenRouterFile;
        gatus-token-lab.file = tokenLabFile;
      };

      # Tagesbericht alibaba-dresden.de: gestern im Vergleich zum Schnitt derselben Wochentage
      # (Besucher, Anfragen, Anruf-Klicks, Top-Seiten/Quellen; montags Wochenbilanz), über
      # denselben ntfy-Kanal wie die Alarme, aber leise (Priorität 2). Den Text rechnet KCS
      # (/api/puls?report=1, netcup per IP freigegeben), hier wird nur zugestellt.
      systemd.services.alibaba-bericht = lib.mkIf (config.services.k3s.role == "server") {
        description = "Tagesbericht alibaba-dresden.de (Nutzungsstatistik) per ntfy";
        after = [ "network-online.target" ];
        wants = [ "network-online.target" ];
        path = [ pkgs.curl ];
        serviceConfig = {
          Type = "oneshot";
          DynamicUser = true;
          LoadCredential = "topic:${config.age.secrets.gatus-ntfy-topic.path}";
        };
        script = ''
          set -euo pipefail
          text=$(curl -sSf --max-time 60 'https://alibaba-dresden.de/api/puls?report=1')
          curl -sSf --max-time 30 -o /dev/null \
            -H 'Title: Ali Baba - Website gestern' -H 'Tags: bar_chart' -H 'Priority: 2' \
            -H 'Click: https://stats.alibaba-dresden.de/' \
            --data-binary "$text" "https://ntfy.sh/$(cat "$CREDENTIALS_DIRECTORY/topic")"
        '';
      };
      systemd.timers.alibaba-bericht = lib.mkIf (config.services.k3s.role == "server") {
        wantedBy = [ "timers.target" ];
        timerConfig = {
          OnCalendar = "*-*-* 08:30:00 Europe/Berlin";
          Persistent = true;
          RandomizedDelaySec = "5m";
        };
      };

      # agenix → k8s-Secret → envFrom: kein Secret im nix-Store, keins in der ConfigMap.
      systemd.services.gatus-secrets = lib.mkIf (config.services.k3s.role == "server") {
        description = "monitoring/gatus-secrets aus agenix rendern";
        after = [ "k3s.service" ];
        requires = [ "k3s.service" ];
        wantedBy = [ "multi-user.target" ];
        path = [
          config.services.k3s.package
          pkgs.coreutils
          pkgs.gnugrep
        ];
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          RuntimeDirectory = "gatus-secrets"; # statt PrivateTmp, siehe k3s.nix
          Restart = "on-failure";
          RestartSec = 15;
        };
        restartTriggers = [
          (builtins.hashFile "sha256" oidcSecretFile)
          (builtins.hashFile "sha256" ntfyTopicFile)
          (builtins.hashFile "sha256" tokenNasFile)
          (builtins.hashFile "sha256" tokenMacFile)
          (builtins.hashFile "sha256" tokenClusterFile)
          (builtins.hashFile "sha256" tokenRouterFile)
          (builtins.hashFile "sha256" tokenLabFile)
        ];
        script = ''
          set -euo pipefail
          ready=""
          for _ in $(seq 1 60); do
            if k3s kubectl get ns ${ns} >/dev/null 2>&1; then ready=yes; break; fi
            sleep 2
          done
          [ -n "$ready" ] || { echo "Namespace ${ns} kam in 120s nicht" >&2; exit 1; }
          k3s kubectl get ns chat >/dev/null 2>&1 || { echo "Namespace chat fehlt" >&2; exit 1; }

          tmp=$(mktemp -d -p "$RUNTIME_DIRECTORY")
          trap 'rm -rf "$tmp"' EXIT
          printf '%s' "$(cat ${config.age.secrets.gatus-oidc-secret.path})" > "$tmp/GATUS_OIDC_CLIENT_SECRET"
          printf '%s' "$(cat ${config.age.secrets.gatus-ntfy-topic.path})" > "$tmp/GATUS_NTFY_TOPIC"
          printf '%s' "$(cat ${config.age.secrets.gatus-token-nas.path})" > "$tmp/GATUS_TOKEN_NAS"
          printf '%s' "$(cat ${config.age.secrets.gatus-token-mac.path})" > "$tmp/GATUS_TOKEN_MAC"
          printf '%s' "$(cat ${config.age.secrets.gatus-token-cluster.path})" > "$tmp/GATUS_TOKEN_CLUSTER"
          printf '%s' "$(cat ${config.age.secrets.gatus-token-mschuett-router.path})" > "$tmp/GATUS_TOKEN_MSCHUETT_ROUTER"
          printf '%s' "$(cat ${config.age.secrets.gatus-token-lab.path})" > "$tmp/GATUS_TOKEN_LAB"

          out=$(k3s kubectl create secret generic gatus-secrets -n ${ns} \
            --from-file="$tmp/GATUS_OIDC_CLIENT_SECRET" \
            --from-file="$tmp/GATUS_NTFY_TOPIC" \
            --from-file="$tmp/GATUS_TOKEN_NAS" \
            --from-file="$tmp/GATUS_TOKEN_MAC" \
            --from-file="$tmp/GATUS_TOKEN_CLUSTER" \
            --from-file="$tmp/GATUS_TOKEN_MSCHUETT_ROUTER" \
            --from-file="$tmp/GATUS_TOKEN_LAB" \
            --dry-run=client -o yaml | k3s kubectl apply -f -)
          echo "$out"
          if ! echo "$out" | grep -q 'unchanged'; then
            echo "Secret geändert → gatus neu starten"
            k3s kubectl -n ${ns} rollout restart deploy/gatus || true
          fi

          # Zweite Kopie NUR des Client-Secrets in Namespace `chat`: k8s-Secrets
          # sind namespace-gebunden, kanidm läuft in `chat` und muss dasselbe
          # Secret setzen, das Gatus vorzeigt (basicSecretFile in
          # modules/kanidm.nix). Eine agenix-Quelle, zwei Konsumenten — kein
          # Auslesen aus kanidm, kein Drift bei einem Neuaufbau.
          printf '%s' "$(cat ${config.age.secrets.gatus-oidc-secret.path})" > "$tmp/oidc-client-secret"
          outk=$(k3s kubectl create secret generic gatus-oidc -n chat \
            --from-file="$tmp/oidc-client-secret" \
            --dry-run=client -o yaml | k3s kubectl apply -f -)
          echo "$outk"
          if ! echo "$outk" | grep -q 'unchanged'; then
            echo "Client-Secret geändert → kanidm neu starten"
            k3s kubectl -n chat rollout restart deploy/kanidm || true
          fi
        '';
      };

      services.k3s.manifests = lib.mkIf (config.services.k3s.role == "server") {
        gatus.content = [
          {
            apiVersion = "v1";
            kind = "Namespace";
            metadata.name = ns;
          }
          {
            apiVersion = "v1";
            kind = "ConfigMap";
            metadata = {
              name = "gatus-config";
              namespace = ns;
            };
            data."config.yaml" = configYaml;
          }
          {
            apiVersion = "v1";
            kind = "ConfigMap";
            metadata = {
              name = "gatus-discovery";
              namespace = ns;
            };
            data."discovery.json" = discoveryJson;
          }
          # Leserecht auf GENAU ein Objekt, das Gateway: kein list/watch, keine
          # Secrets, kein anderer Namespace.
          {
            apiVersion = "v1";
            kind = "ServiceAccount";
            metadata = {
              name = "gatus";
              namespace = ns;
            };
            automountServiceAccountToken = false;
          }
          {
            apiVersion = "rbac.authorization.k8s.io/v1";
            kind = "Role";
            metadata = {
              name = "gatus-discovery";
              namespace = gateway.namespace;
            };
            rules = [
              {
                apiGroups = [ "gateway.networking.k8s.io" ];
                resources = [ "gateways" ];
                resourceNames = [ gateway.name ];
                verbs = [ "get" ];
              }
            ];
          }
          {
            apiVersion = "rbac.authorization.k8s.io/v1";
            kind = "RoleBinding";
            metadata = {
              name = "gatus-discovery";
              namespace = gateway.namespace;
            };
            roleRef = {
              apiGroup = "rbac.authorization.k8s.io";
              kind = "Role";
              name = "gatus-discovery";
            };
            subjects = [
              {
                kind = "ServiceAccount";
                name = "gatus";
                namespace = ns;
              }
            ];
          }
          {
            # Ein Verlust kostet nur die Historie; die Config kommt aus dem Flake.
            apiVersion = "v1";
            kind = "PersistentVolumeClaim";
            metadata = {
              name = "gatus-data";
              namespace = ns;
            };
            spec = {
              accessModes = [ "ReadWriteOnce" ];
              resources.requests.storage = "1Gi";
            };
          }
          {
            apiVersion = "apps/v1";
            kind = "Deployment";
            metadata = {
              name = "gatus";
              namespace = ns;
            };
            spec = {
              replicas = 1;
              # Recreate, nicht RollingUpdate: das PVC ist RWO, zwei Pods
              # bekämen es nie gleichzeitig gemountet.
              strategy.type = "Recreate";
              selector.matchLabels.app = "gatus";
              template = {
                metadata = {
                  labels.app = "gatus";
                  annotations."checksum/config" = builtins.hashString "sha256" (configYaml + discoveryJson);
                };
                spec = {
                  enableServiceLinks = false;
                  serviceAccountName = "gatus";
                  # Token nur per projected volume an den discovery-Container,
                  # nicht an Gatus selbst.
                  automountServiceAccountToken = false;
                  securityContext = {
                    runAsUser = 1000;
                    runAsGroup = 1000;
                    fsGroup = 1000;
                  };
                  volumes = [
                    {
                      name = "config";
                      emptyDir = { };
                    }
                    {
                      name = "config-static";
                      configMap.name = "gatus-config";
                    }
                    {
                      name = "discovery";
                      configMap.name = "gatus-discovery";
                    }
                    {
                      name = "kube-api";
                      projected.sources = [
                        {
                          serviceAccountToken = {
                            path = "token";
                            expirationSeconds = 3607;
                          };
                        }
                        {
                          configMap = {
                            name = "kube-root-ca.crt";
                            items = [
                              {
                                key = "ca.crt";
                                path = "ca.crt";
                              }
                            ];
                          };
                        }
                      ];
                    }
                    {
                      name = "data";
                      persistentVolumeClaim.claimName = "gatus-data";
                    }
                  ];
                  initContainers = [
                    (discoveryContainer {
                      name = "discovery-init";
                      args = [ "--once" ];
                    })
                  ];
                  containers = [
                    (discoveryContainer { })
                    {
                      name = "gatus";
                      image = img.image;
                      imagePullPolicy = "IfNotPresent";
                      ports = [ { containerPort = 8080; } ];
                      envFrom = [ { secretRef.name = "gatus-secrets"; } ];
                      volumeMounts = [
                        {
                          # NICHT readOnly: runc legt den Mountpoint für
                          # /config/static IN diesem Volume an, auf einem ro-Bind
                          # scheitert das. Gatus schreibt hier nichts.
                          name = "config";
                          mountPath = "/config";
                        }
                        {
                          # Unterverzeichnis im emptyDir; Gatus' walkConfigDir
                          # überspringt die `..data`-Symlinks der ConfigMap.
                          name = "config-static";
                          mountPath = "/config/static";
                          readOnly = true;
                        }
                        {
                          name = "data";
                          mountPath = "/data";
                        }
                      ];
                      # /health ist Gatus' eigener, ungeschützter Endpunkt — er
                      # liegt VOR der OIDC-Middleware, sonst würde kubelet hier
                      # auf einen Login-Redirect laufen.
                      readinessProbe = {
                        httpGet = {
                          path = "/health";
                          port = 8080;
                        };
                        initialDelaySeconds = 5;
                        periodSeconds = 10;
                      };
                      livenessProbe = {
                        httpGet = {
                          path = "/health";
                          port = 8080;
                        };
                        initialDelaySeconds = 30;
                        periodSeconds = 30;
                      };
                      resources = {
                        requests = {
                          cpu = "25m";
                          memory = "64Mi";
                        };
                        limits.memory = "256Mi";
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
              name = "gatus";
              namespace = ns;
            };
            spec = {
              selector.app = "gatus";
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
              name = "status-mauritiusberger-de";
              namespace = ns;
            };
            spec = {
              # Der Listener kommt per ArgoCD (charts/root-app/templates/gateway.yaml):
              # erst ihn ausrollen, sonst hängt die Route ins Leere.
              parentRefs = [
                {
                  name = "main";
                  namespace = "default";
                  kind = "Gateway";
                  sectionName = "https-status";
                }
              ];
              hostnames = [ host ];
              rules = [
                {
                  backendRefs = [
                    {
                      name = "gatus";
                      port = 8080;
                    }
                  ];
                }
              ];
            };
          }
          {
            # :80 → 301; kollidiert nicht mit dem ACME-Solver (s. openwebui.nix).
            apiVersion = "gateway.networking.k8s.io/v1";
            kind = "HTTPRoute";
            metadata = {
              name = "status-mauritiusberger-de-redirect";
              namespace = ns;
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
              hostnames = [ host ];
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

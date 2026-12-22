{ inputs, self, ... }:
{
  # Eigener Dienst statt BrickStores MCP: der kann keine Bestellungen/Statuswechsel.
  # ⚠️ SHOP-TRENNUNG: jeder Shop hat ein EIGENES agenix-Secret (Token-Paar + BL-Benutzername);
  # jedes Store-Tool verlangt einen eindeutigen `store`, schreibende Aufrufe prüfen
  # `seller_name` — ein falscher Shop schreibt nichts.
  # ⚠️ Das Store-API-Token ist an eine REGISTRIERTE IP gebunden (netcup-Public-IP): bei
  # Hostwechsel neu registrieren. Limit 5000 Requests/Tag.
  # ⚠️ Der Katalog-Export (Offline-Suchindex; die API hat keine Textsuche) braucht ein Token,
  # das Max SELBST auf bricklink.com/v3/brickstore-access-management.page erzeugt. Es läuft
  # nach 30 TAGEN ab (Erneuerung inhärent interaktiv); dann geht nur `catalog_refresh` nicht.
  perSystem =
    { pkgs, system, ... }:
    {
      packages.bricklink-mcp = pkgs.python3Packages.buildPythonApplication {
        pname = "bricklink-mcp";
        version = "0.1.0";
        pyproject = true;
        src = ../pkgs/bricklink-mcp;
        build-system = [ pkgs.python3Packages.setuptools ];
        dependencies = with pkgs.python3Packages; [
          fastmcp
          requests
          requests-oauthlib
          starlette
          uvicorn
        ];
        nativeCheckInputs = [ pkgs.python3Packages.httpx ];
        pythonImportsCheck = [ "bricklink_mcp" ];
        # Test gegen einen Fake-BrickLink auf 127.0.0.1 — ohne Netz, also sandbox-tauglich.
        checkPhase = ''
          runHook preCheck
          export BRICKLINK_DATA_DIR="$TMPDIR/bricklink"
          ${pkgs.python3.interpreter} tests/test_bricklink_mcp.py
          export BRICKLINK_DATA_DIR="$TMPDIR/insights"
          ${pkgs.python3.interpreter} tests/test_insights.py
          runHook postCheck
        '';
      };

      packages.bricklink-mcp-image =
        let
          pkgsBl = import inputs.nixpkgs {
            inherit system;
            overlays = [ inputs.nix-snapshotter.overlays.default ];
          };
          app = pkgsBl.python3Packages.buildPythonApplication {
            pname = "bricklink-mcp";
            version = "0.1.0";
            pyproject = true;
            src = ../pkgs/bricklink-mcp;
            build-system = [ pkgsBl.python3Packages.setuptools ];
            dependencies = with pkgsBl.python3Packages; [
              fastmcp
              requests
              requests-oauthlib
              starlette
              uvicorn
            ];
            nativeCheckInputs = [ pkgsBl.python3Packages.httpx ];
            pythonImportsCheck = [ "bricklink_mcp" ];
            checkPhase = ''
              runHook preCheck
              export BRICKLINK_DATA_DIR="$TMPDIR/bricklink"
              ${pkgsBl.python3.interpreter} tests/test_bricklink_mcp.py
              export BRICKLINK_DATA_DIR="$TMPDIR/insights"
              ${pkgsBl.python3.interpreter} tests/test_insights.py
              runHook postCheck
            '';
          };
          # nginx liefert aus, NICHT der MCP (der bleibt vom Internet getrennt), und prüft Signatur
          # und Ablauf des Links. Config zur Laufzeit nach /tmp gerendert: das Geheimnis gehört
          # nicht in eine ConfigMap, und nginx löst keine Env-Variablen auf.
          filesServer = pkgsBl.writeShellScriptBin "bricklink-files-server" ''
            set -euo pipefail
            if [ -z "''${BRICKLINK_FILES_SECRET:-}" ]; then
              echo "BRICKLINK_FILES_SECRET fehlt — ohne Geheimnis würde jeder Link gelten. Abbruch." >&2
              exit 1
            fi
            mkdir -p /tmp/nginx/body /tmp/nginx/logs
            cat > /tmp/nginx/nginx.conf.tmpl <<'CONF'
            worker_processes 1;
            daemon off;
            error_log /dev/stderr warn;
            pid /tmp/nginx/nginx.pid;
            events { worker_connections 64; }
            http {
              include ${pkgsBl.nginx}/conf/mime.types;
              default_type application/octet-stream;
              access_log /dev/stdout combined;
              client_body_temp_path /tmp/nginx/body;
              proxy_temp_path /tmp/nginx/proxy;
              fastcgi_temp_path /tmp/nginx/fastcgi;
              uwsgi_temp_path /tmp/nginx/uwsgi;
              scgi_temp_path /tmp/nginx/scgi;
              sendfile on;
              server_tokens off;
              server {
                listen 8082;
                # Probe-Endpunkt ohne Signatur. Verrät nichts: keine Dateinamen, kein Inhalt.
                location = /bricklink-exports/healthz {
                  access_log off;
                  return 200 "ok\n";
                }
                location /bricklink-exports/ {
                  secure_link $arg_md5,$arg_expires;
                  # ⚠️ ''${uri} MUSS geklammert sein. Ohne Klammern klebt das eingesetzte
                  # Geheimnis am Variablennamen und nginx stirbt beim Start mit
                  # „unknown \"uri<geheimnis>\" variable" (am 2026-08-27 genau so
                  # passiert — und das Geheimnis stand dabei im Pod-Log).
                  secure_link_md5 "$secure_link_expires''${uri}@SECRET@";
                  # Leer = Signatur falsch -> 404 (nicht 403: die Existenz einer Datei
                  # soll ein falscher Link nicht bestätigen). "0" = abgelaufen -> 410.
                  if ($secure_link = "") { return 404; }
                  if ($secure_link = "0") { return 410; }
                  limit_except GET HEAD { deny all; }
                  autoindex off;
                  alias /data/exports/;
                  add_header Content-Disposition "attachment" always;
                  add_header X-Content-Type-Options "nosniff" always;
                  add_header Cache-Control "private, no-store" always;
                  add_header Referrer-Policy "no-referrer" always;
                }
                # Ergebnisse der Code-Sandbox. Eigener Präfix, damit `alias` NICHT
                # auf /data zeigt — dort liegen auch state.db und catalog.db, und die
                # haben im Netz nichts zu suchen.
                location /bricklink-workspace/ {
                  secure_link $arg_md5,$arg_expires;
                  secure_link_md5 "$secure_link_expires''${uri}@SECRET@";
                  if ($secure_link = "") { return 404; }
                  if ($secure_link = "0") { return 410; }
                  limit_except GET HEAD { deny all; }
                  autoindex off;
                  alias /data/workspace/;
                  add_header Content-Disposition "attachment" always;
                  add_header X-Content-Type-Options "nosniff" always;
                  add_header Cache-Control "private, no-store" always;
                  add_header Referrer-Policy "no-referrer" always;
                }
                location / { return 404; }
              }
            }
            CONF
            ${pkgsBl.gnused}/bin/sed "s|@SECRET@|$BRICKLINK_FILES_SECRET|" \
              /tmp/nginx/nginx.conf.tmpl > /tmp/nginx/nginx.conf
            rm -f /tmp/nginx/nginx.conf.tmpl
            # -e: nginx öffnet das Standard-Fehlerlog (/var/log/nginx/error.log) BEVOR es
            # die Config liest — im nix:0-Image gibt es das nicht, das ergibt bei jedem
            # Start einen Alert. Mit -e zeigt es von Anfang an auf stderr.
            exec ${pkgsBl.nginx}/bin/nginx -c /tmp/nginx/nginx.conf -p /tmp/nginx -e /dev/stderr
          '';

          root = pkgsBl.buildEnv {
            name = "bricklink-mcp-root";
            paths = [
              app
              filesServer
              pkgsBl.nginx
              # sqlite3-CLI für lesende Diagnose von Katalogindex und Zustand im PVC.
              pkgsBl.sqlite
              pkgsBl.coreutils
              pkgsBl.bashInteractive
              pkgsBl.curl
              pkgsBl.jq
              pkgsBl.gnugrep
              pkgsBl.gnused
              pkgsBl.cacert
            ];
            pathsToLink = [
              "/bin"
              "/etc"
            ];
          };
        in
        pkgsBl.nix-snapshotter.buildImage {
          name = "bricklink-mcp";
          resolvedByNix = true;
          copyToRoot = [ root ];
          config = {
            entrypoint = [ "/bin/bricklink-mcp" ];
            env = [
              "PATH=/bin"
              # Ohne CA-Bundle scheitert jeder TLS-Call („certificate verify failed").
              "SSL_CERT_FILE=${pkgsBl.cacert}/etc/ssl/certs/ca-bundle.crt"
              "REQUESTS_CA_BUNDLE=${pkgsBl.cacert}/etc/ssl/certs/ca-bundle.crt"
            ];
            workingdir = "/data";
          };
        };

      # Im SELBEN Pod wie der MCP, weil das Daten-PVC RWO ist — so sind Sandbox-Dateien über
      # dieselben signierten Links abrufbar.
      packages.bricklink-sandbox-image =
        let
          pkgsSb = import inputs.nixpkgs {
            inherit system;
            overlays = [ inputs.nix-snapshotter.overlays.default ];
          };
          # Bewusst großzügig: nachinstallieren kann das Modell nichts (nix-Env ist unveränderlich).
          pyEnv = pkgsSb.python3.withPackages (ps: [
            ps.jupyter-server
            ps.ipykernel
            ps.pypdf
            ps.pikepdf
            ps.pdfplumber
            ps.pymupdf
            ps.reportlab
            ps.pandas
            ps.numpy
            ps.matplotlib
            ps.openpyxl
            ps.tabulate
            ps.python-docx
            ps.pillow
            ps.lxml
            ps.beautifulsoup4
            ps.requests
          ]);
          start = pkgsSb.writeShellScriptBin "bricklink-sandbox" ''
            set -euo pipefail
            if [ -z "''${SANDBOX_TOKEN:-}" ]; then
              echo "SANDBOX_TOKEN fehlt — ein Kernel ohne Token wäre für jeden im Pod-Netz offen. Abbruch." >&2
              exit 1
            fi
            mkdir -p /data/workspace
            cd /data/workspace
            # --ServerApp.disable_check_xsrf: OpenWebUI schickt das Token als
            # QUERY-Parameter (utils/code_interpreter.py: `params={'token': …}`) und
            # keinen XSRF-Header. Ohne das Flag lehnt jupyter-server POST api/kernels ab.
            # Der Dienst ist ausschließlich aus dem open-webui-Pod erreichbar (CNP),
            # deshalb ist das hier vertretbar.
            exec ${pyEnv}/bin/jupyter-server \
              --ServerApp.ip=0.0.0.0 \
              --ServerApp.port=8888 \
              --ServerApp.token="$SANDBOX_TOKEN" \
              --ServerApp.password="" \
              --ServerApp.open_browser=False \
              --ServerApp.allow_remote_access=True \
              --ServerApp.disable_check_xsrf=True \
              --ServerApp.root_dir=/data/workspace \
              --ServerApp.log_level=WARN
          '';
          root = pkgsSb.buildEnv {
            name = "bricklink-sandbox-root";
            paths = [
              start
              pyEnv
              pkgsSb.coreutils
              pkgsSb.bashInteractive
              pkgsSb.gnugrep
              pkgsSb.gnused
              # Schriften: ohne sie zeichnet matplotlib Kästchen statt Buchstaben.
              pkgsSb.dejavu_fonts
              pkgsSb.cacert
            ];
            pathsToLink = [
              "/bin"
              "/etc"
              "/share"
              "/lib"
            ];
          };
        in
        pkgsSb.nix-snapshotter.buildImage {
          name = "bricklink-sandbox";
          resolvedByNix = true;
          copyToRoot = [ root ];
          config = {
            entrypoint = [ "/bin/bricklink-sandbox" ];
            env = [
              "PATH=/bin"
              "SSL_CERT_FILE=${pkgsSb.cacert}/etc/ssl/certs/ca-bundle.crt"
              "REQUESTS_CA_BUNDLE=${pkgsSb.cacert}/etc/ssl/certs/ca-bundle.crt"
              # HOME beschreibbar: jupyter-Runtime-Dateien und matplotlib-Cache.
              "HOME=/data/workspace"
              "MPLCONFIGDIR=/data/workspace/.matplotlib"
              "MPLBACKEND=Agg"
              "JUPYTER_RUNTIME_DIR=/tmp/jupyter"
            ];
            workingdir = "/data/workspace";
          };
        };
    };

  flake.modules.nixos.bricklink-mcp =
    {
      lib,
      config,
      pkgs,
      ...
    }:
    let
      img = self.packages.${pkgs.stdenv.hostPlatform.system}.bricklink-mcp-image;
      sandboxImg = self.packages.${pkgs.stdenv.hostPlatform.system}.bricklink-sandbox-image;

      # Shops und API-Budget teilt sich der Dienst mit bricklink-data (gleiche Consumer-Keys).
      shared = import ./_bricklink.nix;
      inherit (shared) stores;

      # Wer die Browser-Erweiterung („BrickLink Insights") benutzen darf, und welche Shops
      # (erster = Standard). Schlüssel = E-Mail des OpenWebUI-Kontos; die Erweiterung meldet
      # sich mit dem Chat-Cookie an.
      insightsUsers = {
        "steinaberfeinbl@gmail.com" = [ "steinaberfein" ];
        "mauritius.berger@develappers.de" = [
          "dinoland"
          "steinaberfein"
        ];
      };
      insightsPath = "/bricklink-insights/";
      insightsPort = 8083;
      # Massen-Crawl des Preis-Guides macht bricklink-data (modules/bricklink-data/); der
      # Sammler hier holt dessen Zeilen und ruft selbst nur On-Demand ab.
      dataApiUrl = "http://bricklink-data.bricklink.svc.cluster.local:8090";
      marketFeedUrl = "${dataApiUrl}/api/market/rows";

      # Default-Shop, wenn der Nutzer keinen nennt: OpenWebUI-E-Mail, Anzeigename als Fallback.
      userDefaults = {
        "steinaberfeinbl@gmail.com" = "steinaberfein";
        "Max Schütt" = "steinaberfein";
        "mauritius.berger@develappers.de" = "dinoland";
        "Mauritius Berger" = "dinoland";
      };

      storeSecret = store: ./../secrets + "/bricklink-api-${store.slug}.age";
      webTokenFile = ./../secrets/bricklink-web-token.age;
      bearerFile = ./../secrets/bricklink-mcp-bearer.age;
      # Signierschlüssel für die Download-Links. Zufällig erzeugt, kein Wert von
      # BrickLink — Rotation heißt: neu erzeugen, deployen, alte Links sind sofort tot.
      filesSecretFile = ./../secrets/bricklink-files-secret.age;
      # Token des Jupyter-Kernels; modules/openwebui.nix liest denselben agenix-Pfad.
      sandboxTokenFile = ./../secrets/bricklink-sandbox-token.age;

      # Pfad-Präfix auf den chat-Hostnamen statt eigenem Hostnamen: der bräuchte Listener
      # und Zertifikat im gepushten Chart-Repo.
      filesHosts = [
        "chat.steinaberfein.de"
        "chat.mauritiusberger.de"
      ];
      filesPath = "/bricklink-exports/";
      # Eigener Präfix, weil nginx pro Präfix genau ein Verzeichnis freigibt — /data selbst
      # (state.db, catalog.db) darf nie freigegeben werden.
      filesWorkspacePath = "/bricklink-workspace/";
      filesBaseUrl = "https://${builtins.head filesHosts}";

      credentialHash = builtins.concatStringsSep "-" (
        map (f: builtins.hashFile "sha256" f) (
          (map storeSecret stores)
          ++ [
            webTokenFile
            bearerFile
            filesSecretFile
            sandboxTokenFile
          ]
        )
      );
    in
    {
      age.secrets = {
        bricklink-web-token.file = webTokenFile;
        bricklink-mcp-bearer.file = bearerFile;
        bricklink-files-secret.file = filesSecretFile;
        bricklink-sandbox-token.file = sandboxTokenFile;
      }
      // lib.listToAttrs (
        map (store: {
          name = "bricklink-api-${store.slug}";
          value.file = storeSecret store;
        }) stores
      );

      systemd.services.bricklink-mcp-secrets = lib.mkIf (config.services.k3s.role == "server") {
        description = "chat/bricklink-mcp-secrets aus agenix rendern";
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
          RuntimeDirectory = "bricklink-mcp-secrets"; # statt PrivateTmp, siehe k3s.nix
          Restart = "on-failure";
          RestartSec = 15;
        };
        # Ohne restartTriggers liefe der oneshot nach einer Token-Rotation nie wieder.
        restartTriggers = [ credentialHash ];
        script = ''
                    set -euo pipefail
                    ready=""
                    for _ in $(seq 1 60); do
                      if k3s kubectl get ns chat >/dev/null 2>&1; then ready=yes; break; fi
                      sleep 2
                    done
                    if [ -z "$ready" ]; then
                      echo "Namespace chat kam in 120s nicht — Unit scheitert absichtlich" >&2
                      exit 1
                    fi

                    tmp=$(mktemp -d -p "$RUNTIME_DIRECTORY")
                    trap 'rm -rf "$tmp"' EXIT

                    # Ein Verzeichnis, eine Datei pro Secret-Key — `--from-file=<dir>` nimmt jede
                    # Datei darin als Schlüssel.
                    #
                    # ⚠️ NICHT `--from-env-file` für die dotenv-Dateien und daneben `--from-file`
                    # für die Einzelwerte: kubectl lehnt die Kombination ab
                    #   „error: from-env-file cannot be combined with from-file or from-literal"
                    # (am 2026-08-27 genau so im Journal gelandet, Unit lief in den Restart-Loop).
                    # Deshalb werden die dotenv-Dateien hier selbst zerlegt.
                    #
                    # printf '%s' statt cat: schluckt das abschließende Newline. Mit Newline im Wert
                    # wäre die OAuth-Signatur falsch und BrickLink antwortet 401.
                    #
                    # Pro Shop wird jeder Schlüssel auf BRICKLINK_STORE_<SLUG>_<KEY> abgebildet.
                    # Die Secret-Datei selbst kennt den Shop NICHT — sie enthält nur
                    # CONSUMER_KEY/CONSUMER_SECRET/TOKEN_VALUE/TOKEN_SECRET/USERNAME (ein
                    # führendes BRICKLINK_ bzw. BRICKLINK_STORE_ wird abgeschnitten, damit die
                    # Datei aus der Ein-Shop-Zeit unverändert weiterfunktioniert).
                    render_store() {
                      slug_upper=$1
                      file=$2
                      while IFS= read -r line; do
                        case "$line" in ""|"#"*) continue ;; esac
                        key=''${line%%=*}
                        value=''${line#*=}
                        key=''${key#BRICKLINK_}
                        key=''${key#STORE_}
                        case "$key" in
                          CONSUMER_KEY|CONSUMER_SECRET|TOKEN_VALUE|TOKEN_SECRET|USERNAME|WEB_TOKEN) ;;
                          *) echo "unbekannter Schlüssel übersprungen ($slug_upper): $key" >&2; continue ;;
                        esac
                        if [ -z "$value" ]; then
                          echo "WARNUNG: $slug_upper/$key ist leer — Tools für diesen Shop werden ablehnen" >&2
                        fi
                        printf '%s' "$value" > "$tmp/BRICKLINK_STORE_''${slug_upper}_''${key}"
                      done < "$file"
                    }

          ${lib.concatMapStrings (
            store:
            let
              upper = lib.toUpper (builtins.replaceStrings [ "-" ] [ "_" ] store.slug);
            in
            # Reihenfolge: erst das separat abgelegte Web-Token (falls der Shop eines
            # hat), dann das Shop-Secret — ein WEB_TOKEN darin gewinnt also.
            (lib.optionalString (store.hasSeparateWebToken or false) ''
              printf '%s' "$(cat ${config.age.secrets.bricklink-web-token.path})" \
                > "$tmp/BRICKLINK_STORE_${upper}_WEB_TOKEN"
            '')
            + ''
              render_store ${upper} ${config.age.secrets."bricklink-api-${store.slug}".path}
            ''
          ) stores}
                    printf '%s' "$(cat ${config.age.secrets.bricklink-web-token.path})" \
                      > "$tmp/BRICKLINK_WEB_CLIENT_TOKEN"
                    printf '%s' "$(cat ${config.age.secrets.bricklink-mcp-bearer.path})" \
                      > "$tmp/BRICKLINK_MCP_BEARER"
                    printf '%s' "$(cat ${config.age.secrets.bricklink-files-secret.path})" \
                      > "$tmp/BRICKLINK_FILES_SECRET"
                    printf '%s' "$(cat ${config.age.secrets.bricklink-sandbox-token.path})" \
                      > "$tmp/SANDBOX_TOKEN"

                    out=$(k3s kubectl create secret generic bricklink-mcp-secrets -n chat \
                      --from-file="$tmp" \
                      --dry-run=client -o yaml | k3s kubectl apply -f -)
                    echo "$out"
                    if ! echo "$out" | grep -q 'unchanged'; then
                      echo "Credentials geändert → bricklink-mcp neu starten"
                      k3s kubectl -n chat rollout restart deploy/bricklink-mcp || true
                    fi
        '';
      };

      services.k3s.manifests = lib.mkIf (config.services.k3s.role == "server") {
        bricklink-mcp.content = [
          {
            # 3Gi: Katalog-SQLite ~300 MB, der Neubau braucht kurz das Doppelte (atomarer Tausch).
            apiVersion = "v1";
            kind = "PersistentVolumeClaim";
            metadata = {
              name = "bricklink-mcp-data";
              namespace = "chat";
            };
            spec = {
              accessModes = [ "ReadWriteOnce" ];
              resources.requests.storage = "3Gi";
            };
          }
          {
            apiVersion = "apps/v1";
            kind = "Deployment";
            metadata = {
              name = "bricklink-mcp";
              namespace = "chat";
            };
            spec = {
              replicas = 1;
              # Recreate: RWO-PVC, der Katalogindex verträgt keine zwei Schreiber.
              strategy.type = "Recreate";
              selector.matchLabels.app = "bricklink-mcp";
              template = {
                metadata = {
                  labels.app = "bricklink-mcp";
                  # envFrom liest das Secret NUR beim Containerstart.
                  annotations."checksum/credentials" = builtins.hashString "sha256" credentialHash;
                };
                spec = {
                  # Keine Docker-Link-Variablen: k8s würde sonst z.B. BRICKLINK_MCP_PORT=tcp://… in
                  # jeden Container schreiben — config.py liest denselben Namen als Zahl.
                  enableServiceLinks = false;
                  securityContext = {
                    runAsUser = 1000;
                    runAsGroup = 1000;
                    fsGroup = 1000;
                  };
                  volumes = [
                    {
                      name = "data";
                      persistentVolumeClaim.claimName = "bricklink-mcp-data";
                    }
                    {
                      name = "tmp";
                      emptyDir = { };
                    }
                    {
                      name = "files-tmp";
                      emptyDir = { };
                    }
                    {
                      name = "sandbox-tmp";
                      emptyDir = { };
                    }
                    {
                      name = "insights-tmp";
                      emptyDir = { };
                    }
                    {
                      # ⚠️ OpenWebUI-PVC LESEND (Chat-Uploads): beim jupyter-Motor kopiert OpenWebUI nichts in
                      # die Sandbox. Zwei Pods am selben RWO-PVC gehen NUR auf demselben Node — mit einem
                      # zweiten Node bricht das.
                      name = "owui-uploads";
                      persistentVolumeClaim = {
                        claimName = "open-webui-data";
                        readOnly = true;
                      };
                    }
                  ];
                  # Legt /data/insights als uid 1000 an, BEVOR der API-Container es per subPath
                  # mountet — sonst erzeugt kubelet das Verzeichnis als root und der Sammler kann
                  # nicht schreiben.
                  initContainers = [
                    {
                      name = "insights-dir";
                      image = img.image;
                      imagePullPolicy = "IfNotPresent";
                      command = [
                        "/bin/mkdir"
                        "-p"
                        "/data/insights"
                      ];
                      volumeMounts = [
                        {
                          name = "data";
                          mountPath = "/data";
                        }
                      ];
                    }
                  ];
                  containers = [
                    {
                      # API für die Browser-Erweiterung. KEINE Store-Credentials (kein envFrom), sieht nur
                      # /data/insights. Anmeldung = OpenWebUI-Cookie, geprüft bei OpenWebUI.
                      name = "insights-api";
                      image = img.image;
                      imagePullPolicy = "IfNotPresent";
                      command = [ "/bin/bricklink-insights-api" ];
                      ports = [ { containerPort = insightsPort; } ];
                      env = [
                        {
                          name = "INSIGHTS_DB";
                          value = "/data/insights/insights.db";
                        }
                        {
                          name = "INSIGHTS_PORT";
                          value = toString insightsPort;
                        }
                        {
                          name = "INSIGHTS_PREFIX";
                          value = lib.removeSuffix "/" insightsPath;
                        }
                        {
                          name = "INSIGHTS_OPENWEBUI_URL";
                          value = "http://open-webui.chat.svc.cluster.local:8080";
                        }
                        {
                          name = "INSIGHTS_USERS";
                          value = lib.concatStringsSep "," (
                            lib.mapAttrsToList (email: slugs: "${email}=${lib.concatStringsSep "|" slugs}") insightsUsers
                          );
                        }
                        {
                          # Pro Nutzer und Tag; das harte Tagesbudget führt der MCP-Prozess.
                          name = "INSIGHTS_ONDEMAND_PER_USER_DAY";
                          value = "250";
                        }
                      ];
                      volumeMounts = [
                        {
                          name = "data";
                          mountPath = "/data/insights";
                          subPath = "insights";
                        }
                        {
                          name = "insights-tmp";
                          mountPath = "/tmp";
                        }
                      ];
                      readinessProbe = {
                        httpGet = {
                          path = "${insightsPath}healthz";
                          port = insightsPort;
                        };
                        initialDelaySeconds = 3;
                        periodSeconds = 10;
                        failureThreshold = 6;
                      };
                      resources = {
                        requests = {
                          cpu = "10m";
                          memory = "48Mi";
                        };
                        limits.memory = "192Mi";
                      };
                    }
                    {
                      name = "bricklink-mcp";
                      image = img.image;
                      imagePullPolicy = "IfNotPresent";
                      workingDir = "/data";
                      ports = [ { containerPort = 8081; } ];
                      envFrom = [ { secretRef.name = "bricklink-mcp-secrets"; } ];
                      env = [
                        {
                          name = "BRICKLINK_STORES";
                          value = lib.concatMapStringsSep "," (s: "${s.slug}:${s.label}") stores;
                        }
                        {
                          # Greift nur mit den OpenWebUI-Nutzer-Headern.
                          name = "BRICKLINK_USER_DEFAULTS";
                          value = lib.concatStringsSep "," (
                            lib.mapAttrsToList (identity: slug: "${identity}=${slug}") userDefaults
                          );
                        }
                        {
                          name = "BRICKLINK_DATA_DIR";
                          value = "/data";
                        }
                        {
                          name = "BRICKLINK_MCP_HOST";
                          value = "0.0.0.0";
                        }
                        {
                          name = "BRICKLINK_MCP_PORT";
                          value = "8081";
                        }
                        {
                          name = "BRICKLINK_MCP_PATH";
                          value = "/mcp";
                        }
                        {
                          # Anteil am BrickLink-Limit (5000/Tag, geteilt mit bricklink-data): _bricklink.nix.
                          name = "BRICKLINK_DAILY_BUDGET";
                          value = toString shared.mcpBudget;
                        }
                        {
                          # Innerhalb des MCP-Budgets: On-Demand-Marktabrufe der Erweiterung,
                          # kleiner Fallback-Crawl (nur ohne Feed), Rest bleibt dem Chat.
                          name = "INSIGHTS_ONDEMAND_BUDGET";
                          value = "500";
                        }
                        {
                          name = "INSIGHTS_CRAWL_BUDGET";
                          value = "150";
                        }
                        {
                          name = "INSIGHTS_QUOTA_RESERVE";
                          value = "300";
                        }
                        {
                          name = "INSIGHTS_MARKET_FEED_URL";
                          value = marketFeedUrl;
                        }
                      ]
                      # Ein Kontingent für beide Dienste (Schalter in _bricklink.nix, setzt zugleich
                      # bricklink-datas Budget hoch): jeder Store-API-Call fragt dort an (Notbudget
                      # bei Ausfall), Bestellungen/Inventar/On-Demand-Markt liest der Sammler von dort.
                      ++ lib.optionals shared.centralQuota [
                        {
                          name = "BRICKLINK_QUOTA_URL";
                          value = "${dataApiUrl}/api/quota/acquire";
                        }
                        {
                          name = "BRICKLINK_QUOTA_EMERGENCY";
                          value = toString shared.mcpEmergencyBudget;
                        }
                        {
                          name = "INSIGHTS_DATA_URL";
                          value = dataApiUrl;
                        }
                      ]
                      ++ [
                        {
                          name = "BRICKLINK_CATALOG_REFRESH_DAYS";
                          value = "7";
                        }
                        {
                          name = "HOME";
                          value = "/data";
                        }
                        {
                          # Ohne das ruft FastMCP beim Start PyPI an.
                          name = "FASTMCP_CHECK_FOR_UPDATES";
                          value = "off";
                        }
                        {
                          name = "FASTMCP_SHOW_SERVER_BANNER";
                          value = "false";
                        }
                        {
                          name = "BRICKLINK_FILES_BASE_URL";
                          value = filesBaseUrl;
                        }
                        {
                          name = "BRICKLINK_FILES_PATH";
                          value = filesPath;
                        }
                        {
                          name = "BRICKLINK_WORKSPACE_PATH";
                          value = filesWorkspacePath;
                        }
                        {
                          # Eine Stunde: reicht fürs Handy, ein versehentlich geteilter Link bleibt nicht offen.
                          name = "BRICKLINK_FILES_TTL_MINUTES";
                          value = "60";
                        }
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
                        # /health liegt außerhalb der FastMCP-Auth — die Probe braucht keinen Token.
                        httpGet = {
                          path = "/health";
                          port = 8081;
                        };
                        initialDelaySeconds = 5;
                        periodSeconds = 10;
                        failureThreshold = 6;
                      };
                      resources = {
                        requests = {
                          cpu = "25m";
                          memory = "128Mi";
                        };
                        # 768Mi: Normalbetrieb ~100 MB, der Katalog-Neubau braucht deutlich mehr.
                        limits.memory = "768Mi";
                      };
                    }
                    {
                      # Einziger Teil des Pods, den das Internet erreicht: PVC nur lesend, nur signierte Links.
                      name = "files";
                      image = img.image;
                      imagePullPolicy = "IfNotPresent";
                      command = [ "/bin/bricklink-files-server" ];
                      ports = [ { containerPort = 8082; } ];
                      env = [
                        {
                          name = "BRICKLINK_FILES_SECRET";
                          valueFrom.secretKeyRef = {
                            name = "bricklink-mcp-secrets";
                            key = "BRICKLINK_FILES_SECRET";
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
                          name = "files-tmp";
                          mountPath = "/tmp";
                        }
                      ];
                      readinessProbe = {
                        httpGet = {
                          path = "${filesPath}healthz";
                          port = 8082;
                        };
                        initialDelaySeconds = 3;
                        periodSeconds = 10;
                        failureThreshold = 6;
                      };
                      resources = {
                        requests = {
                          cpu = "10m";
                          memory = "24Mi";
                        };
                        limits.memory = "96Mi";
                      };
                    }
                    {
                      name = "sandbox";
                      image = sandboxImg.image;
                      imagePullPolicy = "IfNotPresent";
                      ports = [ { containerPort = 8888; } ];
                      env = [
                        {
                          name = "SANDBOX_TOKEN";
                          valueFrom.secretKeyRef = {
                            name = "bricklink-mcp-secrets";
                            key = "SANDBOX_TOKEN";
                          };
                        }
                      ];
                      volumeMounts = [
                        {
                          name = "data";
                          mountPath = "/data";
                        }
                        {
                          name = "sandbox-tmp";
                          mountPath = "/tmp";
                        }
                        {
                          # /mnt/uploads: den Namen kennt das Modell aus dem Prompt.
                          name = "owui-uploads";
                          mountPath = "/mnt/uploads";
                          subPath = "uploads";
                          readOnly = true;
                        }
                      ];
                      readinessProbe = {
                        # TCP statt HTTP: jupyter-server verlangt den Token auch für /api/status (→ 403, nie
                        # ready), und der Token gehört nicht ins Manifest.
                        tcpSocket.port = 8888;
                        initialDelaySeconds = 5;
                        periodSeconds = 10;
                        failureThreshold = 12;
                      };
                      resources = {
                        requests = {
                          cpu = "50m";
                          memory = "192Mi";
                        };
                        # 1 GiB: pandas/matplotlib/pymupdf brauchen schon beim Import ~200 MB.
                        limits.memory = "1Gi";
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
              name = "bricklink-mcp";
              namespace = "chat";
            };
            spec = {
              selector.app = "bricklink-mcp";
              ports = [
                {
                  name = "http";
                  port = 8081;
                  targetPort = 8081;
                }
                {
                  # Code-Sandbox. MUSS hier stehen: ohne deklarierten Port läuft OpenWebUIs Verbindung
                  # ins Leere.
                  name = "sandbox";
                  port = 8888;
                  targetPort = 8888;
                }
              ];
            };
          }
          {
            # Ingress-Default-Deny: nur open-webui darf hinein. Egress offen: eine FQDN-Allowlist auf
            # die BrickLink-Hosts bräche bei jedem Umbau dort lautlos.
            apiVersion = "cilium.io/v2";
            kind = "CiliumNetworkPolicy";
            metadata = {
              name = "bricklink-mcp-only-from-open-webui";
              namespace = "chat";
            };
            spec = {
              endpointSelector.matchLabels.app = "bricklink-mcp";
              ingress = [
                {
                  fromEndpoints = [
                    {
                      matchLabels = {
                        app = "open-webui";
                        "k8s:io.kubernetes.pod.namespace" = "chat";
                      };
                    }
                  ];
                  toPorts = [
                    {
                      ports = [
                        {
                          port = "8081";
                          protocol = "TCP";
                        }
                        {
                          # Code-Sandbox: nur open-webui darf einen Kernel starten.
                          port = "8888";
                          protocol = "TCP";
                        }
                      ];
                    }
                  ];
                }
                {
                  # Dateiserver (8082) für Gateway und Readiness-Probe. ⚠️ BEIDE Entities nötig:
                  # `ingress` (Identität des Gateway-Envoy; `host` allein → 503) und `host` (kubelet-Probe).
                  # Führt nur auf nginx mit Signaturprüfung, nie auf den MCP.
                  fromEntities = [
                    "ingress"
                    "host"
                  ];
                  toPorts = [
                    {
                      ports = [
                        {
                          port = "8082";
                          protocol = "TCP";
                        }
                        {
                          # Insights-API (eigener Container ohne Store-Credentials, Anmeldung per Chat-Cookie).
                          port = toString insightsPort;
                          protocol = "TCP";
                        }
                      ];
                    }
                  ];
                }
              ];
            };
          }
          {
            apiVersion = "v1";
            kind = "Service";
            metadata = {
              name = "bricklink-files";
              namespace = "chat";
            };
            spec = {
              selector.app = "bricklink-mcp";
              ports = [
                {
                  name = "http";
                  port = 8082;
                  targetPort = 8082;
                }
              ];
            };
          }
          {
            apiVersion = "v1";
            kind = "Service";
            metadata = {
              name = "bricklink-insights";
              namespace = "chat";
            };
            spec = {
              selector.app = "bricklink-mcp";
              ports = [
                {
                  name = "http";
                  port = insightsPort;
                  targetPort = insightsPort;
                }
              ];
            };
          }
          {
            # Öffentlich NUR dieses Pfad-Präfix mit signiertem Link; `/mcp` ist ein anderer Port
            # (CNP). Das längere Präfix gewinnt gegen die `/`-Route von open-webui.
            apiVersion = "gateway.networking.k8s.io/v1";
            kind = "HTTPRoute";
            metadata = {
              name = "bricklink-exports";
              namespace = "chat";
            };
            spec = {
              parentRefs = [
                {
                  name = "main";
                  namespace = "default";
                  sectionName = "https-chat";
                }
                {
                  name = "main";
                  namespace = "default";
                  sectionName = "https-chat-alt";
                }
              ];
              hostnames = filesHosts;
              rules = [
                {
                  matches = [
                    {
                      path = {
                        type = "PathPrefix";
                        value = filesPath;
                      };
                    }
                    {
                      # ⚠️ Der zweite Präfix MUSS hier stehen, sonst liefert die `/`-Route von open-webui die
                      # SPA mit 200 — sieht aus wie ein Download, ist aber HTML.
                      path = {
                        type = "PathPrefix";
                        value = filesWorkspacePath;
                      };
                    }
                  ];
                  backendRefs = [
                    {
                      name = "bricklink-files";
                      port = 8082;
                    }
                  ];
                }
                {
                  # Insights-API für die Erweiterung. Längeres Präfix als `/` → gewinnt gegen open-webui.
                  matches = [
                    {
                      path = {
                        type = "PathPrefix";
                        value = insightsPath;
                      };
                    }
                  ];
                  backendRefs = [
                    {
                      name = "bricklink-insights";
                      port = insightsPort;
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

{ self, inputs, ... }:
let
  bl = import ../_bricklink.nix;
  net = import (inputs.nix-config + "/base/_network.nix");
  keys = import (inputs.nix-config + "/base/_keys.nix");
  # Dashboard im netbird-Mesh: NAS → ssh -L (User bricklink-tunnel, nur permitopen) → Svc
  # bricklink-data-mesh <bricklinkDataIp>:8090; davor auf dem NAS oauth2-proxy (kanidm-Client
  # "bricklink") und nginx nur auf dem Mesh-Interface (homelab/…/nas-bricklink.nix).
  meshIp = net.cluster.bricklinkDataIp;
  oidcFile = ../../secrets/bricklink-oidc-secret.age;
  name = "bricklink-data";
  namespace = "bricklink";
  port = 8090;
  # Gatus-Key `<group>_<name>`; der Endpunkt selbst steht in modules/gatus.nix.
  heartbeat = "cluster_bricklink-data";

  storeSecret = store: ../../secrets + "/bricklink-api-${store.slug}.age";
  webTokenFile = ../../secrets/bricklink-web-token.age;
  # Nur ein Key, den BrickLink UNS ausgestellt hat (pkgs/bricklink-data/…/priceguide.py). Fehlt
  # die Datei, läuft die Store-API-Rotation.
  affiliateFile = ../../secrets/bricklink-affiliate-key.age;
  hasAffiliate = builtins.pathExists affiliateFile;
  # Händler-Sync: der Abrufer auf dem NAS (andere IP als die Store API) weist sich damit aus
  # (homelab/…/nas-bricklink.nix, gleicher Klartext). Fehlt die Datei, ist der Sync aus.
  sellerTokenFile = ../../secrets/bricklink-seller-token.age;
  hasSellerToken = builtins.pathExists sellerTokenFile;
in
{
  # Tägliche BrickLink-Snapshots (Katalog, Preis-Guide, beide Shops) als Parquet auf einem PVC,
  # Auswertungen per DuckDB im selben Prozess. Bewusst KEIN Datenbankserver und kein
  # Prometheus/Grafana: der Node hat ~1,4 GiB frei, der Dienst hält im Leerlauf ~80 MB.
  # Sichtbarkeit: Dashboard und /metrics im Dienst, Totmann-Schalter in Gatus.
  #
  # ⚠️ Der Dienst teilt sich die Store-API-Keys (5000 Calls/Tag, an die netcup-IP gebunden) mit
  # bricklink-mcp. Die Aufteilung steht in modules/_bricklink.nix. Mehr Rechner bringen NICHTS:
  # das Kontingent hängt am Konto, nicht an der IP.
  #
  # Dashboard: https://bricklink.mauritiusberger.de (nur im netbird-Mesh, kanidm-Login), oder
  #   ssh -L 8090:127.0.0.1:8090 netcup k3s kubectl -n bricklink port-forward svc/bricklink-data 8090
  # Job von Hand: k3s kubectl -n bricklink exec deploy/bricklink-data -- bricklink-data run daily
  flake.modules.nixos.bricklink-data =
    {
      lib,
      config,
      pkgs,
      ...
    }:
    let
      img = self.packages.${pkgs.stdenv.hostPlatform.system}.bricklink-data-image;
      isServer = config.services.k3s.role == "server";
      upper = slug: lib.toUpper (builtins.replaceStrings [ "-" ] [ "_" ] slug);
      credentialHash = builtins.hashString "sha256" (
        lib.concatMapStrings (f: builtins.hashFile "sha256" f) (
          map storeSecret bl.stores
          ++ [
            webTokenFile
            oidcFile
          ]
          ++ lib.optional hasAffiliate affiliateFile
          ++ lib.optional hasSellerToken sellerTokenFile
        )
      );

      heartbeatScript = pkgs.writeShellApplication {
        name = "bricklink-data-heartbeat";
        runtimeInputs = [
          config.services.k3s.package
          pkgs.jq
          pkgs.curl
        ];
        text = ''
          # Dienst nicht erreichbar → KEIN Push: Gatus meldet die Stille. success=false heißt
          # dagegen „Dienst läuft, aber ein Tageslauf ist überfällig".
          if ! status=$(k3s kubectl get --raw \
              "/api/v1/namespaces/${namespace}/services/${name}:${toString port}/proxy/api/status"); then
            echo "${name} nicht erreichbar, kein Push" >&2
            exit 0
          fi
          # Überfällig, aber ein Lauf ist gerade unterwegs (Erststart, langer Preis-Guide):
          # abwarten statt alarmieren. Hängt er, meldet Gatus die Stille.
          if [ "$(jq -r '(.healthy | not) and .running' <<<"$status")" = true ]; then
            echo "${name}: Lauf unterwegs, kein Push"
            exit 0
          fi
          query="success=$(jq -r '.healthy' <<<"$status")"
          problems=$(jq -r '.problems | join("; ")' <<<"$status")
          if [ -n "$problems" ]; then
            query="$query&error=$(jq -rn --arg e "$problems" '$e | @uri')"
          fi
          echo "${heartbeat}: $query"
          curl -sS -m 20 --retry 3 --retry-delay 5 --retry-all-errors -X POST -o /dev/null \
            -H "Authorization: Bearer $(cat ${config.age.secrets.gatus-token-cluster.path})" \
            "https://status.mauritiusberger.de/api/v1/endpoints/${heartbeat}/external?$query" \
            || echo "${heartbeat}: Heartbeat nicht zugestellt" >&2
        '';
      };
    in
    {
      assertions = [
        {
          assertion =
            if bl.centralQuota then
              bl.apiCap + bl.mcpEmergencyBudget <= bl.apiDailyLimit && bl.interactiveReserve < bl.apiCap
            else
              2 * bl.mcpBudget + bl.dataBudget <= bl.apiDailyLimit;
          message = "modules/_bricklink.nix: Store-API-Budgets übersteigen BrickLinks Tageslimit — der Key würde gesperrt.";
        }
      ];

      # Dieselben Dateien wie in bricklink-mcp.nix; gleiche Definitionen verschmelzen.
      age.secrets = {
        bricklink-web-token.file = webTokenFile;
        bricklink-oidc-secret.file = oidcFile;
      }
      // lib.optionalAttrs hasAffiliate { bricklink-affiliate-key.file = affiliateFile; }
      // lib.optionalAttrs hasSellerToken { bricklink-seller-token.file = sellerTokenFile; }
      // lib.listToAttrs (
        map (store: {
          name = "bricklink-api-${store.slug}";
          value.file = storeSecret store;
        }) bl.stores
      );

      # Nur-Forwarding-Zugang des NAS zum Dashboard. `port-forwarding` MUSS neben `restrict`
      # stehen (Grund: modules/backup-store.nix); `permitopen` nimmt nur eine literale Adresse.
      users.groups.bricklink-tunnel = lib.mkIf isServer { };
      users.users.bricklink-tunnel = lib.mkIf isServer {
        isSystemUser = true;
        group = "bricklink-tunnel";
        description = "Nur-Forwarding-Zugang des NAS zum bricklink-data-Dashboard";
        shell = "${pkgs.shadow}/bin/nologin";
        openssh.authorizedKeys.keys = [
          ''restrict,port-forwarding,permitopen="${meshIp}:${toString port}" ${keys.services.bricklink-tunnel}''
        ];
      };

      systemd.services.bricklink-data-secrets = lib.mkIf isServer {
        description = "${namespace}/${name}-secrets aus agenix rendern";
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
          RuntimeDirectory = "bricklink-data-secrets"; # statt PrivateTmp, siehe k3s.nix
          Restart = "on-failure";
          RestartSec = 15;
        };
        restartTriggers = [ credentialHash ];
        script = ''
          set -euo pipefail
          ready=""
          for _ in $(seq 1 60); do
            if k3s kubectl get ns ${namespace} >/dev/null 2>&1; then ready=yes; break; fi
            sleep 2
          done
          [ -n "$ready" ] || { echo "Namespace ${namespace} kam in 120s nicht" >&2; exit 1; }

          tmp=$(mktemp -d -p "$RUNTIME_DIRECTORY")
          trap 'rm -rf "$tmp"' EXIT

          # Eine Datei pro Secret-Key (`--from-file=<dir>`). Nur die Schlüssel, die dieser Dienst
          # braucht — Mail-Zugänge und MCP-Tokens bleiben draußen. printf '%s' schluckt das
          # Zeilenende: mit Newline wäre die OAuth-Signatur falsch.
          render_store() {
            while IFS= read -r line; do
              case "$line" in ""|"#"*) continue ;; esac
              key=''${line%%=*}
              key=''${key#BRICKLINK_}
              key=''${key#STORE_}
              case "$key" in
                CONSUMER_KEY|CONSUMER_SECRET|TOKEN_VALUE|TOKEN_SECRET|USERNAME|WEB_TOKEN)
                  printf '%s' "''${line#*=}" > "$tmp/BRICKLINK_STORE_$1_$key" ;;
              esac
            done < "$2"
          }
          ${lib.concatMapStrings (
            store:
            # Erst das separat abgelegte Web-Token, dann das Shop-Secret: ein WEB_TOKEN darin gewinnt.
            lib.optionalString (store.hasSeparateWebToken or false) ''
              printf '%s' "$(cat ${config.age.secrets.bricklink-web-token.path})" \
                > "$tmp/BRICKLINK_STORE_${upper store.slug}_WEB_TOKEN"
            ''
            + ''
              render_store ${upper store.slug} ${config.age.secrets."bricklink-api-${store.slug}".path}
            ''
          ) bl.stores}
          ${lib.optionalString hasAffiliate ''
            printf '%s' "$(cat ${config.age.secrets.bricklink-affiliate-key.path})" \
              > "$tmp/BRICKLINK_AFFILIATE_APIKEY"
          ''}
          ${lib.optionalString hasSellerToken ''
            printf '%s' "$(cat ${config.age.secrets.bricklink-seller-token.path})" \
              > "$tmp/BRICKLINK_DATA_SELLER_TOKEN"
          ''}
          out=$(k3s kubectl create secret generic ${name}-secrets -n ${namespace} \
            --from-file="$tmp" --dry-run=client -o yaml | k3s kubectl apply -f -)
          echo "$out"
          if ! echo "$out" | grep -q 'unchanged'; then
            k3s kubectl -n ${namespace} rollout restart deploy/${name} || true
          fi

          # Client-Secret des kanidm-OAuth2-Clients "bricklink" für kanidm-provision
          # (basicSecretFile, modules/kanidm.nix). k8s-Secrets sind namespace-gebunden → `chat`.
          if k3s kubectl get ns chat >/dev/null 2>&1; then
            oidc=$(mktemp -d -p "$RUNTIME_DIRECTORY")
            printf '%s' "$(cat ${config.age.secrets.bricklink-oidc-secret.path})" > "$oidc/oidc-client-secret"
            out=$(k3s kubectl -n chat create secret generic bricklink-oidc \
              --from-file="$oidc/oidc-client-secret" --dry-run=client -o yaml | k3s kubectl apply -f -)
            rm -rf "$oidc"
            echo "$out"
            if ! echo "$out" | grep -q unchanged; then
              # kanidm-provision liest das Secret nur beim Pod-Start.
              k3s kubectl -n chat rollout restart deploy/kanidm || true
            fi
          fi
        '';
      };

      # Stündlich: der Push meldet einen Zustand, so ist ein toter Pusher (Stille) von einem
      # überfälligen Tageslauf (success=false) unterscheidbar.
      systemd.services.bricklink-data-heartbeat = lib.mkIf isServer {
        description = "${name}-Zustand an Gatus melden";
        after = [ "k3s.service" ];
        serviceConfig = {
          Type = "oneshot";
          ExecStart = lib.getExe heartbeatScript;
        };
      };
      systemd.timers.bricklink-data-heartbeat = lib.mkIf isServer {
        wantedBy = [ "timers.target" ];
        timerConfig = {
          OnBootSec = "15min";
          OnCalendar = "*-*-* *:40:00";
          AccuracySec = "1min";
        };
      };

      services.k3s.manifests = lib.mkIf isServer {
        ${name}.content = [
          {
            apiVersion = "v1";
            kind = "Namespace";
            metadata.name = namespace;
          }
          {
            # Katalog-Snapshot ~15 MB/Tag, Preis-Guide wenige MB (Rotation), Rohdaten 30 Tage.
            apiVersion = "v1";
            kind = "PersistentVolumeClaim";
            metadata = {
              name = "${name}-data";
              inherit namespace;
            };
            spec = {
              accessModes = [ "ReadWriteOnce" ];
              resources.requests.storage = "20Gi";
            };
          }
          {
            apiVersion = "apps/v1";
            kind = "Deployment";
            metadata = {
              inherit name namespace;
            };
            spec = {
              replicas = 1;
              # Recreate: RWO-PVC und eine Dateisperre gegen parallele Läufe.
              strategy.type = "Recreate";
              selector.matchLabels.app = name;
              template = {
                metadata = {
                  labels.app = name;
                  # envFrom liest das Secret NUR beim Containerstart.
                  annotations."checksum/credentials" = credentialHash;
                };
                spec = {
                  # ⚠️ Ohne das injiziert Kubernetes für den Service `bricklink-data`
                  # BRICKLINK_DATA_PORT=tcp://… — derselbe Name wie die Port-Einstellung des
                  # Dienstes (am 2026-11-29 im Probe-Pod genau so an BRICKLINK_MCP_PORT gescheitert).
                  enableServiceLinks = false;
                  securityContext = {
                    runAsUser = 1000;
                    runAsGroup = 1000;
                    fsGroup = 1000;
                  };
                  volumes = [
                    {
                      name = "data";
                      persistentVolumeClaim.claimName = "${name}-data";
                    }
                    {
                      name = "tmp";
                      emptyDir = { };
                    }
                  ];
                  containers = [
                    {
                      inherit name;
                      image = img.image;
                      imagePullPolicy = "IfNotPresent";
                      ports = [ { containerPort = port; } ];
                      envFrom = [ { secretRef.name = "${name}-secrets"; } ];
                      env =
                        lib.mapAttrsToList
                          (n: value: {
                            name = n;
                            inherit value;
                          })
                          {
                            BRICKLINK_STORES = lib.concatMapStringsSep "," (s: "${s.slug}:${s.label}") bl.stores;
                            BRICKLINK_DATA_DIR = "/data";
                            BRICKLINK_DATA_PORT = toString port;
                            BRICKLINK_DATA_API_BUDGET = toString bl.dataBudget;
                            BRICKLINK_DATA_API_CAP = toString bl.apiCap;
                            BRICKLINK_DATA_INTERACTIVE_RESERVE = toString bl.interactiveReserve;
                            BRICKLINK_AFFILIATE_DAILY_REQUESTS = toString bl.affiliateDailyRequests;
                            HOME = "/data";
                            # glibc gibt Freigegebenes zurück statt es je Thread zu horten; gemessen 2026-12-29:
                            # Beziehungs-Lauf 461 statt 647 MB Spitze, Händler-Index 167 statt 208 MB danach.
                            MALLOC_ARENA_MAX = "2";
                            MALLOC_MMAP_THRESHOLD_ = "131072";
                            MALLOC_TRIM_THRESHOLD_ = "131072";
                          };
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
                        httpGet = {
                          path = "/healthz";
                          inherit port;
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
                        # Spitze beim Part-Export (34 MB XML im Speicher) plus DuckDB (384 MB je Verbindung).
                        # 1Gi reichte nicht: OOM am 2026-12-03 07:32 UTC im Tageslauf (Verkäufe). Nur Limit, kein
                        # Request — im Normalbetrieb ~400 MiB, die Spitze darf er sich im Zweifel nehmen.
                        limits.memory = "2Gi";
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
              inherit name namespace;
            };
            spec = {
              selector.app = name;
              ports = [
                {
                  name = "http";
                  inherit port;
                  targetPort = port;
                }
              ];
            };
          }
          {
            # Zweiter Service mit GEPINNTER ClusterIP für den NAS-Tunnel (`permitopen` braucht eine
            # literale Adresse). Eigenes Objekt, weil spec.clusterIP am bestehenden Service
            # unveränderlich ist.
            apiVersion = "v1";
            kind = "Service";
            metadata = {
              name = "${name}-mesh";
              inherit namespace;
            };
            spec = {
              clusterIP = meshIp;
              selector.app = name;
              ports = [
                {
                  name = "http";
                  inherit port;
                  targetPort = port;
                }
              ];
            };
          }
          {
            # Ingress-Default-Deny. Hinein dürfen: bricklink-mcp (liest Marktdaten), und `host`
            # für kubelet-Probe, API-Server-Proxy (Heartbeat) und port-forward. Egress offen wie
            # bei bricklink-mcp: eine FQDN-Allowlist bräche bei jedem Umbau dort lautlos.
            apiVersion = "cilium.io/v2";
            kind = "CiliumNetworkPolicy";
            metadata = {
              inherit name namespace;
            };
            spec = {
              endpointSelector.matchLabels.app = name;
              ingress = [
                {
                  fromEndpoints = [
                    {
                      matchLabels = {
                        app = "bricklink-mcp";
                        "k8s:io.kubernetes.pod.namespace" = "chat";
                      };
                    }
                  ];
                  toPorts = [
                    {
                      ports = [
                        {
                          port = toString port;
                          protocol = "TCP";
                        }
                      ];
                    }
                  ];
                }
                {
                  fromEntities = [ "host" ];
                  toPorts = [
                    {
                      ports = [
                        {
                          port = toString port;
                          protocol = "TCP";
                        }
                      ];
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

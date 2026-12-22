{ inputs, self, ... }:
let
  # Tidy: Dateien vom NAS im Tinder-Stil durchsehen (Max + Mauritius). Die App sammelt nur
  # Entscheidungen; daraus wird eine Nix-Config (nix-config/homelab/tidy/), ausgeführt auf dem NAS.
  # ⚠️ Entfernte k3s-Manifeste: NixOS lässt den Link unter /var/lib/rancher/k3s/server/manifests/ liegen,
  # k3s löscht weder AddOn noch Objekte (Umbenennung sichten → tidy, 2026-11-27: Link, Namespace,
  # chat/sichten-oidc und das AddOn einmalig von Hand entfernt).
  #   Internet → Gateway (Listener https-tidy) → Svc tidy:4180 → oauth2-proxy → app 127.0.0.1:8080
  #   NAS → ssh -L (User tidy-sync, nur permitopen) → Svc tidy-sync <tidySyncIp>:8081 → app :8081
  #
  # Die UI-API vertraut X-Forwarded-Preferred-Username NUR, weil sie auf 127.0.0.1 lauscht —
  # erreichbar allein für den oauth2-proxy im selben Pod. Die Sync-API hat keinen Login; sie ist
  # per CiliumNetworkPolicy nur vom Host (= SSH-Tunnel, kubelet-Probes) erreichbar.
  name = "tidy";
  ns = "tidy";
  host = "tidy.mauritiusberger.de";
  syncPort = 8081;
  secretFile = ../secrets/tidy-oidc-secret.age;

  # Wer welchen Bestand sieht. Die Bestände selbst (Wurzeln, Ausschlüsse) definiert das NAS
  # (homelab/modules/features/nas-tidy); die App nimmt nur hier gelistete Sammlungen an.
  # Anmelden dürfen nur Mitglieder der Kanidm-Gruppe `tidy-users` (modules/kanidm.nix).
  appConfig = {
    public_url = "https://${host}";
    collections = {
      mschuett = {
        owner = "mschuett";
        label = "Max' Dateien";
        # mberger verwaltet Max' Daten.
        users = [
          "mschuett"
          "mberger"
        ];
      };
      mberger = {
        owner = "mberger";
        label = "Mauritius' Dateien";
        users = [ "mberger" ];
      };
    };
    display_names = {
      mschuett = "Max";
      mberger = "Mauritius";
    };
  };

  mkApp =
    p:
    let
      leaflet = p.fetchurl {
        url = "https://registry.npmjs.org/leaflet/-/leaflet-1.9.4.tgz";
        hash = "sha512-nxS1ynzJOmOlHp+iL3FyWqK89GtNL8U8rvlMOsQdTTssxZwCXh8N2NB3GDQOL+YR3XnWyZAxwQixURb+FA74PA==";
      };
    in
    p.python3Packages.buildPythonApplication {
      pname = "tidy";
      version = "0.1.0";
      pyproject = true;
      src = p.lib.cleanSource ../pkgs/tidy;
      build-system = [ p.python3Packages.setuptools ];
      nativeBuildInputs = [ p.librsvg ];
      pythonImportsCheck = [ "tidy" ];
      # Icons für Home-Bildschirm/Manifest aus dem SVG (keine Binärdateien im Repo).
      # Leaflet (Karte in „Orte ergänzen“) aus dem npm-Paket, Prüfsumme = npm-integrity
      # (1.9.4 = aktuelle stabile Version, geprüft 2026-11-29; 2.0 ist noch Beta).
      postInstall = ''
        d=$out/${p.python3.sitePackages}/tidy/static
        mkdir -p "$d/vendor/leaflet"
        tar -xzf ${leaflet} -C "$d/vendor/leaflet" --strip-components=2 package/dist/leaflet.js package/dist/leaflet.css
        tar -xzf ${leaflet} -C "$d/vendor/leaflet" --strip-components=1 package/LICENSE
        if [ -f "$d/icon.svg" ]; then
          rsvg-convert -w 180 -h 180 "$d/icon.svg" -o "$d/apple-touch-icon.png"
          rsvg-convert -w 192 -h 192 "$d/icon.svg" -o "$d/icon-192.png"
          rsvg-convert -w 512 -h 512 "$d/icon.svg" -o "$d/icon-512.png"
        fi
      '';
      checkPhase = ''
        runHook preCheck
        ${p.python3.interpreter} -m unittest discover -s tests -v
        runHook postCheck
      '';
    };
in
{
  perSystem =
    { pkgs, system, ... }:
    let
      # Eigene pkgs-Instanz mit Overlay (Grund: modules/steinaberfeinde.nix).
      pkgsSnap = import inputs.nixpkgs {
        inherit system;
        overlays = [ inputs.nix-snapshotter.overlays.default ];
      };
    in
    {
      packages.tidy = mkApp pkgs;

      packages.tidy-image = pkgsSnap.nix-snapshotter.buildImage {
        name = "tidy";
        resolvedByNix = true;
        config = {
          entrypoint = [ "${mkApp pkgsSnap}/bin/tidy" ];
          env = [
            "PYTHONDONTWRITEBYTECODE=1"
            "PYTHONUNBUFFERED=1"
          ];
        };
      };

      packages.oauth2-proxy-image = pkgsSnap.nix-snapshotter.buildImage {
        name = "oauth2-proxy";
        resolvedByNix = true;
        copyToRoot = [ pkgsSnap.cacert ];
        config = {
          entrypoint = [ "${pkgsSnap.oauth2-proxy}/bin/oauth2-proxy" ];
          env = [ "SSL_CERT_FILE=${pkgsSnap.cacert}/etc/ssl/certs/ca-bundle.crt" ];
        };
      };
    };

  flake.modules.nixos.tidy =
    {
      config,
      lib,
      pkgs,
      ...
    }:
    let
      imgs = self.packages.${pkgs.stdenv.hostPlatform.system};
      net = import (inputs.nix-config + "/base/_network.nix");
      keys = import (inputs.nix-config + "/base/_keys.nix");
      syncIp = net.cluster.tidySyncIp;
      isServer = config.services.k3s.role == "server";
      configJson = builtins.toJSON appConfig;
      tcp = port: {
        port = toString port;
        protocol = "TCP";
      };
    in
    lib.mkIf isServer {
      age.secrets.tidy-oidc-secret.file = secretFile;

      # Nur-Forwarding-Zugang des NAS (Index hochladen, Entscheidungen abholen). `port-forwarding`
      # MUSS neben `restrict` stehen (Grund: modules/backup-store.nix).
      users.groups.tidy-sync = { };
      users.users.tidy-sync = {
        isSystemUser = true;
        group = "tidy-sync";
        description = "Nur-Forwarding-Zugang des NAS zur Sync-API von Tidy";
        shell = "${pkgs.shadow}/bin/nologin";
        openssh.authorizedKeys.keys = [
          ''restrict,port-forwarding,permitopen="${syncIp}:${toString syncPort}" ${keys.services.tidy-sync}''
        ];
      };

      # Zwei Kopien desselben agenix-Secrets: `tidy/oauth2-proxy` (Client- + Cookie-Secret)
      # und `chat/tidy-oidc` (für kanidm-provision, basicSecretFile). Das Cookie-Secret
      # entsteht einmalig im Cluster und bleibt (sonst wäre bei jedem Lauf jeder abgemeldet).
      systemd.services.tidy-secrets = {
        description = "Secrets für Tidy (oauth2-proxy, kanidm-Client) aus agenix rendern";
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
          RuntimeDirectory = "tidy-secrets"; # statt PrivateTmp, siehe k3s.nix
          Restart = "on-failure";
          RestartSec = 15;
        };
        restartTriggers = [ (builtins.hashFile "sha256" secretFile) ];
        script = ''
          set -euo pipefail
          for _ in $(seq 1 90); do
            k3s kubectl get ns ${ns} >/dev/null 2>&1 && k3s kubectl get ns chat >/dev/null 2>&1 && break
            sleep 2
          done
          k3s kubectl get ns ${ns} >/dev/null 2>&1 || { echo "Namespace ${ns} fehlt" >&2; exit 1; }
          tmp=$(mktemp -d -p "$RUNTIME_DIRECTORY")
          trap 'rm -rf "$tmp"' EXIT
          printf '%s' "$(cat ${config.age.secrets.tidy-oidc-secret.path})" > "$tmp/client-secret"
          cp "$tmp/client-secret" "$tmp/oidc-client-secret"
          if k3s kubectl -n ${ns} get secret oauth2-proxy >/dev/null 2>&1; then
            k3s kubectl -n ${ns} get secret oauth2-proxy -o jsonpath='{.data.cookie-secret}' | base64 -d > "$tmp/cookie-secret"
          fi
          [ -s "$tmp/cookie-secret" ] || head -c 64 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 32 > "$tmp/cookie-secret"

          out=$(k3s kubectl -n ${ns} create secret generic oauth2-proxy \
            --from-file="$tmp/client-secret" --from-file="$tmp/cookie-secret" \
            --dry-run=client -o yaml | k3s kubectl apply -f -)
          echo "$out"
          if ! echo "$out" | grep -q unchanged; then
            k3s kubectl -n ${ns} rollout restart deploy/${name} || true
          fi

          out=$(k3s kubectl -n chat create secret generic tidy-oidc \
            --from-file="$tmp/oidc-client-secret" --dry-run=client -o yaml | k3s kubectl apply -f -)
          echo "$out"
          if ! echo "$out" | grep -q unchanged; then
            # kanidm-provision liest das Secret nur beim Pod-Start.
            k3s kubectl -n chat rollout restart deploy/kanidm || true
          fi
        '';
      };

      services.k3s.manifests.${name}.content = [
        {
          apiVersion = "v1";
          kind = "Namespace";
          metadata.name = ns;
        }
        {
          apiVersion = "v1";
          kind = "ConfigMap";
          metadata = {
            name = "${name}-config";
            namespace = ns;
          };
          data."tidy.json" = configJson;
        }
        {
          # SQLite + Vorschaubilder. Backup: velero; zusätzlich spiegelt jeder NAS-Sync den
          # Export nach <ledger>/tidy.{json,nix}.
          apiVersion = "v1";
          kind = "PersistentVolumeClaim";
          metadata = {
            name = "${name}-data";
            namespace = ns;
          };
          spec = {
            accessModes = [ "ReadWriteOnce" ];
            resources.requests.storage = "4Gi";
          };
        }
        {
          # Vorschauen (WebP 640 px) + Video-Clips (720p30, ≤ 20 s) — bei Mauritius' Bestand grob
          # 60–100 GB. Reiner Cache, vom NAS jederzeit neu erzeugbar → bewusst NICHT ins velero-Backup
          # (die Schedules sichern alle Namespaces per fs-backup und spiegeln aufs NAS).
          apiVersion = "v1";
          kind = "PersistentVolumeClaim";
          metadata = {
            name = "${name}-previews";
            namespace = ns;
            labels."velero.io/exclude-from-backup" = "true";
          };
          spec = {
            accessModes = [ "ReadWriteOnce" ];
            resources.requests.storage = "200Gi";
          };
        }
        {
          apiVersion = "apps/v1";
          kind = "Deployment";
          metadata = {
            inherit name;
            namespace = ns;
          };
          spec = {
            replicas = 1;
            # RWO-Volume + SQLite: nie zwei Pods gleichzeitig.
            strategy = {
              type = "Recreate";
              rollingUpdate = null;
            };
            selector.matchLabels.app = name;
            template = {
              metadata = {
                labels.app = name;
                annotations = {
                  "checksum/config" = builtins.hashString "sha256" configJson;
                  # fs-backup ist Default (defaultVolumesToFsBackup) — das Cache-Volume ausnehmen.
                  "backup.velero.io/backup-volumes-excludes" = "previews";
                };
              };
              spec = {
                enableServiceLinks = false;
                automountServiceAccountToken = false;
                securityContext = {
                  runAsUser = 65534;
                  runAsGroup = 65534;
                  runAsNonRoot = true;
                  fsGroup = 65534;
                  seccompProfile.type = "RuntimeDefault";
                };
                volumes = [
                  {
                    name = "data";
                    persistentVolumeClaim.claimName = "${name}-data";
                  }
                  {
                    name = "config";
                    configMap.name = "${name}-config";
                  }
                  {
                    name = "previews";
                    persistentVolumeClaim.claimName = "${name}-previews";
                  }
                  {
                    name = "tmp";
                    emptyDir = { };
                  }
                ];
                containers = [
                  {
                    name = "oauth2-proxy";
                    # IfNotPresent, NICHT Never (Grund: modules/steinaberfeinde.nix).
                    image = imgs.oauth2-proxy-image.image;
                    imagePullPolicy = "IfNotPresent";
                    ports = [ { containerPort = 4180; } ];
                    env =
                      lib.mapAttrsToList
                        (n: v: {
                          name = "OAUTH2_PROXY_${n}";
                          value = v;
                        })
                        {
                          PROVIDER = "oidc";
                          PROVIDER_DISPLAY_NAME = "Kanidm";
                          OIDC_ISSUER_URL = "https://${net.domains.idm}/oauth2/openid/${name}";
                          CLIENT_ID = name;
                          # Kanidm erzwingt PKCE auch für vertrauliche Clients.
                          CODE_CHALLENGE_METHOD = "S256";
                          SCOPE = "openid profile email";
                          # Wer rein darf, entscheidet die scopeMap in Kanidm (tidy-users); welche
                          # Bestände, die App. Kanidm setzt email_verified nicht zuverlässig.
                          EMAIL_DOMAINS = "*";
                          INSECURE_OIDC_ALLOW_UNVERIFIED_EMAIL = "true";
                          REDIRECT_URL = "https://${host}/oauth2/callback";
                          COOKIE_SECURE = "true";
                          COOKIE_SAMESITE = "lax";
                          COOKIE_NAME = "_tidy";
                          # 14 Tage: auf dem Handy wie eine App, ohne ständiges Neu-Anmelden.
                          COOKIE_EXPIRE = "336h";
                          HTTP_ADDRESS = "0.0.0.0:4180";
                          UPSTREAMS = "http://127.0.0.1:8080/";
                          REVERSE_PROXY = "true";
                          SKIP_PROVIDER_BUTTON = "true";
                          # Default „force" verlangt bei Kanidm die Freigabe bei jedem Login.
                          APPROVAL_PROMPT = "auto";
                          # Manifest/Icons ohne Login: „Zum Home-Bildschirm" lädt sie teils ohne Cookie.
                          SKIP_AUTH_ROUTES = "GET=^/(manifest\\.webmanifest|icon\\.svg|icon-192\\.png|icon-512\\.png|apple-touch-icon\\.png)$";
                          SILENCE_PING_LOGGING = "true";
                        }
                      ++ [
                        {
                          name = "OAUTH2_PROXY_CLIENT_SECRET";
                          valueFrom.secretKeyRef = {
                            name = "oauth2-proxy";
                            key = "client-secret";
                          };
                        }
                        {
                          name = "OAUTH2_PROXY_COOKIE_SECRET";
                          valueFrom.secretKeyRef = {
                            name = "oauth2-proxy";
                            key = "cookie-secret";
                          };
                        }
                      ];
                    readinessProbe.httpGet = {
                      path = "/ping";
                      port = 4180;
                    };
                    securityContext = {
                      allowPrivilegeEscalation = false;
                      capabilities.drop = [ "ALL" ];
                      readOnlyRootFilesystem = true;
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
                    name = "app";
                    image = imgs.tidy-image.image;
                    imagePullPolicy = "IfNotPresent";
                    ports = [ { containerPort = syncPort; } ];
                    env = lib.mapAttrsToList (n: v: { name = n; value = v; }) {
                      TIDY_DATA = "/data";
                      TIDY_PREVIEW_DIR = "/previews";
                      TIDY_CONFIG = "/config/tidy.json";
                      TIDY_UI_ADDR = "127.0.0.1:8080";
                      TIDY_SYNC_ADDR = "0.0.0.0:${toString syncPort}";
                      TIDY_USER_HEADER = "X-Forwarded-Preferred-Username";
                      TMPDIR = "/tmp";
                    };
                    volumeMounts = [
                      {
                        name = "data";
                        mountPath = "/data";
                      }
                      {
                        name = "previews";
                        mountPath = "/previews";
                      }
                      {
                        name = "config";
                        mountPath = "/config";
                        readOnly = true;
                      }
                      {
                        name = "tmp";
                        mountPath = "/tmp";
                      }
                    ];
                    readinessProbe.httpGet = {
                      path = "/healthz";
                      port = syncPort;
                    };
                    livenessProbe = {
                      httpGet = {
                        path = "/healthz";
                        port = syncPort;
                      };
                      initialDelaySeconds = 30;
                      periodSeconds = 30;
                      # Ein großer Index-Import darf den Prozess kurz beschäftigen.
                      timeoutSeconds = 10;
                      failureThreshold = 6;
                    };
                    securityContext = {
                      allowPrivilegeEscalation = false;
                      capabilities.drop = [ "ALL" ];
                      readOnlyRootFilesystem = true;
                    };
                    resources = {
                      requests = {
                        cpu = "20m";
                        memory = "48Mi";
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
            inherit name;
            namespace = ns;
          };
          spec = {
            selector.app = name;
            ports = [
              {
                name = "http";
                port = 4180;
                targetPort = 4180;
              }
            ];
          };
        }
        {
          # Gepinnte ClusterIP: `permitopen` (tidy-sync oben) nimmt nur eine literale Adresse.
          apiVersion = "v1";
          kind = "Service";
          metadata = {
            name = "${name}-sync";
            namespace = ns;
          };
          spec = {
            clusterIP = syncIp;
            selector.app = name;
            ports = [
              {
                name = "sync";
                port = syncPort;
                targetPort = syncPort;
              }
            ];
          };
        }
        {
          apiVersion = "gateway.networking.k8s.io/v1";
          kind = "HTTPRoute";
          metadata = {
            inherit name;
            namespace = ns;
          };
          spec = {
            # sectionName: nur HTTPS. Listener: charts/root-app/templates/gateway.yaml (wirkt erst
            # nach Push, ArgoCD).
            parentRefs = [
              {
                name = "main";
                namespace = "default";
                kind = "Gateway";
                sectionName = "https-tidy";
              }
            ];
            hostnames = [ host ];
            rules = [
              {
                backendRefs = [
                  {
                    inherit name;
                    port = 4180;
                  }
                ];
              }
            ];
          };
        }
        {
          # :80 → 301 HTTPS (kollidiert nicht mit dem ACME-Solver, Grund: modules/kanidm.nix).
          apiVersion = "gateway.networking.k8s.io/v1";
          kind = "HTTPRoute";
          metadata = {
            name = "${name}-redirect";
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
        {
          # 4180 nur vom Gateway (Cilium-Envoy = Identität `ingress`) und für Probes vom Host;
          # die Sync-API 8081 nur vom Host (SSH-Tunnel des NAS endet im sshd auf netcup).
          apiVersion = "cilium.io/v2";
          kind = "CiliumNetworkPolicy";
          metadata = {
            name = "${name}-ingress";
            namespace = ns;
          };
          spec = {
            endpointSelector.matchLabels.app = name;
            ingress = [
              {
                fromEntities = [ "ingress" ];
                toPorts = [ { ports = [ (tcp 4180) ]; } ];
              }
              {
                fromEntities = [ "host" ];
                toPorts = [
                  {
                    ports = [
                      (tcp 4180)
                      (tcp syncPort)
                    ];
                  }
                ];
              }
            ];
          };
        }
      ];
    };
}

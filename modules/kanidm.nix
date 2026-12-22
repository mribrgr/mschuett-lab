{ inputs, self, ... }:
{
  # nginx-Sidecar, weil Envoy Plaintext zum Backend spricht und kanidm keins kann; BackendTLSPolicy/
  # TLSRoute verworfen (kanidm lädt Zertifikate nur bei Start/SIGHUP → Renewal-Watcher nötig).
  # ⚠️ Die HTTPRoute braucht den Listener in charts/root-app/templates/gateway.yaml (ArgoCD, nur
  # GEPUSHT wirksam); sonst NoMatchingParent und HTTPS endet im Connection-Reset.
  # ⚠️ `domain`/`origin` sind nach dem ersten Start praktisch nicht mehr änderbar.
  # ⚠️ NICHT auf `kanidm_1_8` zurück: upstream EOL, in nixpkgs knownVulnerabilities.
  perSystem =
    { pkgs, system, ... }:
    {
      packages.kanidm-image =
        let
          # Eigene pkgs-Instanz mit Overlay (Grund: modules/steinaberfeinde.nix).
          pkgsSnap = import inputs.nixpkgs {
            inherit system;
            overlays = [ inputs.nix-snapshotter.overlays.default ];
          };
          root = pkgs.buildEnv {
            name = "kanidm-root";
            paths = [
              # .withSecretProvisioning: ohne diese Patches kann kanidm-provision das OAuth2-
              # Secret NICHT setzen. Rust-Build ohne Cache — off-host bauen, nie auf diesem Node.
              pkgs.kanidm_1_11.withSecretProvisioning # liefert kanidmd UND kanidm
              pkgs.kanidm-provision
              pkgs.nginx
              pkgs.openssl
              pkgs.curl
              pkgs.jq
              pkgs.coreutils
              pkgs.bashInteractive
              pkgs.cacert
            ];
            pathsToLink = [
              "/bin"
              "/etc"
            ];
          };
        in
        pkgsSnap.nix-snapshotter.buildImage {
          name = "kanidm";
          resolvedByNix = true;
          copyToRoot = [ root ];
          config = {
            # Kleinschreibung reicht: Go matcht die JSON-Felder case-insensitive.
            entrypoint = [ "/bin/kanidmd" ];
            env = [
              "PATH=/bin"
              "SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"
            ];
          };
        };
    };

  flake.modules.nixos.kanidm =
    {
      lib,
      config,
      pkgs,
      ...
    }:
    let
      img = self.packages.${pkgs.stdenv.hostPlatform.system}.kanidm-image;

      domain = "idm.mauritiusberger.de";
      chatOrigin = "https://chat.steinaberfein.de";
      # mberger-Webs im agentlab (lab/modules/user-web.nix), davor oauth2-proxy (Client web-mberger).
      mbergerWebHosts = [ "hermes.mberger.lab.mauritiusberger.de" ];
      webMbergerSecretFile = ../secrets/web-mberger-oidc-secret.age;

      serverToml = ''
        version = "2"
        bindaddress = "127.0.0.1:8443"
        domain = "${domain}"
        origin = "https://${domain}"
        db_path = "/data/kanidm.db"
        tls_chain = "/tls/chain.pem"
        tls_key = "/tls/key.pem"
        role = "WriteReplica"
        # `kanidmd scripting recover-account` redet NICHT mit der DB, sondern über diesen
        # Unix-Socket mit dem laufenden Server. Der eingebaute Default ist
        # /run/kanidmd/sock — den legt unter NixOS `RuntimeDirectory=kanidmd` an, im
        # Container existiert das Verzeichnis nicht und `UnixListener::bind` scheitert mit
        # ENOENT, womit kanidmd GAR NICHT startet. /tmp ist das geteilte emptyDir, das
        # kanidmd UND der provision-Container mounten — deshalb hier hin.
        # Der Socket akzeptiert nur Peers mit uid 0 oder der uid von kanidmd; beide
        # Container laufen als 1000, das passt.
        adminbindpath = "/tmp/kanidmd.sock"

        # Client-IP aus dem X-Forwarded-For des nginx-Sidecars übernehmen, sonst steht in
        # jedem Audit-Log und Rate-Limit nur 127.0.0.1.
        # ⚠️ NICHT `trust_x_forward_for = true` — das ist der LEGACY-Key. `version = "2"`
        # deserialisiert in ServerConfigV2 mit `deny_unknown_fields`, kanidmd bricht damit
        # beim Start ab („unknown field").
        [http_client_address_info]
        x-forward-for = [ "127.0.0.1" ]

        [online_backup]
        # Konsistente Dumps für velero: die LAUFENDE sqlite-DB per fs-backup zu kopieren
        # kann eine zerrissene Datei liefern, diese JSON-Dumps nicht.
        path = "/data/backups"
        schedule = "00 03 * * *"
        versions = 7
      '';

      nginxConf = ''
        worker_processes 1;
        error_log /dev/stderr info;
        pid /tmp/nginx.pid;
        events { worker_connections 256; }
        http {
          access_log off;
          # Das Image-Root hat nur /bin und /etc; alle Schreibpfade müssen in das
          # emptyDir unter /tmp zeigen, sonst startet nginx nicht.
          client_body_temp_path /tmp/nginx-body;
          proxy_temp_path /tmp/nginx-proxy;
          fastcgi_temp_path /tmp/nginx-fastcgi;
          uwsgi_temp_path /tmp/nginx-uwsgi;
          scgi_temp_path /tmp/nginx-scgi;
          server {
            listen 8080;
            client_max_body_size 16m;
            location / {
              proxy_pass https://127.0.0.1:8443;
              # Loopback zum Self-Signed im GLEICHEN Pod — hier ist nichts zu verifizieren.
              proxy_ssl_verify off;
              proxy_http_version 1.1;
              proxy_set_header Host $host;
              proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
              proxy_set_header X-Forwarded-Proto https;
              proxy_read_timeout 120s;
            }
          }
        }
      '';

      # EINZIGE Quelle für Person → Gruppen; `groups.*.members` wird daraus berechnet, weil
      # kanidm-provision ein `groups`-Feld an einer Person STILL ignoriert.
      # Schema: kanidm-provision, Schlüssel MÜSSEN kleingeschrieben sein.
      personGroups = {
        mberger = [
          "openwebui-admins"
          # Status-Seite: bewusst nur mberger (Betriebs-, keine Nutzersicht).
          "gatus-users"
          "web-mberger-users"
          # Home Assistant (NAS): admins = HA-Adminrechte; der HA-Besitzer mberger wird
          # beim ersten Login verknuepft.
          "homeassistant-users"
          "homeassistant-admins"
          # Tidy (modules/tidy.nix): welche Bestände jemand sieht, regelt die App-Config.
          "tidy-users"
          # BrickLink-Dashboard (bricklink-data, nur im netbird-Mesh über den NAS).
          "bricklink-users"
          # Statistik von alibaba-dresden.de (Dashboard stats.alibaba-dresden.de bei KCS, PHP).
          "alibaba-statistik-users"
          # Küche: Tandoor auf dem NAS (kitchen.mauritiusberger.de, nur im netbird-Mesh).
          "kitchen-users"
          # Admin-UI des LLM-Gateways (NAS, llm-admin.mauritiusberger.de, nur im netbird-Mesh).
          "llm-admins"
        ];
        mschuett = [
          "openwebui-users"
          # Welche Modelle: modules/openwebui.nix (modelGrants); hier nur, WER dazugehört.
          "openwebui-limited"
          "tidy-users"
        ];
      };

      groupNames = [
        "openwebui-admins"
        "openwebui-users"
        "openwebui-limited"
        "gatus-users"
        "web-mberger-users"
        "homeassistant-users"
        "homeassistant-admins"
        "tidy-users"
        "bricklink-users"
        "alibaba-statistik-users"
        "kitchen-users"
        "llm-admins"
      ];

      membersOf = group: lib.attrNames (lib.filterAttrs (_: groups: lib.elem group groups) personGroups);

      provisionState = {
        groups = lib.genAttrs groupNames (g: {
          members = membersOf g;
        });
        persons = {
          mberger = {
            displayName = "Mauritius Berger";
            mailAddresses = [ "mauritius.berger@develappers.de" ];
          };
          mschuett = {
            displayName = "Max Schütt";
            mailAddresses = [ "steinaberfeinbl@gmail.com" ];
          };
        };
        # Status-Seite (modules/gatus.nix). Eigener Client statt eines geteilten:
        # ein kompromittiertes Secret darf nicht zugleich den Chat aufmachen.
        systems.oauth2.gatus = {
          displayName = "Gatus";
          originUrl = "https://status.mauritiusberger.de/authorization-code/callback";
          originLanding = "https://status.mauritiusberger.de/";
          preferShortUsername = true;
          # Zweite Kopie des gatus-Secrets in `chat` (k8s-Secrets sind namespace-gebunden),
          # gerendert von systemd `gatus-secrets` (modules/gatus.nix).
          basicSecretFile = "/secrets-gatus/oidc-client-secret";
          scopeMaps.gatus-users = [ "openid" ];
          # Gatus schickt KEIN PKCE, kanidm erzwingt es (→ „InvalidState“). Vertretbar: vertraulicher
          # Client mit eigenem Secret, state/nonce prüft Gatus. Zurücknehmen, sobald Gatus PKCE kann.
          allowInsecureClientDisablePkce = true;
        };

        # Secret: web-mberger-oidc-secret.age — gleicher Klartext beim Konsumenten in nix-config/lab/secrets/.
        systems.oauth2.web-mberger = {
          displayName = "mberger-Webs (agentlab)";
          originUrl = map (h: "https://${h}/oauth2/callback") mbergerWebHosts;
          originLanding = "https://${builtins.head mbergerWebHosts}/";
          preferShortUsername = true;
          basicSecretFile = "/secrets-web-mberger/oidc-client-secret";
          scopeMaps.web-mberger-users = [
            "openid"
            "profile"
            "email"
          ];
        };
        # Home Assistant (nur im netbird-Mesh): öffentlicher PKCE-Client ohne Secret, wie
        # hass-oidc-auth es für Kanidm empfiehlt — nichts zwischen netcup und NAS synchron zu halten.
        systems.oauth2.homeassistant = {
          displayName = "Home Assistant";
          public = true;
          originUrl = "https://ha.mauritiusberger.de/auth/oidc/callback";
          originLanding = "https://ha.mauritiusberger.de/auth/oidc/welcome";
          preferShortUsername = true;
          scopeMaps.homeassistant-users = [
            "openid"
            "profile"
            "email"
            "groups"
          ];
        };

        # Eigener OIDC-Login fürs Hermes-Dashboard (nicht nur am Proxy); öffentlicher PKCE-Client.
        systems.oauth2.hermes-mberger = {
          displayName = "Hermes (mberger)";
          public = true;
          originUrl = "https://hermes.mberger.lab.mauritiusberger.de/auth/callback";
          originLanding = "https://hermes.mberger.lab.mauritiusberger.de/";
          preferShortUsername = true;
          scopeMaps.web-mberger-users = [
            "openid"
            "profile"
            "email"
          ];
        };

        # Tidy (modules/tidy.nix): oauth2-proxy davor, vertraulicher Client. Secret aus
        # agenix (tidy-oidc-secret.age), von systemd `tidy-secrets` zusätzlich nach `chat`
        # gerendert (k8s-Secrets sind namespace-gebunden).
        systems.oauth2.tidy = {
          displayName = "Tidy";
          originUrl = "https://tidy.mauritiusberger.de/oauth2/callback";
          originLanding = "https://tidy.mauritiusberger.de/";
          preferShortUsername = true;
          basicSecretFile = "/secrets-tidy/oidc-client-secret";
          scopeMaps.tidy-users = [
            "openid"
            "profile"
            "email"
          ];
        };

        # BrickLink-Dashboard (modules/bricklink-data/cluster.nix): oauth2-proxy auf dem NAS, nur im
        # netbird-Mesh erreichbar. Vertraulicher Client; Secret aus agenix (bricklink-oidc-secret.age,
        # gleicher Klartext in homelab/secrets/), von systemd `bricklink-data-secrets` nach `chat`.
        systems.oauth2.bricklink = {
          displayName = "BrickLink-Daten";
          originUrl = "https://bricklink.mauritiusberger.de/oauth2/callback";
          originLanding = "https://bricklink.mauritiusberger.de/";
          preferShortUsername = true;
          basicSecretFile = "/secrets-bricklink/oidc-client-secret";
          scopeMaps.bricklink-users = [
            "openid"
            "profile"
            "email"
          ];
        };

        # Admin-UI des LLM-Gateways (agentgateway auf dem NAS, nix-config nas-llm-gateway): oauth2-proxy
        # auf dem NAS, nur im netbird-Mesh. Vertraulicher Client; Secret aus agenix
        # (llm-admin-oidc-secret.age, gleicher Klartext in homelab/secrets/), gerendert von
        # modules/llm-edge.nix nach `chat`.
        systems.oauth2.llm-admin = {
          displayName = "LLM-Gateway";
          originUrl = "https://llm-admin.mauritiusberger.de/oauth2/callback";
          originLanding = "https://llm-admin.mauritiusberger.de/";
          preferShortUsername = true;
          basicSecretFile = "/secrets-llm-admin/oidc-client-secret";
          scopeMaps.llm-admins = [
            "openid"
            "profile"
            "email"
          ];
        };

        # Statistik alibaba-dresden.de: Dashboard stats.alibaba-dresden.de läuft als PHP bei KCS (Quelle
        # ~/projects/alibaba/website/src/php/puls). Öffentlicher PKCE-Client ohne Secret – so muss
        # kein Geheimnis zum Webhoster. `neu.` ist die Testumgebung dort (Dashboard unter /stats/).
        systems.oauth2.alibaba-statistik = {
          displayName = "Ali Baba – Statistik";
          public = true;
          originUrl = [
            "https://stats.alibaba-dresden.de/"
            "https://neu.alibaba-dresden.de/stats/"
          ];
          originLanding = "https://stats.alibaba-dresden.de/";
          preferShortUsername = true;
          scopeMaps.alibaba-statistik-users = [
            "openid"
            "profile"
          ];
        };

        # Natives Kanban/Dashboard des Signal-Hermes auf dem NAS (nix-config: nas-assistant/kanban-board),
        # nur im netbird-Mesh erreichbar; öffentlicher Client mit PKCE wie hermes-mberger.
        systems.oauth2.hermes-nas = {
          displayName = "Hermes (NAS)";
          public = true;
          originUrl = "https://hermes.lab.mauritiusberger.de/auth/callback";
          originLanding = "https://hermes.lab.mauritiusberger.de/";
          preferShortUsername = true;
          scopeMaps.web-mberger-users = [
            "openid"
            "profile"
            "email"
          ];
        };

        # Küche: Tandoor auf dem NAS (nix-config: homelab/modules/features/nas-kueche), nur im netbird-Mesh.
        # Tandoor meldet sich selbst an (django-allauth, openid_connect, provider_id "kanidm"); öffentlicher
        # PKCE-Client, allauth lässt das leere Secret weg. Tandoor verknüpft über preferred_username.
        systems.oauth2.kitchen = {
          displayName = "Küche";
          public = true;
          originUrl = "https://kitchen.mauritiusberger.de/accounts/oidc/kanidm/login/callback/";
          originLanding = "https://kitchen.mauritiusberger.de/";
          preferShortUsername = true;
          scopeMaps.kitchen-users = [
            "openid"
            "profile"
            "email"
          ];
        };

        systems.oauth2.open-webui = {
          displayName = "Open WebUI";
          originUrl = "${chatOrigin}/oauth/oidc/callback";
          originLanding = "${chatOrigin}/";
          # `name` statt `spn`: die OpenWebUI-Konten heißen "mberger", nicht "mberger@idm…".
          preferShortUsername = true;
          # Secret aus agenix, von kanidm-provision GESETZT; dieselbe Datei speist
          # OAUTH_CLIENT_SECRET in modules/openwebui.nix.
          basicSecretFile = "/secrets/oidc-client-secret";
          scopeMaps = {
            openwebui-admins = [
              "openid"
              "profile"
              "email"
              "groups"
            ];
            openwebui-users = [
              "openid"
              "profile"
              "email"
              "groups"
            ];
          };
          # Eigener Claim: der eingebaute `groups`-Claim liefert volle SPNs (…@idm…), auf die
          # OAUTH_ADMIN_ROLES nicht matcht.
          claimMaps.owui_roles = {
            joinType = "array";
            valuesByGroup = {
              openwebui-admins = [ "openwebui-admins" ];
              openwebui-users = [ "openwebui-users" ];
              openwebui-limited = [ "openwebui-limited" ];
            };
          };
        };
      };

      # ⚠️ Dieser Container darf bei einem Fehler NICHT sterben: ohne readinessProbe heißt
      # Pod-Ready „alle Container laufen" — ein CrashLoop legt den ganzen IdP still.
      provisionScript = ''
        provision() {
          set -euo pipefail
          for i in $(seq 1 60); do
            if curl -sS --insecure --max-time 2 https://127.0.0.1:8443 >/dev/null 2>&1; then break; fi
            if [ "$i" = 60 ]; then echo "kanidm kam in 120s nicht hoch" >&2; return 1; fi
            sleep 2
          done

          # ⚠️ Das idm_admin-Passwort existiert nur in diesem Container und wird bei JEDEM
          # Pod-Start neu gewürfelt. Wer es notiert, verliert es beim nächsten Restart, und
          # ein auf idm_admin enrolltes MFA wird mitgelöscht. Ist ausgerechnet das
          # Provisioning kaputt, gibt es kein Admin-Credential für Reset-Tokens — dann hilft
          # nur ein Pod-Restart (neues Passwort) und ein Blick ins Log.
          recover_out=$(kanidmd scripting recover-account -c /config/server.toml idm_admin)
          pw=$(printf '%s' "$recover_out" | jq -r .output)
          if [ -z "$pw" ] || [ "$pw" = "null" ]; then
            # BEWUSST ohne $recover_out: dessen JSON enthält das frische Passwort, und
            # Container-Logs kann jeder mit kubectl-Zugriff lesen.
            echo "idm_admin-Passwort nicht parsebar (Ausgabe unterdrueckt)" >&2
            return 1
          fi

          KANIDM_PROVISION_IDM_ADMIN_TOKEN="$pw" kanidm-provision \
            --accept-invalid-certs \
            --url https://127.0.0.1:8443 \
            --state /config/provision-state.json
        }

        if provision; then
          echo "provisioning ok"
        else
          echo "PROVISIONING FEHLGESCHLAGEN — kanidmd laeuft weiter, der Zustand ist aber" >&2
          echo "NICHT deckungsgleich mit der Config. Log oben pruefen, dann Pod neu starten." >&2
        fi
        exec sleep infinity
      '';
    in
    {
      age.secrets.web-mberger-oidc-secret.file = webMbergerSecretFile;

      # Muss VOR dem kanidm-Pod da sein, sonst hängt dessen Secret-Volume; Änderung → Pod neu,
      # damit kanidm-provision den neuen Wert setzt.
      systemd.services.web-mberger-oidc-secret = lib.mkIf (config.services.k3s.role == "server") {
        description = "chat/web-mberger-oidc aus agenix rendern";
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
          RuntimeDirectory = "web-mberger-oidc-secret"; # statt PrivateTmp, siehe k3s.nix
          Restart = "on-failure";
          RestartSec = 15;
        };
        restartTriggers = [ (builtins.hashFile "sha256" webMbergerSecretFile) ];
        script = ''
          set -euo pipefail
          for _ in $(seq 1 60); do k3s kubectl get ns chat >/dev/null 2>&1 && break || sleep 2; done
          tmp=$(mktemp -d -p "$RUNTIME_DIRECTORY")
          trap 'rm -rf "$tmp"' EXIT
          printf '%s' "$(cat ${config.age.secrets.web-mberger-oidc-secret.path})" > "$tmp/oidc-client-secret"
          out=$(k3s kubectl create secret generic web-mberger-oidc -n chat \
            --from-file="$tmp/oidc-client-secret" --dry-run=client -o yaml | k3s kubectl apply -f -)
          echo "$out"
          if ! echo "$out" | grep -q unchanged; then
            k3s kubectl -n chat rollout restart deploy/kanidm || true
          fi
        '';
      };

      services.k3s.manifests = lib.mkIf (config.services.k3s.role == "server") {
        kanidm.content = [
          {
            apiVersion = "v1";
            kind = "ConfigMap";
            metadata = {
              name = "kanidm-config";
              namespace = "chat";
            };
            data = {
              "server.toml" = serverToml;
              "nginx.conf" = nginxConf;
              "provision-state.json" = builtins.toJSON provisionState;
            };
          }
          {
            apiVersion = "v1";
            kind = "PersistentVolumeClaim";
            metadata = {
              name = "kanidm-data";
              namespace = "chat";
            };
            spec = {
              accessModes = [ "ReadWriteOnce" ];
              resources.requests.storage = "2Gi";
            };
          }
          {
            apiVersion = "apps/v1";
            kind = "Deployment";
            metadata = {
              name = "kanidm";
              namespace = "chat";
            };
            spec = {
              replicas = 1;
              # Recreate: EINE RWO-PVC (DB); RollingUpdate deadlockte am Volume.
              strategy.type = "Recreate";
              selector.matchLabels.app = "kanidm";
              template = {
                metadata = {
                  labels.app = "kanidm";
                  # kanidmd und kanidm-provision lesen nur beim Pod-Start — ohne diese Annotationen
                  # wirkt eine Änderung lautlos nicht. `hashFile` hasht den INHALT (Store-Pfad
                  # hinge am ganzen nix-config-Baum).
                  annotations = {
                    "checksum/oidc-secret" = builtins.hashFile "sha256" ../secrets/openwebui-oidc-secret.age;
                    "checksum/config" = builtins.hashString "sha256" (
                      builtins.toJSON {
                        inherit serverToml nginxConf;
                        state = provisionState;
                      }
                    );
                  };
                };
                spec = {
                  securityContext = {
                    runAsUser = 1000;
                    runAsGroup = 1000;
                    fsGroup = 1000;
                  };
                  volumes = [
                    {
                      name = "data";
                      persistentVolumeClaim.claimName = "kanidm-data";
                    }
                    {
                      name = "tls";
                      emptyDir = { };
                    }
                    {
                      name = "tmp";
                      emptyDir = { };
                    }
                    {
                      name = "config";
                      configMap.name = "kanidm-config";
                    }
                    {
                      name = "web-mberger-oidc-secret";
                      secret = {
                        secretName = "web-mberger-oidc";
                        items = [
                          {
                            key = "oidc-client-secret";
                            path = "oidc-client-secret";
                          }
                        ];
                      };
                    }
                    {
                      # Gerendert von modules/llm-edge.nix; optional wie tidy-oidc.
                      name = "llm-admin-oidc-secret";
                      secret = {
                        secretName = "llm-admin-oidc";
                        optional = true;
                        items = [
                          {
                            key = "oidc-client-secret";
                            path = "oidc-client-secret";
                          }
                        ];
                      };
                    }
                    {
                      # Gerendert von modules/bricklink-data/cluster.nix; optional wie tidy-oidc.
                      name = "bricklink-oidc-secret";
                      secret = {
                        secretName = "bricklink-oidc";
                        optional = true;
                        items = [
                          {
                            key = "oidc-client-secret";
                            path = "oidc-client-secret";
                          }
                        ];
                      };
                    }
                    {
                      # Gerendert von modules/tidy.nix. optional: fehlt es (Erst-Deploy,
                      # Modul entfernt), startet der IdP trotzdem — nur der Client bleibt ohne Secret.
                      name = "tidy-oidc-secret";
                      secret = {
                        secretName = "tidy-oidc";
                        optional = true;
                        items = [
                          {
                            key = "oidc-client-secret";
                            path = "oidc-client-secret";
                          }
                        ];
                      };
                    }
                    {
                      name = "gatus-oidc-secret";
                      secret = {
                        secretName = "gatus-oidc";
                        items = [
                          {
                            key = "oidc-client-secret";
                            path = "oidc-client-secret";
                          }
                        ];
                      };
                    }
                    {
                      # Nur der eine Key aus dem von modules/openwebui.nix gerenderten
                      # Secret — kanidm hat keinen Grund, die LLM-Keys zu sehen.
                      name = "oidc-secret";
                      secret = {
                        secretName = "open-webui-secrets";
                        items = [
                          {
                            key = "OAUTH_CLIENT_SECRET";
                            path = "oidc-client-secret";
                          }
                        ];
                      };
                    }
                  ];
                  initContainers = [
                    {
                      # Ein fehlender Index (z. B. OAuth2ConsentScopeMap) macht /ui/apps zur 500.
                      # `database reindex` geht nur OFFLINE, daher als initContainer; idempotent.
                      name = "db-reindex";
                      image = img.image;
                      imagePullPolicy = "IfNotPresent";
                      command = [
                        "/bin/kanidmd"
                        "database"
                        "reindex"
                        "-c"
                        "/config/server.toml"
                      ];
                      volumeMounts = [
                        {
                          name = "data";
                          mountPath = "/data";
                        }
                        {
                          name = "config";
                          mountPath = "/config";
                        }
                        {
                          name = "tmp";
                          mountPath = "/tmp";
                        }
                      ];
                    }
                    {
                      name = "tls-init";
                      image = img.image;
                      # IfNotPresent, NICHT Never (ErrImageNeverPull, s. modules/steinaberfeinde.nix).
                      imagePullPolicy = "IfNotPresent";
                      command = [
                        "/bin/bash"
                        "-ec"
                        ''
                          # Das emptyDir überlebt einen Node-Reboot (gleiche Pod-UID),
                          # tls-init läuft dann ein zweites Mal — und der 0400-Key vom
                          # ersten Lauf ist nicht überschreibbar ("Can't open
                          # /tls/key.pem for writing"). So am 2026-10-19 nach dem
                          # Neustart von netcup: kanidm in CrashLoop, mit ihm Gatus
                          # (OIDC-Issuer weg → panic) und jedes SSO-Login.
                          rm -f /tls/key.pem /tls/chain.pem
                          openssl req -x509 -newkey rsa:4096 -sha256 -nodes -days 3650 \
                            -subj "/CN=${domain}" \
                            -addext "subjectAltName=DNS:${domain},DNS:localhost,IP:127.0.0.1" \
                            -keyout /tls/key.pem -out /tls/chain.pem
                          chmod 0400 /tls/key.pem
                        ''
                      ];
                      volumeMounts = [
                        {
                          name = "tls";
                          mountPath = "/tls";
                        }
                      ];
                    }
                  ];
                  containers = [
                    {
                      name = "kanidmd";
                      image = img.image;
                      imagePullPolicy = "IfNotPresent";
                      command = [
                        "/bin/kanidmd"
                        "server"
                        "-c"
                        "/config/server.toml"
                      ];
                      volumeMounts = [
                        {
                          name = "data";
                          mountPath = "/data";
                        }
                        {
                          name = "tls";
                          mountPath = "/tls";
                          readOnly = true;
                        }
                        {
                          name = "config";
                          mountPath = "/config";
                        }
                        {
                          name = "tmp";
                          mountPath = "/tmp";
                        }
                      ];
                      resources = {
                        requests = {
                          cpu = "50m";
                          # Knapp (Betrieb ~30Mi), damit die Limit-Summe des Nodes nicht gegen 100 % läuft.
                          memory = "96Mi";
                        };
                        limits.memory = "384Mi";
                      };
                    }
                    {
                      name = "nginx";
                      image = img.image;
                      imagePullPolicy = "IfNotPresent";
                      command = [
                        "/bin/nginx"
                        "-c"
                        "/config/nginx.conf"
                        # -e vor dem Config-Parsing, sonst Rauschen „could not open error log file".
                        "-e"
                        "/dev/stderr"
                        "-g"
                        "daemon off;"
                      ];
                      ports = [ { containerPort = 8080; } ];
                      volumeMounts = [
                        {
                          name = "config";
                          mountPath = "/config";
                        }
                        {
                          name = "tmp";
                          mountPath = "/tmp";
                        }
                      ];
                      resources = {
                        requests = {
                          cpu = "10m";
                          memory = "16Mi"; # gemessen: 2Mi
                        };
                        limits.memory = "64Mi";
                      };
                    }
                    {
                      name = "provision";
                      image = img.image;
                      imagePullPolicy = "IfNotPresent";
                      command = [
                        "/bin/bash"
                        "-ec"
                        provisionScript
                      ];
                      volumeMounts = [
                        {
                          name = "data";
                          mountPath = "/data";
                        }
                        {
                          name = "config";
                          mountPath = "/config";
                        }
                        {
                          name = "gatus-oidc-secret";
                          mountPath = "/secrets-gatus";
                        }
                        {
                          name = "web-mberger-oidc-secret";
                          mountPath = "/secrets-web-mberger";
                          readOnly = true;
                        }
                        {
                          name = "tidy-oidc-secret";
                          mountPath = "/secrets-tidy";
                          readOnly = true;
                        }
                        {
                          name = "bricklink-oidc-secret";
                          mountPath = "/secrets-bricklink";
                          readOnly = true;
                        }
                        {
                          name = "llm-admin-oidc-secret";
                          mountPath = "/secrets-llm-admin";
                          readOnly = true;
                        }
                        {
                          name = "oidc-secret";
                          mountPath = "/secrets";
                          readOnly = true;
                        }
                        # /tls für interaktive kanidm-CLI-Aufrufe (Credential-Reset-Token); rustls lehnt
                        # das Self-Signed als `-C`-CA ab → `--accept-invalid-certs` nehmen.
                        {
                          name = "tls";
                          mountPath = "/tls";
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
                          memory = "32Mi"; # gemessen: 0Mi, schläft nach dem Provisioning
                        };
                        limits.memory = "192Mi";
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
              name = "kanidm";
              namespace = "chat";
            };
            spec = {
              selector.app = "kanidm";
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
              name = "idm-mauritiusberger-de";
              namespace = "chat";
            };
            spec = {
              # Cross-Namespace-parentRef geht ohne ReferenceGrant (Listener: from: All).
              # sectionName: NUR HTTPS — sonst wäre der IdP auch per Plaintext erreichbar.
              parentRefs = [
                {
                  name = "main";
                  namespace = "default";
                  kind = "Gateway";
                  sectionName = "https-idm";
                }
              ];
              hostnames = [ domain ];
              rules = [
                {
                  backendRefs = [
                    {
                      name = "kanidm";
                      port = 8080;
                    }
                  ];
                }
              ];
            };
          }
          {
            # :80 → 301 auf HTTPS; kollidiert NICHT mit dem ACME-Solver (s. modules/openwebui.nix).
            apiVersion = "gateway.networking.k8s.io/v1";
            kind = "HTTPRoute";
            metadata = {
              name = "idm-mauritiusberger-de-redirect";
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
              hostnames = [ domain ];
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

{ inputs, self, ... }:
{
  # ⚠️ Der Port IST das Credential des Claude-Max-Abos: keine HTTPRoute, CNP nur für open-webui,
  # und die Claude-Modelle bleiben in OpenWebUI OHNE Grant (damit nur für Admins sichtbar).
  # Registry- statt nix:0-Image: Meridian startet die CLI als `node <pfad>`, nixpkgs'
  # claude-code ist aber ein kompiliertes Binary (Exit 127). Update: Digest per
  #   skopeo inspect --raw docker://ghcr.io/rynfar/meridian:<tag>
  # holen und unten eintragen.
  # Egress bewusst offen: das SDK spricht mehrere Anthropic-Endpunkte, eine Allowlist bräche lautlos.
  flake.modules.nixos.meridian =
    {
      lib,
      config,
      pkgs,
      ...
    }:
    let
      # 1.63.0, linux/arm64. Bewusst der Manifest-Digest der Architektur, nicht der Index.
      image = "ghcr.io/rynfar/meridian@sha256:9233b3b8e087bfead5d96922f5999c6b8c9968e15685282e80ee0573ced35421";
      tokenFile = inputs.nix-config + "/base/secrets/claude-code-oauth-token.age";
    in
    {
      # Welt-übergreifend: dasselbe Token treibt features.meridian auf dem Mac.
      age.secrets.claude-code-oauth-token.file = tokenFile;

      systemd.services.meridian-secrets = lib.mkIf (config.services.k3s.role == "server") {
        description = "chat/meridian-secrets aus agenix rendern";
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
          RuntimeDirectory = "meridian-secrets"; # statt PrivateTmp, siehe k3s.nix
          Restart = "on-failure";
          RestartSec = 15;
        };
        # Ohne restartTriggers liefe der oneshot nach einer Token-Rotation nie wieder.
        restartTriggers = [ (builtins.hashFile "sha256" tokenFile) ];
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
          printf '%s' "$(cat ${config.age.secrets.claude-code-oauth-token.path})" \
            > "$tmp/CLAUDE_CODE_OAUTH_TOKEN"

          out=$(k3s kubectl create secret generic meridian-secrets -n chat \
            --from-file="$tmp/CLAUDE_CODE_OAUTH_TOKEN" \
            --dry-run=client -o yaml | k3s kubectl apply -f -)
          echo "$out"
          if ! echo "$out" | grep -q 'unchanged'; then
            echo "Token geändert → meridian neu starten"
            k3s kubectl -n chat rollout restart deploy/meridian || true
          fi
        '';
      };

      services.k3s.manifests = lib.mkIf (config.services.k3s.role == "server") {
        meridian.content = [
          {
            # ⚠️ Ohne /etc/machine-id (32-stelliger Hex) scheitert JEDE Anfrage mit HTTP 500
            # „cannot capture lock owner process incarnation" (Meridians Session-Lock).
            # Wert beliebig, kein Geheimnis; fest, damit er über Pod-Neustarts stabil bleibt.
            apiVersion = "v1";
            kind = "ConfigMap";
            metadata = {
              name = "meridian-machine-id";
              namespace = "chat";
            };
            data."machine-id" = "a3f1c47b90e24d6f8b5e2c7d19a04f63";
          }
          {
            apiVersion = "apps/v1";
            kind = "Deployment";
            metadata = {
              name = "meridian";
              namespace = "chat";
            };
            spec = {
              replicas = 1;
              strategy.type = "Recreate";
              selector.matchLabels.app = "meridian";
              template = {
                metadata = {
                  labels.app = "meridian";
                  # env kommt aus dem Secret und wird nur beim Containerstart gelesen.
                  annotations."checksum/token" = builtins.hashFile "sha256" tokenFile;
                };
                spec = {
                  securityContext = {
                    runAsUser = 1000;
                    runAsGroup = 1000;
                    fsGroup = 1000;
                  };
                  volumes = [
                    {
                      # ~/.claude ephemer: die Identität kommt aus dem Token, nicht von hier.
                      name = "home";
                      emptyDir = { };
                    }
                    {
                      name = "tmp";
                      emptyDir = { };
                    }
                    {
                      name = "machine-id";
                      configMap.name = "meridian-machine-id";
                    }
                  ];
                  containers = [
                    {
                      name = "meridian";
                      inherit image;
                      # Digest-gepinnt ⇒ IfNotPresent reicht.
                      imagePullPolicy = "IfNotPresent";
                      ports = [ { containerPort = 3456; } ];
                      env = [
                        {
                          # 0.0.0.0 statt 127.0.0.1-Default, sonst aus dem Pod-Netz nicht
                          # erreichbar; den Zugriff beschränkt die CNP.
                          name = "MERIDIAN_HOST";
                          value = "0.0.0.0";
                        }
                        {
                          name = "MERIDIAN_PORT";
                          value = "3456";
                        }
                        {
                          # Upstream-Image legt den User `claude` mit diesem HOME an; das SDK
                          # sucht dort ~/.claude.
                          name = "HOME";
                          value = "/home/claude";
                        }
                        {
                          name = "CLAUDE_CODE_OAUTH_TOKEN";
                          valueFrom.secretKeyRef = {
                            name = "meridian-secrets";
                            key = "CLAUDE_CODE_OAUTH_TOKEN";
                          };
                        }
                      ];
                      volumeMounts = [
                        {
                          name = "home";
                          mountPath = "/home/claude";
                        }
                        {
                          name = "tmp";
                          mountPath = "/tmp";
                        }
                        {
                          # subPath: legt GENAU diese Datei an, ohne das /etc des Images
                          # zu verdecken (dort liegen u.a. die CA-Zertifikate).
                          name = "machine-id";
                          mountPath = "/etc/machine-id";
                          subPath = "machine-id";
                          readOnly = true;
                        }
                      ];
                      readinessProbe = {
                        httpGet = {
                          path = "/v1/models";
                          port = 3456;
                        };
                        initialDelaySeconds = 10;
                        periodSeconds = 10;
                        failureThreshold = 12;
                      };
                      # Bewusst knapp (Node-Limits schon überbucht): ein Node-Prozess + claude-CLI.
                      resources = {
                        requests = {
                          cpu = "50m";
                          memory = "192Mi";
                        };
                        limits.memory = "640Mi";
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
              name = "meridian";
              namespace = "chat";
            };
            spec = {
              selector.app = "meridian";
              ports = [
                {
                  name = "http";
                  port = 3456;
                  targetPort = 3456;
                }
              ];
            };
          }
          {
            apiVersion = "cilium.io/v2";
            kind = "CiliumNetworkPolicy";
            metadata = {
              name = "meridian-only-from-open-webui";
              namespace = "chat";
            };
            spec = {
              endpointSelector.matchLabels.app = "meridian";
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
                          port = "3456";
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

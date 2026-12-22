{ inputs, ... }:
{
  # Öffentlicher Eingang des LLM-Gateways (agentgateway auf dem NAS, nix-config/homelab/modules/
  # features/nas-llm-gateway). Der NAS ist von hier nicht erreichbar, er hält selbst einen
  # Reverse-Tunnel offen:
  #   Internet → Gateway (Listener https-llm, nur net.llmGateway.paths) → Svc llm/relay (EndpointSlice = Host)
  #   → socat <publicIp>:relay → sshd 127.0.0.1:tunnel (ssh -R vom NAS) → NAS 127.0.0.1:api
  # Auth macht der NAS (Virtual Keys); ohne Key 401 – darauf prüft Gatus (modules/gatus.nix).
  # Port relay ist in der Host-Firewall NICHT offen (modules/k3s.nix), tunnel lauscht nur auf
  # Loopback. Dazu: Secret des Kanidm-Clients llm-admin (Admin-UI im Mesh, modules/kanidm.nix).
  flake.modules.nixos.llm-edge =
    {
      config,
      lib,
      pkgs,
      ...
    }:
    let
      net = import (inputs.nix-config + "/base/_network.nix");
      keys = import (inputs.nix-config + "/base/_keys.nix");
      p = net.llmGateway.ports;
      hostIp = net.sites.netcup.publicIp;
      ns = "llm";
      isServer = config.services.k3s.role == "server";
      oidcFile = ../secrets/llm-admin-oidc-secret.age;
    in
    lib.mkIf isServer {
      age.secrets.llm-admin-oidc-secret.file = oidcFile;

      # Nur Reverse-Forward auf genau 127.0.0.1:tunnel. `port-forwarding` MUSS neben `restrict`
      # stehen (Grund: modules/backup-store.nix); permitopen auf einen toten Port sperrt `-L`.
      users.groups.llm-tunnel = { };
      users.users.llm-tunnel = {
        isSystemUser = true;
        group = "llm-tunnel";
        description = "Nur-Reverse-Forward des NAS für die öffentliche LLM-API";
        shell = "${pkgs.shadow}/bin/nologin";
        openssh.authorizedKeys.keys = [
          ''restrict,port-forwarding,permitlisten="127.0.0.1:${toString p.tunnel}",permitopen="127.0.0.1:1" ${keys.services.llm-tunnel}''
        ];
      };

      # Halboffene Sitzung (NAS-Absturz, Stromausfall, Leitungswechsel) hielte 127.0.0.1:tunnel sonst bis
      # zum TCP-Timeout (≥15 min) belegt, jeder neue `-R` scheiterte. So räumt sshd nach ~45 s ab.
      services.openssh.extraConfig = lib.mkAfter ''
        Match User llm-tunnel
          ClientAliveInterval 15
          ClientAliveCountMax 3
      '';

      # Envoy erreicht keine Loopback-Adresse (EndpointSlices verbieten 127.0.0.0/8): socat hebt
      # den Tunnel auf die Host-Adresse. Steht der Tunnel nicht, endet die Verbindung sofort → 503.
      # ⚠️ Keine Sandbox mit Mount-Namespace (DynamicUser, Protect*, Private*): bei ~3100 k3s-Mounts
      # hing der Aufbau minutenlang im Kernel (get_dominating_id). Fester Nutzer, Rest ohne Mounts.
      # ⚠️ mss = MTU von cilium_host (1500) − 40: die Verbindung kommt über lo (MTU 65536), Antworten leitet das
      # Masquerade aber auf cilium_host um. Ohne Grenze verwirft der Kernel sie als zu groß (EMSGSIZE), und der
      # Socket lernt die MTU nie: alle ~10 min (Ablauf des Routen-Caches) hing eine Antwort > 1500 Byte für immer.
      users.groups.llm-relay = { };
      users.users.llm-relay = {
        isSystemUser = true;
        group = "llm-relay";
        description = "socat-Relay des LLM-Gateways";
      };
      systemd.services.llm-relay = {
        description = "LLM-Gateway: Host-Adresse → Reverse-Tunnel des NAS";
        after = [ "network-online.target" ];
        wants = [ "network-online.target" ];
        wantedBy = [ "multi-user.target" ];
        serviceConfig = {
          ExecStart = lib.escapeShellArgs [
            (lib.getExe pkgs.socat)
            "TCP-LISTEN:${toString p.relay},bind=${hostIp},fork,reuseaddr,mss=1460"
            "TCP:127.0.0.1:${toString p.tunnel}"
          ];
          User = "llm-relay";
          Group = "llm-relay";
          Restart = "always";
          RestartSec = 5;
          NoNewPrivileges = true;
          CapabilityBoundingSet = "";
          RestrictSUIDSGID = true;
          LockPersonality = true;
          RestrictAddressFamilies = [ "AF_INET" ];
          SystemCallArchitectures = "native";
        };
      };

      # Client-Secret des kanidm-OAuth2-Clients "llm-admin" für kanidm-provision (basicSecretFile).
      # GLEICHER Klartext wie nix-config/homelab/secrets/llm-admin-oidc-secret.age (oauth2-proxy).
      systemd.services.llm-admin-secrets = {
        description = "chat/llm-admin-oidc aus agenix rendern";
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
          RuntimeDirectory = "llm-admin-secrets"; # statt PrivateTmp, siehe k3s.nix
          Restart = "on-failure";
          RestartSec = 15;
        };
        restartTriggers = [ (builtins.hashFile "sha256" oidcFile) ];
        script = ''
          set -euo pipefail
          for _ in $(seq 1 90); do
            k3s kubectl get ns chat >/dev/null 2>&1 && break
            sleep 2
          done
          tmp=$(mktemp -d -p "$RUNTIME_DIRECTORY")
          trap 'rm -rf "$tmp"' EXIT
          printf '%s' "$(cat ${config.age.secrets.llm-admin-oidc-secret.path})" > "$tmp/oidc-client-secret"
          out=$(k3s kubectl -n chat create secret generic llm-admin-oidc \
            --from-file="$tmp/oidc-client-secret" --dry-run=client -o yaml | k3s kubectl apply -f -)
          echo "$out"
          if ! echo "$out" | grep -q unchanged; then
            # kanidm-provision liest das Secret nur beim Pod-Start.
            k3s kubectl -n chat rollout restart deploy/kanidm || true
          fi
        '';
      };

      services.k3s.manifests.llm-edge.content = [
        {
          apiVersion = "v1";
          kind = "Namespace";
          metadata.name = ns;
        }
        {
          # Ohne Selektor: die Endpunkte stehen in der EndpointSlice darunter (= Host-Adresse).
          apiVersion = "v1";
          kind = "Service";
          metadata = {
            name = "relay";
            namespace = ns;
          };
          spec.ports = [
            {
              name = "http";
              port = p.relay;
              targetPort = p.relay;
            }
          ];
        }
        {
          apiVersion = "discovery.k8s.io/v1";
          kind = "EndpointSlice";
          metadata = {
            name = "relay-host";
            namespace = ns;
            labels."kubernetes.io/service-name" = "relay";
          };
          addressType = "IPv4";
          ports = [
            {
              name = "http";
              port = p.relay;
              protocol = "TCP";
            }
          ];
          endpoints = [ { addresses = [ hostIp ]; } ];
        }
        {
          apiVersion = "gateway.networking.k8s.io/v1";
          kind = "HTTPRoute";
          metadata = {
            name = "api";
            namespace = ns;
          };
          spec = {
            # Listener: charts/root-app/templates/gateway.yaml (wirkt erst nach Push, ArgoCD).
            parentRefs = [
              {
                name = "main";
                namespace = "default";
                kind = "Gateway";
                sectionName = "https-llm";
              }
            ];
            hostnames = [ net.domains.llm ];
            # Nur die API-Pfade aus net.llmGateway.paths (exakt); alles andere beantwortet das Gateway
            # mit 404. Das Gateway auf dem NAS prüft dieselbe Liste noch einmal (Relay ist im Cluster
            # direkt erreichbar).
            rules = [
              {
                matches = map (path: {
                  path = {
                    type = "Exact";
                    value = path;
                  };
                }) net.llmGateway.paths;
                backendRefs = [
                  {
                    name = "relay";
                    port = p.relay;
                  }
                ];
                # Lange Antworten (Streams, Reasoning) dürfen 15 min laufen; Envoys Default (15 s)
                # würde sie abschneiden.
                timeouts = {
                  request = "900s";
                  backendRequest = "900s";
                };
              }
            ];
          };
        }
      ];
    };
}

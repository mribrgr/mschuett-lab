{
  inputs,
  self,
  ...
}:
{
  # velero pusht hierher, das NAS HOLT ab (`ssh -N -L` + rclone) — so kennt der Cluster kein
  # NAS-Credential und es gibt keinen Inbound-Pfad ins Heimnetz. Zwischenlager, kein Backup-Ziel:
  # kurze TTL, Historie auf dem NAS. k3s-Manifest statt ArgoCD (Grund: modules/steinaberfeinde.nix).
  # ⚠️ velero-AWS-Plugin, BSL `staging` und zweiter Schedule liegen im Chart-Repo
  # (not-just-a-developer.com, deploy/chart/values.yaml) — dort ist velero Chart-Abhängigkeit.
  perSystem =
    {
      pkgs,
      system,
      ...
    }:
    {
      packages.backup-store-image =
        let
          # Eigene pkgs-Instanz mit Overlay (Grund: modules/steinaberfeinde.nix).
          pkgsSnap = import inputs.nixpkgs {
            inherit system;
            overlays = [ inputs.nix-snapshotter.overlays.default ];
          };
          nixSnapshotter = pkgsSnap.nix-snapshotter;

          garage = pkgs.garage_2;
          configPath = "/etc/garage/garage.toml";

          # Garage 2.3: `bucket create` auf Bestehendem und `key import` → Exit 1,
          # `bucket allow` wiederholt → Exit 0.
          # ⚠️ KEINE Pipe von `garage` in früh aussteigende Konsumenten (`grep -q`): garage
          # panickt an SIGPIPE, mit pipefail bricht das Skript ab. Ausgabe in Variablen.
          bootstrap = pkgs.writeShellScript "backup-store-bootstrap" ''
            set -euo pipefail
            # Ohne copyToRoot hat das Image kein /bin — der PATH MUSS aus dem
            # Store kommen, sonst findet die Shell weder `seq` noch `sleep`.
            # Nebeneffekt und Absicht: die Referenz zieht coreutils in die Closure.
            export PATH="${pkgs.lib.makeBinPath [ pkgs.coreutils ]}"

            g() { ${garage}/bin/garage -c ${configPath} "$@"; }

            # Der Server braucht nach dem Start einen Moment, bis er RPC annimmt.
            for _ in $(seq 1 60); do
              g status >/dev/null 2>&1 && break
              sleep 1
            done
            g status >/dev/null

            nodeid="$(g node id -q)"
            node="''${nodeid%%@*}"

            status="$(g status)"
            if [[ $status == *"NO ROLE ASSIGNED"* ]]; then
              echo "backup-store: Node $node ohne Rolle — Layout wird zugewiesen"
              g layout assign -z netcup -c 15G "$node"
            fi

            # Getrennt geprüft, nicht als else-Zweig: heilt ein zugewiesenes,
            # aber nie angewendetes Layout. Die Zielversion nennt garage selbst.
            layout="$(g layout show)"
            if [[ $layout == *"STAGED ROLE CHANGES"* ]]; then
              if [[ $layout =~ layout\ apply\ --version\ ([0-9]+) ]]; then
                echo "backup-store: Layout-Version ''${BASH_REMATCH[1]} wird angewendet"
                g layout apply --version "''${BASH_REMATCH[1]}"
              else
                echo "backup-store: staged Änderungen ohne Zielversion in 'layout show'" >&2
                exit 1
              fi
            fi

            # Bis die Partitionen verteilt sind, antwortet jeder Bucket-Aufruf
            # mit "Layout not ready".
            for _ in $(seq 1 60); do
              g bucket list >/dev/null 2>&1 && break
              sleep 1
            done

            buckets="$(g bucket list)"
            if [[ ! $buckets =~ (^|[[:space:]])velero([[:space:]]|$) ]]; then
              echo "backup-store: Bucket velero wird angelegt"
              g bucket create velero
            fi

            keys="$(g key list)"

            # velero schreibt: RW. Der Key steht im k8s-Secret der BSL.
            if [[ ! $keys =~ (^|[[:space:]])"$GARAGE_VELERO_KEY_ID"([[:space:]]|$) ]]; then
              echo "backup-store: velero-Key wird importiert"
              g key import "$GARAGE_VELERO_KEY_ID" "$GARAGE_VELERO_SECRET" --yes -n velero-writer
            fi
            g bucket allow --read --write velero --key "$GARAGE_VELERO_KEY_ID"

            # Das NAS liest nur. Kein --write: ein kompromittiertes NAS darf die
            # Quelle nicht verändern, es soll sie spiegeln.
            if [[ ! $keys =~ (^|[[:space:]])"$GARAGE_NAS_KEY_ID"([[:space:]]|$) ]]; then
              echo "backup-store: NAS-Lesekey wird importiert"
              g key import "$GARAGE_NAS_KEY_ID" "$GARAGE_NAS_SECRET" --yes -n nas-reader
            fi
            g bucket allow --read velero --key "$GARAGE_NAS_KEY_ID"
          '';

          # Bootstrap NEBEN dem Server (braucht ihn laufend); alle 10 min wiederholt, das
          # korrigiert auch Drift.
          entrypoint = pkgs.writeShellScript "backup-store-entrypoint" ''
            set -euo pipefail
            export PATH="${pkgs.lib.makeBinPath [ pkgs.coreutils ]}"

            # Garage legt metadata_dir/data_dir nicht selbst an; das PVC kommt leer.
            mkdir -p /var/lib/garage/meta /var/lib/garage/data

            (
              while true; do
                if ${bootstrap}; then
                  sleep 600
                else
                  echo "backup-store: Bootstrap fehlgeschlagen, neuer Versuch in 30s" >&2
                  sleep 30
                fi
              done
            ) &

            exec ${garage}/bin/garage -c ${configPath} server
          '';
        in
        nixSnapshotter.buildImage {
          name = "backup-store";
          resolvedByNix = true;
          # ⚠️ KEIN `copyToRoot`: damit startet der Container nie („config-….json: not a
          # directory", CreateContainerError). Ohne /bin/sh für `kubectl exec` den Pfad mitgeben:
          #   kubectl -n backup-store exec deploy/backup-store -- \
          #     ${garage}/bin/garage -c ${configPath} status
          config.entrypoint = [ "${entrypoint}" ];
        };
    };

  flake.modules.nixos.backup-store =
    {
      config,
      pkgs,
      lib,
      ...
    }:
    let
      img = self.packages.${pkgs.stdenv.hostPlatform.system}.backup-store-image;

      ns = "backup-store";
      # Gepinnte ClusterIP: `permitopen` im authorized_keys des Tunnel-Users nimmt nur eine
      # LITERALE Adresse. Niedrig im service-cidr, weil dynamische IPs aus dem oberen Band kommen.
      clusterIp = "10.70.0.30";
      s3Port = 3900;

      # Privater Teil: homelab/secrets/nas-pull-ssh-key.age (NAS).
      nasPullKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPh+4SKqGfFVm12R2UnS2thRhr0VVgmFEyslqwDMAzu5 nas-pull@nas";

      envSecret = ../secrets/backup-store-env.age;
      credSecret = ../secrets/velero-staging-credentials.age;

      # Ohne das läuft der Secret-Oneshot nach einem Secret-Wechsel NIE wieder.
      secretsChecksum = builtins.hashString "sha256" (
        builtins.concatStringsSep ":" (
          map (f: builtins.hashFile "sha256" f) [
            envSecret
            credSecret
          ]
        )
      );

      garageToml = ''
        metadata_dir = "/var/lib/garage/meta"
        data_dir = "/var/lib/garage/data"
        db_engine = "lmdb"

        # Eine Node, eine Kopie. Redundanz ist hier nicht die Aufgabe: dieser
        # Store ist Zwischenlager, die belastbare Kopie liegt auf dem NAS
        # (raidz2 + Snapshots).
        replication_factor = 1

        # RPC redet nur mit sich selbst — Loopback genügt und ist damit von
        # außen nicht erreichbar.
        rpc_bind_addr = "127.0.0.1:3901"
        rpc_public_addr = "127.0.0.1:3901"

        [s3_api]
        # Muss 0.0.0.0 sein: hier kommen velero (aus dem Pod-Netz) und der
        # SSH-Tunnel des NAS (über den Host) an.
        api_bind_addr = "0.0.0.0:${toString s3Port}"
        # Frei wählbar, muss aber auf JEDER Client-Seite identisch stehen
        # (BSL-config.region, rclone, kopia) — die S3-Signatur rechnet sie mit.
        s3_region = "garage"

        [admin]
        # Die CLI läuft im selben Container, also Loopback.
        api_bind_addr = "127.0.0.1:3903"
      '';

      # Wirkt NUR auf das Objekt, das es trägt (nicht über die Namespace) — daher an PVC und
      # Pod, sonst sichert velero diesen Store in sich selbst.
      excludeLabel = {
        "velero.io/exclude-from-backup" = "true";
      };
    in
    {
      age.secrets = {
        backup-store-env.file = envSecret;
        velero-staging-credentials.file = credSecret;
      };

      # `port-forwarding` MUSS neben `restrict` stehen — `restrict` sperrt auch Port-Forwarding,
      # `permitopen` allein hebt das nicht auf.
      users.groups.nas-pull = { };
      users.users.nas-pull = {
        isSystemUser = true;
        group = "nas-pull";
        description = "Nur-Forwarding-Zugang des NAS zum backup-store";
        # Scheitert der Tunnel mit "This account is currently not available": pkgs.bash
        # nehmen — die Begrenzung macht `restrict`, nicht die Shell.
        shell = "${pkgs.shadow}/bin/nologin";
        openssh.authorizedKeys.keys = [
          ''restrict,port-forwarding,permitopen="${clusterIp}:${toString s3Port}" ${nasPullKey}''
        ];
      };

      services.k3s.manifests = lib.mkIf (config.services.k3s.role == "server") {
        backup-store.content = [
          {
            apiVersion = "v1";
            kind = "Namespace";
            metadata.name = ns;
          }
          {
            apiVersion = "v1";
            kind = "ConfigMap";
            metadata = {
              name = "garage-config";
              namespace = ns;
            };
            # Als Verzeichnis gemountet (nicht subPath): der Mountpunkt muss nicht im Image existieren.
            data."garage.toml" = garageToml;
          }
          {
            apiVersion = "v1";
            kind = "PersistentVolumeClaim";
            metadata = {
              name = "garage-data";
              namespace = ns;
              labels = excludeLabel;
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
              name = "backup-store";
              namespace = ns;
            };
            spec = {
              replicas = 1;
              selector.matchLabels.app = "backup-store";
              # Recreate: LMDB verträgt keinen zweiten Schreiber auf dem RWO-Volume.
              strategy.type = "Recreate";
              template = {
                metadata.labels = {
                  app = "backup-store";
                }
                // excludeLabel;
                spec = {
                  containers = [
                    {
                      name = "garage";
                      # IfNotPresent, nicht Never (ErrImageNeverPull, s. modules/steinaberfeinde.nix).
                      image = img.image;
                      imagePullPolicy = "IfNotPresent";
                      envFrom = [ { secretRef.name = "backup-store-env"; } ];
                      ports = [
                        {
                          name = "s3";
                          containerPort = s3Port;
                        }
                      ];
                      volumeMounts = [
                        {
                          name = "data";
                          mountPath = "/var/lib/garage";
                        }
                        {
                          name = "config";
                          mountPath = "/etc/garage";
                        }
                      ];
                      readinessProbe.tcpSocket.port = s3Port;
                      livenessProbe = {
                        tcpSocket.port = s3Port;
                        initialDelaySeconds = 30;
                      };
                      resources = {
                        requests = {
                          cpu = "50m";
                          memory = "128Mi";
                        };
                        # Kein CPU-Limit (Throttling verzögerte nur velero-Uploads); Speicher
                        # gedeckelt, weil LMDB-Caches sonst wachsen.
                        limits.memory = "512Mi";
                      };
                    }
                  ];
                  volumes = [
                    {
                      name = "data";
                      persistentVolumeClaim.claimName = "garage-data";
                    }
                    {
                      name = "config";
                      configMap.name = "garage-config";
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
              name = "backup-store";
              namespace = ns;
            };
            spec = {
              type = "ClusterIP";
              clusterIP = clusterIp;
              selector.app = "backup-store";
              ports = [
                {
                  name = "s3";
                  port = s3Port;
                  targetPort = s3Port;
                }
              ];
            };
          }
        ];
      };

      # agenix → zwei k8s-Secrets: backup-store/backup-store-env (RPC, Admin-Token, S3-Keys)
      # und default/velero-staging-credentials (AWS-Credential-Datei für die BSL).
      systemd.services.backup-store-secrets = {
        description = "k8s-Secrets des backup-store aus agenix rendern";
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
          PrivateTmp = true;
          # Ohne Restart bliebe ein Fehlschlag (k3s-Kaltstart länger als die Warteschleife) endgültig.
          Restart = "on-failure";
          RestartSec = 15;
        };
        restartTriggers = [ secretsChecksum ];
        script = ''
          set -euo pipefail
          ready=""
          for _ in $(seq 1 60); do
            if k3s kubectl get ns ${ns} >/dev/null 2>&1; then ready=yes; break; fi
            sleep 2
          done
          if [ -z "$ready" ]; then
            echo "Namespace ${ns} kam in 120s nicht — Unit scheitert absichtlich" >&2
            exit 1
          fi

          # --from-env-file: die agenix-Datei ist schon KEY=VALUE pro Zeile.
          out=$(k3s kubectl create secret generic backup-store-env -n ${ns} \
            --from-env-file=${config.age.secrets.backup-store-env.path} \
            --dry-run=client -o yaml | k3s kubectl apply -f -)
          echo "$out"

          # velero erwartet eine AWS-Credential-DATEI unter dem Key, den die BSL
          # in `credential.key` nennt.
          k3s kubectl create secret generic velero-staging-credentials -n default \
            --from-file=cloud=${config.age.secrets.velero-staging-credentials.path} \
            --dry-run=client -o yaml | k3s kubectl apply -f -

          # envFrom wird nur beim Containerstart gelesen. Nur bei echter Änderung
          # rollen, sonst startet jeder Boot den Pod neu (Muster: openwebui.nix).
          if ! echo "$out" | grep -q 'unchanged'; then
            echo "Secret geändert → backup-store wird neu gestartet"
            k3s kubectl -n ${ns} rollout restart deploy/backup-store || true
          fi
        '';
      };
    };
}

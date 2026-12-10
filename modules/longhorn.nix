{ inputs, ... }:
{
  # ⚠️ VORBEREITUNG — NICHT AKTIV (bewusst nicht in hosts/netcup/netcup.nix importiert).
  # Sinnvoll erst mit weiteren Nodes (Single-Node: keine Replikation). Vor dem Einschalten,
  # sonst drohen kaputte Volumes:
  #  1. NixOS-Pfade (longhorn#2166): Kyverno-PATH-Policy laut nixpkgs-k3s-STORAGE.md,
  #     NixOS-gepatchte Community-Images, oder bei local-path + nodeSelector bleiben.
  #  2. Backup-Target: der NFS-Export des NAS ist auf mesh.cidr beschränkt, netcup ist
  #     nicht im netbird-Mesh.
  #  3. local-path-PVCs migrieren nicht automatisch (velero-Restore pro Volume).
  flake.modules.nixos.longhorn =
    {
      config,
      pkgs,
      lib,
      ...
    }:
    let
      net = import (inputs.nix-config + "/base/_network.nix");
    in
    {
      # Longhorn braucht iscsid auf JEDEM Node (Volumes per iSCSI).
      services.openiscsi = {
        enable = true;
        # Muss clusterweit eindeutig sein.
        name = "${config.networking.hostName}-initiatorhost";
      };

      # NFS-Client: Backup-Target (NAS) und Longhorns RWX-Volumes.
      environment.systemPackages = [ pkgs.nfs-utils ];

      services.k3s.manifests = lib.mkIf (config.services.k3s.role == "server") {
        longhorn.content = [
          {
            apiVersion = "helm.cattle.io/v1";
            kind = "HelmChart";
            metadata = {
              name = "longhorn";
              namespace = "kube-system";
            };
            spec = {
              repo = "https://charts.longhorn.io";
              chart = "longhorn";
              version = "1.12.0";
              targetNamespace = "longhorn-system";
              createNamespace = true;
              valuesContent = ''
                defaultSettings:
                  # Ein Node → nur eine Replica möglich. Beim Merge auf 2–3 hochziehen,
                  # sonst meldet Longhorn "Degraded" für jedes Volume.
                  defaultReplicaCount: 1

                  # Backup-Ziel: NFS-Export des NAS. Longhorn kann NFS direkt, deshalb
                  # dort bewusst kein MinIO/S3 (ein Dienst weniger, keine Credentials).
                  #
                  # ⚠️ PLATZHALTER — die Adresse muss die netbird-Mesh-IP des NAS sein,
                  # nicht die LAN-Adresse ${net.sites.home.hosts.nas}: netcup steht nicht
                  # im Heimnetz. Eintragen, sobald das Mesh existiert und
                  # base/_network.nix mesh.cidr verifiziert ist.
                  # backupTarget: nfs://<nas-mesh-ip>:/srv/backup/longhorn

                  # local-path bleibt vorerst Default-StorageClass; Longhorn wird
                  # explizit angefordert, bis die Migration durch ist.
                  defaultDataLocality: disabled

                persistence:
                  defaultClass: false
                  defaultClassReplicaCount: 1
              '';
            };
          }
        ];
      };
    };
}

{ self, inputs, ... }:
{
  # netcup VPS 1000 ARM G11 SE (aarch64, 6 Kerne, 7,7 GiB RAM) — Single-Node k3s.
  # ⚠️ Das facter.json im Repo-Root stammt vom VORGÄNGER-Server — nicht verwenden. Ein
  # korrektes entsteht nur im kexec-Installer:
  #   nixos-anywhere --generate-hardware-config nixos-facter ./facter.json
  # Bis dahin beschreibt dieses Modul die Hardware explizit.
  configurations.nixos.netcup.module =
    { lib, ... }:
    {
      imports = [
        self.outputs.modules.nixos.disko
        self.outputs.modules.nixos.netcup-disk-config
        self.outputs.modules.nixos.ssh
        self.outputs.modules.nixos.user-root
        self.outputs.modules.nixos.secrets
        self.outputs.modules.nixos.k3s-netcup
        # k3s-Bootstrap: existiert VOR ArgoCD, damit Controller und CRDs da sind, bevor ArgoCD
        # SealedSecrets/ClusterIssuer synct.
        self.outputs.modules.nixos.sealed-secrets
        self.outputs.modules.nixos.cert-manager
        self.outputs.modules.nixos.argocd

        self.outputs.modules.nixos.gateway
        self.outputs.modules.nixos.steinaberfeinde

        self.outputs.modules.nixos.chat-namespace
        self.outputs.modules.nixos.kanidm
        self.outputs.modules.nixos.openwebui
        self.outputs.modules.nixos.chat-e2e
        self.outputs.modules.nixos.meridian
        self.outputs.modules.nixos.qdrant
        self.outputs.modules.nixos.searxng
        # Dateien tidy (Max + Mauritius), Kanidm-Login; Listener in charts/root-app.
        self.outputs.modules.nixos.tidy

        # Braucht zwei Credentials von Hand (docs/bricklink-mcp.md).
        self.outputs.modules.nixos.bricklink-mcp
        # Tägliche BrickLink-Snapshots; teilt sich Keys und Kontingent mit bricklink-mcp.
        self.outputs.modules.nixos.bricklink-data
        # Öffentlicher Eingang des LLM-Gateways (NAS); Listener in charts/root-app.
        self.outputs.modules.nixos.llm-edge
        self.outputs.modules.nixos.mail-mcp

        self.outputs.modules.nixos.backup-store
        self.outputs.modules.nixos.gatus
        self.outputs.modules.nixos.velero-heartbeat
      ];

      nixpkgs.hostPlatform = "aarch64-linux";
      networking.hostName = (import (inputs.nix-config + "/base/_network.nix")).sites.netcup.hostName;
      networking.domain = "powersrv.de";

      # efivars sind vorhanden → systemd-boot, kein GRUB-Removable-Fallback nötig.
      boot.loader.systemd-boot.enable = true;
      boot.loader.efi.canTouchEfiVariables = true;

      # Ohne virtio_pci + virtio_blk im initrd findet der Kernel die Root-Disk nicht.
      boot.initrd.availableKernelModules = [
        "virtio_pci"
        "virtio_blk"
        "virtio_scsi"
        "virtio_net"
        "sd_mod"
      ];
      # LVM-root: ohne dm_mod/lvm findet initrd das Logical Volume nicht.
      boot.initrd.kernelModules = [ "dm_mod" ];

      # netcup ARM: serielle Konsole liegt auf ttyAMA0 (VNC zeigt tty0).
      boot.kernelParams = [
        "console=tty0"
        "console=ttyAMA0,115200"
      ];

      # /nix und etcd teilen sich EINE Platte: ein Build treibt sonst die fsync-Latenz hoch →
      # k3s-Crash (Gegenstück: modules/k3s.nix). IOSchedulingClass wirkt auf `none` nicht.
      # MemoryMax: open-webui (unfree) wird hier gebaut; ein Build soll SCHEITERN statt OOM.
      systemd.services.nix-daemon.serviceConfig = {
        IOWeight = 10;
        CPUWeight = 20;
        Nice = 15;
        IOWriteBandwidthMax = "/ 60M";
        IOReadBandwidthMax = "/ 120M";
        MemoryHigh = "3G";
        MemoryMax = "4G";
      };
      systemd.services.nix-gc.serviceConfig = {
        IOWeight = 10;
        CPUWeight = 20;
        Nice = 19;
        IOWriteBandwidthMax = "/ 40M";
        IOReadBandwidthMax = "/ 100M";
      };

      # 7,7 GiB ohne Swap sind knapp: zram federt Spitzen ab, bevor der OOM-Killer zuschlägt.
      zramSwap = {
        enable = true;
        memoryPercent = 25;
      };

      nix.settings.experimental-features = [
        "nix-command"
        "flakes"
      ];

      # Erstinstallation dieser Generation. NICHT nachträglich hochziehen.
      system.stateVersion = "25.11";
    };
}

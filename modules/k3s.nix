{ inputs, ... }:
{
  # Bewusst anders als lab/modules/k3s.nix: kein gVisor (keine Agenten) — daher kein
  # socketLB.hostNamespaceOnly, nix:0 überall nutzbar — und kein Apiserver-Audit-Log.
  flake.modules.nixos.k3s-netcup =
    {
      config,
      pkgs,
      lib,
      ...
    }:
    let
      # Über den Input, nicht relativ: dieses Repo liegt außerhalb von nix-config.
      net = import (inputs.nix-config + "/base/_network.nix");

      nc = net.sites.netcup;

      isServer = config.services.k3s.role == "server";

      k3sMemoryMin = "2200M";
    in
    {
      services.k3s = {
        enable = true;
        role = lib.mkDefault "server";

        # unstable: erst k3s 1.36 bringt nativen nix-snapshotter (k3s PR #13676).
        package =
          inputs.nixpkgs-unstable.legacyPackages.${pkgs.stdenv.hostPlatform.system}.k3s_1_36;

        # Embedded etcd statt kine/SQLite (kine lief im lab wiederholt in WAL/Lock-Stalls).
        # Nur beim NEUAUFBAU setzbar.
        clusterInit = lib.mkIf isServer true;

        extraFlags =
          [
            "--write-kubeconfig-mode=0600"
            # Voraussetzung für nix:0-Image-Refs; normale OCI-Refs laufen über overlayfs.
            "--snapshotter=nix"
            # eviction-hard über dem Default (100Mi): kubelet evictet, BEVOR der
            # Kernel-OOM-Killer System/kubelet trifft und den Node NotReady macht.
            "--kubelet-arg=system-reserved=cpu=100m,memory=512Mi"
            "--kubelet-arg=kube-reserved=cpu=100m,memory=256Mi"
            "--kubelet-arg=eviction-hard=memory.available<250Mi,nodefs.available<10%"
          ]
          ++ lib.optionals isServer [
            # Cilium übernimmt CNI + NetworkPolicy.
            "--flannel-backend=none"
            "--disable-network-policy"
            # KPR: kube-proxy aus → Cilium-eBPF; Voraussetzung für die Cilium Gateway API.
            "--disable-kube-proxy"

            # Ingress über Ciliums GatewayClass + LB-IPAM (modules/gateway.nix).
            # ⚠️ traefik nicht wieder aktivieren: es bringt Gateway-API-CRDs v1.5.1 mit, die
            # den Cilium-Operator brechen (cilium#45139) und mit den gepinnten CRDs kollidieren.
            "--disable=traefik"
            "--disable=servicelb"

            # Stillgelegte Manifeste (2026-11-30). services.k3s.manifests räumt beim Entfernen
            # nichts ab: der tmpfiles-Symlink bleibt, k3s wendet ihn weiter an. --disable lässt
            # k3s die Objekte aus der Datei löschen und die Datei selbst entfernen
            # (docs.k3s.io/installation/packaged-components). Danach wirkungslos.
            "--disable=alibaba-rot"
            "--disable=alibaba-blau"
            "--disable=facharbeit-lisa"

            # Ohne SAN scheitert externer kubectl-Zugriff am Zertifikat.
            "--tls-san=${nc.fqdn}"
            "--tls-san=${nc.publicIp}"

            # Default-Toleranz 300 s löscht bei jedem kurzen NotReady (k3s-Neustart) alle
            # Pods — auf Single-Node sinnlos, Container überleben den Restart ohnehin.
            # Schnelles Failover pro Workload per Pod-tolerations, erst mit Worker-Nodes.
            "--kube-apiserver-arg=default-not-ready-toleration-seconds=3600"
            "--kube-apiserver-arg=default-unreachable-toleration-seconds=3600"

            # Ein Server braucht keine Leader-Wahl; k3s schaltet sie bei sqlite selbst ab, bei etcd
            # nicht. Hier machte sie aus jeder kurzen Überlast einen Absturz: alle 98 Abbrüche
            # 11.–22.12.2026 endeten mit „leaderelection lost“.
            # ⚠️ Vor einem zweiten SERVER-Node wieder einschalten (hier und CATTLE_ELECTION_* unten).
            "--kube-controller-manager-arg=leader-elect=false"
            "--kube-scheduler-arg=leader-elect=false"
            "--kube-cloud-controller-manager-arg=leader-elect=false"

            # Nicht die k3s-Defaults: 10.42.0.0/16 kollidiert mit dem Azure-VNet von azure-k3s
            # (asymmetrisches Routing beim Merge). CIDR-Wechsel = Cluster-NEUAUFBAU.
            "--cluster-cidr=${net.cluster.podCidr}"
            "--service-cidr=${net.cluster.serviceCidr}"
            "--cluster-dns=${net.cluster.clusterDns}"
          ];

        # Cilium 1.20.0 + Gateway API v1.6.1 ist die von Cilium getestete Paarung.
        # Upgrades nur EINEN Minor-Sprung am Stück; upgradeCompatibility (valuesContent)
        # auf die Vorversion setzen.
        manifests = lib.mkIf isServer {
          cilium.content = [
            {
              apiVersion = "helm.cattle.io/v1";
              kind = "HelmChart";
              metadata = {
                name = "cilium";
                namespace = "kube-system";
              };
              spec = {
                repo = "https://helm.cilium.io/";
                chart = "cilium";
                version = "1.20.0";
                targetNamespace = "kube-system";
                # CNI-Henne-Ei: bootstrap=true lässt den Install-Job früh laufen und
                # alle Taints tolerieren (sonst bleibt der frische Node NotReady).
                bootstrap = true;
                valuesContent = ''
                  # Hält BPF-Map-Formate über den Minor-Sprung abwärtskompatibel.
                  upgradeCompatibility: "1.19"
                  operator:
                    replicas: 1
                  ipam:
                    mode: kubernetes
                  # KPR ist Voraussetzung für die Cilium Gateway API. k8sServiceHost
                  # MUSS die direkte API-Adresse sein — ohne kube-proxy routet die
                  # kubernetes-ClusterIP beim Bootstrap noch nicht.
                  # Single-Node ohne privates VNet: Node-IP == öffentliche IP.
                  kubeProxyReplacement: true
                  k8sServiceHost: "${nc.publicIp}"
                  k8sServicePort: "6443"
                  # Gateway API AN (2026-08-07). Stellt die GatewayClass "cilium"
                  # bereit. Setzt kubeProxyReplacement voraus (oben) und die CRDs aus
                  # modules/gateway.nix (v1.6.1 — die von Cilium 1.20 getestete
                  # Paarung). Cilium bringt die CRDs NICHT selbst mit.
                  gatewayAPI:
                    enabled: true
                '';
              };
            }
          ];
        };
      };

      # k3s-containerd braucht nix im Service-PATH (nix-snapshotter).
      systemd.services.k3s.path = [ pkgs.nix ];

      # k3s' eigene Controller kennen kein leader-elect=false, nur diese Fristen (wrangler,
      # pkg/leader; Default 45 s/30 s).
      systemd.services.k3s.environment = lib.mkIf isServer {
        CATTLE_ELECTION_LEASE_DURATION = "180s";
        CATTLE_ELECTION_RENEW_DEADLINE = "120s";
      };

      # etcd teilt sich die Platte mit /nix: ohne Priorität treibt ein nix-Build die
      # fsync-Latenz hoch → k3s-Crash → Node NotReady.
      systemd.services.k3s.serviceConfig = {
        IOWeight = 1000;
        CPUWeight = 1000;
        IODeviceLatencyTargetSec = "/ 20ms";
        OOMScoreAdjust = -900;
        # Pods dürfen nicht swappen (kubelet NoSwap) → der Kernel lagerte unter Druck NUR k3s aus
        # (bis 1,8 GiB in zram): etcd-Reads bis 37 s, „leaderelection lost“, 96 Abstürze in 11 Tagen
        # (2026-12-22). Bedarf: bis ~1,7 GiB Heap + Kernel, dazu ~0,4 GiB Binary und etcd-mmap.
        MemorySwapMax = 0;
        MemoryMin = k3sMemoryMin;
      };
      # MemoryMin wirkt nur, wenn auch die Eltern-Slice es zusagt (Cilium mountet cgroup2 ohne
      # memory_recursiveprot). Ebenso CPUWeight: k3s' 1000 zählt nur INNERHALB von system.slice, und
      # die stand mit 100 gegen 227 der Pods → k3s wartete zu ~45 % komplett auf CPU.
      systemd.slices.system.sliceConfig = {
        MemoryMin = k3sMemoryMin;
        CPUWeight = 1000;
      };

      # ⚠️ Host-Units ohne Mount-Namespace (PrivateTmp, Protect*, DynamicUser): der Aufbau über
      # ~3100 nix-snapshotter-Mounts kostet je ~14 s CPU. Bei jedem k3s-Neustart taten das 12
      # Secret-Oneshots gleichzeitig und drückten k3s in den nächsten Absturz. Temporäres stattdessen
      # über RuntimeDirectory (tmpfs). logrotate: stündlich ~60 s CPU für zwei Monatsdateien.
      systemd.services.logrotate.startAt = lib.mkForce "*-*-* 04:30:00";

      # Host-Firewall bleibt AN (anders als lab/hosts/azure-k3s). Ciliums Datapath bricht
      # nur am NixOS-rpfilter: `-m rpfilter --validmark` in mangle PREROUTING (vor INPUT,
      # trustedInterfaces hilft nicht) folgt Ciliums fwmark-Routing und droppt still.
      networking.firewall = {
        enable = true;

        # Anti-Spoofing stattdessen per Kernel-rp_filter (unten).
        checkReversePath = false;

        allowedTCPPorts = [
          22
          80
          443
          6443
          # kubelet-API: heute über lo, nötig sobald weitere Nodes dazukommen (sonst
          # scheitern logs/exec/metrics mit einem Timeout, der wie ein CNI-Problem aussieht).
          10250
          # cilium-health (node-to-node).
          4240
        ];
        # Cilium-VXLAN zwischen Nodes; ohne scheitert ein Node-Beitritt still.
        allowedUDPPorts = [ 8472 ];
        # Cilium-Datapath-Interfaces vertrauen, sonst verwirft INPUT Pod-Traffic.
        trustedInterfaces = [
          "cilium_host"
          "cilium_net"
          "cilium_vxlan"
          "lxc+"
        ];
      };

      # Ersatz für den iptables-rpfilter: der Kernel-Check ignoriert fwmarks, kollidiert also
      # nicht mit Cilium. Nur extern und loose (2) — strict bricht asymmetrisches Routing.
      # ⚠️ Interfacename hartcodiert: bei Hardware-/Providerwechsel mitziehen, sonst fehlt
      # der Spoofing-Schutz still.
      boot.kernel.sysctl."net.ipv4.conf.enp7s0.rp_filter" = 2;

      environment.systemPackages = with pkgs; [
        kubectl
        kubernetes-helm
        cilium-cli
        velero
        kubeseal
      ];
    };
}

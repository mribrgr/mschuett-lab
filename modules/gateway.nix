{ inputs, ... }:
{
  # Cilium bringt die Gateway-API-CRDs nicht mit; ohne sie startet der Operator mit
  # gatewayAPI.enabled=true nicht.
  # ⚠️ Version MUSS zur Cilium-Version passen: Cilium 1.20 ist mit v1.6.1 getestet
  # (v1.5.0 brach den Operator, cilium#45139). Cilium zurück auf 1.18/1.19 → hier v1.3.0.
  flake.modules.nixos.gateway =
    {
      pkgs,
      lib,
      config,
      ...
    }:
    let
      net = import (inputs.nix-config + "/base/_network.nix");
      nc = net.sites.netcup;
    in
    {
      services.k3s.manifests = lib.mkIf (config.services.k3s.role == "server") {
        # Weicht bewusst von lab/modules/gateway.nix ab (lab: v1.3.0/Cilium 1.18).
        gateway-api-crds.source = pkgs.fetchurl {
          url = "https://github.com/kubernetes-sigs/gateway-api/releases/download/v1.6.1/standard-install.yaml";
          sha256 = "0wrs0v5p9w9gxsqplsvinw7rv86gszm1jhr6fg4l13mx5br33n94";
        };

        # LB-IPAM: ohne servicelb vergibt Cilium die Gateway-Adresse aus diesem Pool. Die
        # Node-IP ist hier die öffentliche Adresse selbst (anders als lab/Azure mit NAT).
        # allowFirstLastIPs=Yes ist bei /32 zwingend, sonst wäre der Pool leer.
        gateway-lbipam.content = [
          {
            apiVersion = "cilium.io/v2alpha1";
            kind = "CiliumLoadBalancerIPPool";
            metadata.name = "netcup-node-pool";
            spec = {
              allowFirstLastIPs = "Yes";
              blocks = [ { cidr = "${nc.publicIp}/32"; } ];
            };
          }
        ];
      };
    };
}

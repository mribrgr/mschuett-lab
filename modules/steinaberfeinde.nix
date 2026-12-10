{
  inputs,
  self,
  lib,
  ...
}:
{
  # Bewusst per k3s-Manifest statt ArgoCD: der nix:0-Ref ist ein Store-Pfad, den nur nix zur
  # Eval-Zeit kennt.
  # Update der Seite:  nix flake update steinaberfeinde && nixos-rebuild switch
  perSystem =
    {
      pkgs,
      system,
      ...
    }:
    {
      packages.steinaberfeinde-image =
        let
          # ⚠️ Nicht über `inputs.nix-snapshotter.packages.<system>`: das Flake liefert nur
          # x86_64-linux. Der Overlay baut aus dem Source (auch aarch64) — bewusst auf einer
          # eigenen pkgs-Instanz, sonst Diamond auf services.k3s.package.
          pkgsSnap = import inputs.nixpkgs {
            inherit system;
            overlays = [ inputs.nix-snapshotter.overlays.default ];
          };
          nixSnapshotter = pkgsSnap.nix-snapshotter;

          # darkhttpd statt nginx: rein statische Seite; nginx bräuchte Config, /etc/passwd
          # und beschreibbare temp-Verzeichnisse im Image.
          site = inputs.steinaberfeinde;
        in
        nixSnapshotter.buildImage {
          name = "steinaberfeinde";
          resolvedByNix = true;
          config = {
            entrypoint = [
              "${pkgs.darkhttpd}/bin/darkhttpd"
              "${site}"
              "--port"
              "80"
              "--no-listing"
            ];
          };
        };
    };

  # Die Interpolation des Image-Derivats zieht den Image-Tar in die System-Closure —
  # kein extraDependencies nötig.
  flake.modules.nixos.steinaberfeinde =
    {
      config,
      pkgs,
      lib,
      ...
    }:
    let
      img = self.packages.${pkgs.stdenv.hostPlatform.system}.steinaberfeinde-image;
    in
    {
      services.k3s.manifests = lib.mkIf (config.services.k3s.role == "server") {
        steinaberfeinde.content = [
          {
            apiVersion = "apps/v1";
            kind = "Deployment";
            metadata = {
              name = "steinaberfeinde";
              namespace = "default";
            };
            spec = {
              replicas = 1;
              selector.matchLabels.app = "steinaberfeinde";
              template = {
                metadata.labels.app = "steinaberfeinde";
                spec.containers = [
                  {
                    name = "steinaberfeinde";
                    image = img.image;
                    # IfNotPresent, NICHT Never: der nix-snapshotter löst den nix:0-Ref
                    # erst beim Pull auf; mit Never → ErrImageNeverPull.
                    imagePullPolicy = "IfNotPresent";
                    ports = [ { containerPort = 80; } ];
                  }
                ];
              };
            };
          }
          {
            apiVersion = "v1";
            kind = "Service";
            metadata = {
              name = "steinaberfeinde";
              namespace = "default";
            };
            spec = {
              selector.app = "steinaberfeinde";
              ports = [
                {
                  protocol = "TCP";
                  port = 80;
                  targetPort = 80;
                }
              ];
            };
          }
          {
            apiVersion = "gateway.networking.k8s.io/v1";
            kind = "HTTPRoute";
            metadata = {
              name = "steinaberfeinde";
              namespace = "default";
            };
            spec = {
              parentRefs = [
                {
                  group = "gateway.networking.k8s.io";
                  kind = "Gateway";
                  name = "main";
                  namespace = "default";
                }
              ];
              hostnames = [
                "steinaberfein.de"
                "www.steinaberfein.de"
              ];
              rules = [
                {
                  matches = [ { path = { type = "PathPrefix"; value = "/"; }; } ];
                  backendRefs = [
                    {
                      group = "";
                      kind = "Service";
                      name = "steinaberfeinde";
                      port = 80;
                      weight = 1;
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

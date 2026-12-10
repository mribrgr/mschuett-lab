{
  description = "mschuett-lab — Infra Stein aber Fein / M. Schütt (netcup ARM, k3s + ArgoCD)";

  inputs = {
    nixpkgs = {
      url = "github:NixOS/nixpkgs/nixos-26.05";
    };
    nixpkgs-unstable = {
      url = "github:nixos/nixpkgs/nixos-unstable";
    };
    disko = {
      url = "github:nix-community/disko";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    home-manager = {
      url = "github:nix-community/home-manager/release-26.05";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    flake-parts = {
      url = "github:hercules-ci/flake-parts";
      inputs.nixpkgs-lib.follows = "nixpkgs";
    };
    import-tree = {
      url = "github:vic/import-tree";
    };
    # KEIN nixpkgs.follows: das Flake baut gegen sein eigenes nixpkgs, ein Override bricht den Build.
    nix-snapshotter = {
      url = "github:pdtpartners/nix-snapshotter";
    };

    steinaberfeinde = {
      url = "github:mribrgr/steinaberfeinde";
      flake = false;
    };

    # KEIN nixpkgs.follows: baut mit bun2nix gegen sein eigenes nixpkgs.
    meridian = {
      url = "github:rynfar/meridian";
    };

    agenix = {
      url = "github:ryantm/agenix";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.home-manager.follows = "home-manager";
    };

    # Geteilte Module (base/) aus nix-config. `path:` scheitert am narHash-Pin, daher committed
    # der git-Input; für die tägliche Arbeit pro Aufruf überschreiben (kein Lock-Churn):
    #   nixos-rebuild switch --flake .#netcup \
    #     --override-input nix-config git+file://$HOME/projects/nix-config \
    #     --target-host root@… --build-on-remote
    # ⚠️ `git+file:`, NICHT `path:`: `path:` kopiert auch git-ignorierte Dateien (private Keys!)
    # in den world-readable /nix/store auf netcup. Neue Dateien in nix-config also `git add`en.
    # Branch statt main, weil base/ beim Anlegen nur dort lag; git+https, weil der
    # github-Fetcher Branch-Namen mit Slash nicht auflöst.
    nix-config = {
      url = "git+https://github.com/mribrgr/nix-config?ref=refactor/multiworld-restructure";
      flake = false;
    };
  };

  outputs =
    { flake-parts, import-tree, ... }@inputs:
    flake-parts.lib.mkFlake { inherit inputs; } {
      systems = [
        "aarch64-linux"
        "aarch64-darwin"
        "x86_64-linux"
      ];

      # base/ über den Input, weil dieses Repo außerhalb von nix-config liegt. base/secrets/
      # bleibt außen vor: die agenix-Rules-Datei ist kein Modul.
      imports = [
        (import-tree [
          (inputs.nix-config + "/base/configurations")
          (inputs.nix-config + "/base/modules")
          ./modules
          ./hosts
          ./users
        ])
      ];
    };
}

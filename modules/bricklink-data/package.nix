{ inputs, ... }:
{
  # Überblick und Begründungen: cluster.nix.
  perSystem =
    { pkgs, system, ... }:
    let
      py = pkgs.python3Packages;

      # bricklink_mcp nur als BIBLIOTHEK (Web-Session, Store API, Export-Parser): ohne fastmcp,
      # damit das Image nicht den ganzen MCP-Stack mitschleppt. pythonImportsCheck fällt auf,
      # sobald eines dieser Module doch mehr importiert.
      bricklinkLib = py.buildPythonPackage {
        pname = "bricklink-mcp-lib";
        version = "0.1.0";
        pyproject = true;
        src = ../../pkgs/bricklink-mcp;
        build-system = [ py.setuptools ];
        dependencies = [
          py.requests
          py.requests-oauthlib
        ];
        dontCheckRuntimeDeps = true;
        doCheck = false;
        pythonImportsCheck = [
          "bricklink_mcp.config"
          "bricklink_mcp.web"
          "bricklink_mcp.store"
          "bricklink_mcp.exports"
          "bricklink_mcp.catalog"
        ];
      };

      app = py.buildPythonApplication {
        pname = "bricklink-data";
        version = "0.1.0";
        pyproject = true;
        src = ../../pkgs/bricklink-data;
        build-system = [ py.setuptools ];
        dependencies = [
          bricklinkLib
          py.duckdb
          py.requests
          py.requests-oauthlib
          py.zstandard
        ];
        pythonImportsCheck = [ "bricklink_data" ];
        # Gegen einen Fake-BrickLink auf 127.0.0.1 — ohne Netz, also sandbox-tauglich.
        checkPhase = ''
          runHook preCheck
          export HOME="$TMPDIR"
          ${pkgs.python3.interpreter} tests/test_bricklink_data.py
          runHook postCheck
        '';
      };
    in
    {
      packages.bricklink-data = app;

      packages.bricklink-data-image =
        let
          pkgsSnap = import inputs.nixpkgs {
            inherit system;
            overlays = [ inputs.nix-snapshotter.overlays.default ];
          };
          root = pkgs.buildEnv {
            name = "bricklink-data-root";
            paths = [
              app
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
          name = "bricklink-data";
          resolvedByNix = true;
          copyToRoot = [ root ];
          config = {
            entrypoint = [
              "/bin/bricklink-data"
              "serve"
            ];
            env = [
              "PATH=/bin"
              "SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"
              "REQUESTS_CA_BUNDLE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt"
            ];
            workingdir = "/data";
          };
        };
    };
}

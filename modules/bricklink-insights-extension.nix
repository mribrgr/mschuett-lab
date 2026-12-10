{
  # Browser-Erweiterung „BrickLink Insights" (pkgs/bricklink-insights-extension/): Score und
  # Verkaufszahlen pro Teil direkt auf bricklink.com. Backend: Insights-API im bricklink-mcp-Pod.
  # Firefox (Release) installiert nur von Mozilla signierte Add-ons → das signierte XPI
  # (AMO „unlisted") liegt in nix-config/mschuett und wird dort per Policy installiert.
  perSystem =
    { pkgs, ... }:
    let
      src = ../pkgs/bricklink-insights-extension/extension;
      inherit ((builtins.fromJSON (builtins.readFile (src + "/manifest.json")))) version;
    in
    {
      # Unsigniertes Paket: Chrome „entpackt laden" / Firefox nur temporär. Eingabe für die Signatur.
      # Zeitstempel fest (1980-01-01), sonst ändert jeder Build den Hash.
      packages.bricklink-insights-extension =
        pkgs.runCommand "bricklink-insights-${version}.zip" { nativeBuildInputs = [ pkgs.zip ]; }
          ''
            cp -r ${src} ext && chmod -R u+w ext && cd ext
            find . -exec touch -h -t 198001010000 {} +
            find . -type f | LC_ALL=C sort | zip -X -9 -@ $out
          '';

      # Signieren bei AMO („unlisted": nicht im Store gelistet, automatisch geprüft) und das XPI
      # dorthin legen, wo Max' Firefox-Policy es erwartet. Jede Signatur braucht eine NEUE
      # `version` im Manifest. Zugang (JWT-Key von addons.mozilla.org/developers/addon/api/key/)
      # als dotenv in secrets/amo-api-key.age: WEB_EXT_API_KEY=user:… / WEB_EXT_API_SECRET=…
      #   nix run .#sign-bricklink-insights            (aus mschuett-lab/)
      apps.sign-bricklink-insights = {
        type = "app";
        program = toString (
          pkgs.writeShellScript "sign-bricklink-insights" ''
            set -euo pipefail
            repo=$(pwd)
            src="$repo/pkgs/bricklink-insights-extension/extension"
            [ -f "$src/manifest.json" ] || { echo "aus dem mschuett-lab-Verzeichnis aufrufen" >&2; exit 1; }
            out=''${BRICKLINK_INSIGHTS_XPI:-$HOME/projects/nix-config/mschuett/modules/_bricklink-insights.xpi}
            creds=$(${pkgs.age}/bin/age -d -i "$HOME/.ssh/id_ed25519" "$repo/secrets/amo-api-key.age")
            WEB_EXT_API_KEY=$(printf '%s\n' "$creds" | ${pkgs.gnused}/bin/sed -n 's/^WEB_EXT_API_KEY=//p')
            WEB_EXT_API_SECRET=$(printf '%s\n' "$creds" | ${pkgs.gnused}/bin/sed -n 's/^WEB_EXT_API_SECRET=//p')
            export WEB_EXT_API_KEY WEB_EXT_API_SECRET
            tmp=$(mktemp -d)
            trap 'rm -rf "$tmp"' EXIT
            cp -r "$src" "$tmp/src" && chmod -R u+w "$tmp/src"
            ${pkgs.web-ext}/bin/web-ext sign --channel=unlisted --source-dir "$tmp/src" \
              --artifacts-dir "$tmp/out" --approval-timeout 1800000
            xpi=$(ls "$tmp"/out/*.xpi | head -1)
            install -m 0644 "$xpi" "$out"
            echo "signiert: $out ($(${pkgs.coreutils}/bin/sha256sum "$out" | cut -c1-16)…) — jetzt git add + deploy-diff/deploy-switch für mschuett-laptop"
          ''
        );
      };

      # E2E: Chromium (Playwright, Fixtures) und Firefox (Selenium/geckodriver, echte Seiten).
      #   nix develop .#bricklink-insights-e2e -c python pkgs/bricklink-insights-extension/tests/e2e.py
      devShells.bricklink-insights-e2e = pkgs.mkShell {
        packages = [
          (pkgs.python3.withPackages (ps: [
            ps.playwright
            ps.selenium
            ps.starlette
            ps.uvicorn
            ps.httpx
            ps.requests
          ]))
          pkgs.geckodriver
          pkgs.web-ext
        ];
        PLAYWRIGHT_BROWSERS_PATH = pkgs.playwright-driver.browsers-chromium;
        PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS = "true";
      };
    };
}

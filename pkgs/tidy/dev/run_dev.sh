#!/usr/bin/env bash
# Tidy lokal starten: synthetischer Bestand (dev/make_fixture.py), Import über
# die echte Sync-API, Dev-Nutzer per TIDY_DEV_USER (Standard: mberger).
#
#   dev/run_dev.sh                 # beide Sammlungen (mberger ≈ 400.000 Dateien)
#   TIDY_DEV_ONLY=mschuett dev/run_dev.sh
#   TIDY_DEV_USER=mschuett dev/run_dev.sh   # als Max ansehen
#   nix shell nixpkgs#ffmpeg-headless -c dev/run_dev.sh   # mit Videoclips
set -euo pipefail

here="$(cd "$(dirname "$0")/.." && pwd)"
data="${TIDY_DATA:-$(mktemp -d "${TMPDIR:-/tmp}/tidy-dev.XXXXXX")}"
ui="${TIDY_UI_ADDR:-127.0.0.1:8080}"
sync="${TIDY_SYNC_ADDR:-127.0.0.1:8081}"
user="${TIDY_DEV_USER:-mberger}"
only="${TIDY_DEV_ONLY:-}"
fx="$data/fixture"

mkdir -p "$data"
echo "▸ Daten: $data"

# Leaflet für „Orte ergänzen“ (im Nix-Build kommt es aus fetchurl, siehe modules/tidy.nix).
lf="$here/tidy/static/vendor/leaflet"
if [ ! -f "$lf/leaflet.js" ]; then
  echo "▸ Leaflet 1.9.4 holen"
  tgz="$(mktemp)"
  curl -fsSL -o "$tgz" https://registry.npmjs.org/leaflet/-/leaflet-1.9.4.tgz
  want="nxS1ynzJOmOlHp+iL3FyWqK89GtNL8U8rvlMOsQdTTssxZwCXh8N2NB3GDQOL+YR3XnWyZAxwQixURb+FA74PA=="
  got="$(openssl dgst -sha512 -binary "$tgz" | base64 | tr -d '\n')"
  [ "$got" = "$want" ] || { echo "Leaflet-Prüfsumme falsch"; exit 1; }
  mkdir -p "$lf"
  tar -xzf "$tgz" -C "$lf" --strip-components=2 package/dist/leaflet.js package/dist/leaflet.css
  tar -xzf "$tgz" -C "$lf" --strip-components=1 package/LICENSE
  rm -f "$tgz"
fi
python3 "$here/dev/make_fixture.py" "$fx" ${only:+--only "$only"}

cat > "$data/config.json" <<JSON
{
  "public_url": "http://$ui",
  "collections": {
    "mschuett": {"owner": "mschuett", "label": "Max' Dateien", "users": ["mschuett", "mberger"]},
    "mberger": {"owner": "mberger", "label": "Mauritius' Dateien", "users": ["mberger"]}
  },
  "display_names": {"mschuett": "Max", "mberger": "Mauritius"}
}
JSON

export TIDY_DATA="$data" TIDY_CONFIG="$data/config.json" TIDY_UI_ADDR="$ui" TIDY_SYNC_ADDR="$sync" TIDY_DEV_USER="$user"
cd "$here"
python3 -m tidy &
pid=$!
trap 'kill "$pid" 2>/dev/null || true' EXIT INT TERM

for _ in $(seq 1 50); do
  curl -fsS "http://$sync/healthz" >/dev/null 2>&1 && break
  sleep 0.1
done

for s in mschuett mberger; do
  [ -f "$fx/$s.ndjson.gz" ] || continue
  echo "▸ Index $s"
  curl -fsS -H 'Content-Type: application/x-ndjson' -H 'Content-Encoding: gzip' \
    --data-binary @"$fx/$s.ndjson.gz" "http://$sync/sync/v1/$s/index"; echo
  echo "▸ Previews $s"
  curl -fsS -H 'Content-Type: application/x-tar' \
    --data-binary @"$fx/previews-$s.tar" "http://$sync/sync/v1/$s/previews"; echo
  if [ -f "$fx/clips-$s.tar" ]; then
    echo "▸ Clips $s"
    curl -fsS -H 'Content-Type: application/x-tar' \
      --data-binary @"$fx/clips-$s.tar" "http://$sync/sync/v1/$s/clips"; echo
  fi
done

echo
echo "  Tidy läuft:  http://$ui   (Nutzer: $user)"
echo "  Beenden mit Strg+C"
wait "$pid"

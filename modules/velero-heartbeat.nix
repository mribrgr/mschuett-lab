{
  # Die Schedules stehen im Chart von not-just-a-developer.com: dort umbenannt → hier nachziehen.
  # Stündlich, weil der Push einen Zustand meldet: so ist ein toter Pusher (3h Stille) von einem
  # kaputten Backup (success=false) unterscheidbar.
  flake.modules.nixos.velero-heartbeat =
    {
      lib,
      config,
      pkgs,
      ...
    }:
    let
      # Label velero.io/schedule-name → Gatus-Key `<group>_<name>`.
      schedules = {
        "notjustadevelopercom-velero-daily-backup" = "backup_velero-azure";
        "notjustadevelopercom-velero-nas-mirror" = "backup_velero-nas-mirror";
      };
      # Täglicher Schedule plus Puffer für Laufzeit (~8 min) und Verzug.
      maxAgeHours = 26;

      script = pkgs.writeShellApplication {
        name = "velero-heartbeat";
        runtimeInputs = [
          config.services.k3s.package
          pkgs.jq
          pkgs.curl
          pkgs.coreutils
        ];
        text = ''
          token=$(cat ${config.age.secrets.gatus-token-cluster.path})
          now=$(date -u +%s)

          check() {
            local schedule=$1 endpoint=$2 json latest phase finished name age_h ok=false err="" query
            if ! json=$(k3s kubectl -n default get backups.velero.io \
                -l "velero.io/schedule-name=$schedule" -o json); then
              # API weg ist kein Backup-Fehler. Kein Push → Gatus meldet die
              # Stille nach 3h, falls es dabei bleibt.
              echo "$schedule: kubectl fehlgeschlagen, kein Push" >&2
              return 0
            fi
            # Letzter ABGESCHLOSSENER Lauf. Ein Backup, das gerade läuft
            # (02:00–02:10), ist weder gut noch schlecht.
            latest=$(jq -r '
              [.items[] | select(.status.completionTimestamp != null)]
              | sort_by(.metadata.creationTimestamp) | last // empty
              | "\(.status.phase) \(.status.completionTimestamp) \(.metadata.name)"
            ' <<<"$json")
            if [ -z "$latest" ]; then
              err="kein abgeschlossenes Backup für Schedule $schedule"
            else
              read -r phase finished name <<<"$latest"
              age_h=$(( (now - $(date -u -d "$finished" +%s)) / 3600 ))
              if [ "$phase" != Completed ]; then
                err="$name: $phase"
              elif [ "$age_h" -ge ${toString maxAgeHours} ]; then
                err="letztes Backup $name vor $age_h h (Schedule ausgesetzt?)"
              else
                ok=true
              fi
            fi

            query="success=$ok"
            if [ -n "$err" ]; then
              query="$query&error=$(jq -rn --arg e "$err" '$e | @uri')"
            fi
            echo "$endpoint: success=$ok ''${err:+($err)}"
            curl -sS -m 20 --retry 3 --retry-delay 5 --retry-all-errors \
              -X POST \
              -H "Authorization: Bearer $token" \
              -o /dev/null \
              "https://status.mauritiusberger.de/api/v1/endpoints/$endpoint/external?$query" \
              || echo "$endpoint: Heartbeat nicht zugestellt" >&2
          }

          ${lib.concatStrings (lib.mapAttrsToList (s: ep: "check ${s} ${ep}\n") schedules)}
        '';
      };
    in
    {
      systemd.services.velero-heartbeat = lib.mkIf (config.services.k3s.role == "server") {
        description = "velero-Backup-Status an Gatus melden";
        after = [ "k3s.service" ];
        serviceConfig = {
          Type = "oneshot";
          ExecStart = lib.getExe script;
        };
      };

      # Minute 15, weil die Schedules zur vollen Stunde starten. `Persistent` unnötig:
      # der nächste Lauf holt alles nach.
      systemd.timers.velero-heartbeat = lib.mkIf (config.services.k3s.role == "server") {
        description = "velero-Backup-Status stündlich an Gatus melden";
        wantedBy = [ "timers.target" ];
        timerConfig = {
          OnBootSec = "10min";
          OnCalendar = "*-*-* *:15:00";
          AccuracySec = "1min";
        };
      };
    };
}

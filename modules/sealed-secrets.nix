{ ... }:
{
  # sealed-secrets im Bootstrap statt als ArgoCD-App: fast jede App hängt an einem
  # SealedSecret, also muss der Controller unabhängig von ArgoCD mit dem Cluster hochkommen.
  # Leaf-Modul: importiert das k3s-Basismodul NICHT (kein Diamond auf services.k3s.package).
  flake.modules.nixos.sealed-secrets =
    {
      lib,
      config,
      pkgs,
      ...
    }:
    {
      # ⚠️ Ein frischer Controller erzeugt einen NEUEN Key — ohne die alten Keys aus dieser
      # age-Datei ist kein SealedSecret im Repo entschlüsselbar. Der netcup-Host-Key muss
      # dafür Recipient bleiben (secrets/secrets.nix).
      age.secrets.sealed-secrets-master-keys.file = ../secrets/sealed-secrets-master-keys.age;

      systemd.services.sealed-secrets-keys = lib.mkIf (config.services.k3s.role == "server") {
        description = "sealed-secrets Controller-Keys aus agenix einspielen";
        after = [ "k3s.service" ];
        requires = [ "k3s.service" ];
        wantedBy = [ "multi-user.target" ];
        path = [
          config.services.k3s.package
          pkgs.coreutils
          pkgs.gnugrep
        ];
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
        };
        # Idempotent; neu gestartet wird nur bei einem neuen Key — sealed-secrets liest
        # seine Keys NUR beim Start ein.
        script = ''
          set -euo pipefail
          for _ in $(seq 1 60); do
            k3s kubectl get ns kube-system >/dev/null 2>&1 && break || sleep 2
          done
          out=$(k3s kubectl apply -f ${config.age.secrets.sealed-secrets-master-keys.path})
          echo "$out"
          # Nur bei 'created' neu starten, NICHT bei 'configured'. Grund: ein
          # Restart bei jedem Boot wäre sinnlos, und genau das passierte beim
          # ersten Lauf (2026-08-07) — die exportierte YAML trug noch
          # resourceVersion/uid/managedFields, wodurch `apply` jedes Mal
          # "configured" meldete. Die age-Datei ist inzwischen um diese Felder
          # bereinigt; 'created' greift dann nur noch auf einem frischen Cluster,
          # und genau dort ist der Restart nötig.
          if echo "$out" | grep -q 'created'; then
            echo "Keys geändert → sealed-secrets neu starten"
            k3s kubectl -n kube-system rollout restart deploy/sealed-secrets || true
          fi
        '';
      };

      services.k3s.manifests = lib.mkIf (config.services.k3s.role == "server") {
        sealed-secrets.content = [
          {
            apiVersion = "helm.cattle.io/v1";
            kind = "HelmChart";
            metadata = {
              name = "sealed-secrets";
              namespace = "kube-system";
            };
            spec = {
              # ⚠️ bitnami, NICHT bitnami-labs: das Projekt ist umgezogen, die alte
              # GitHub-Pages-URL liefert 404 (keine Weiterleitung).
              repo = "https://bitnami.github.io/sealed-secrets";
              chart = "sealed-secrets";
              version = "2.17.7";
              # kube-system: die wiederhergestellten Key-Secrets sind auf diesen Namespace geprägt.
              targetNamespace = "kube-system";
            };
          }
        ];
      };
    };
}

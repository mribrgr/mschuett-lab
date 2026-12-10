{ ... }:
{
  # ⚠️ Keine argo-cd-Application in charts/root-app/ anlegen: die Release hätte sonst
  # zwei Verwalter (k3s-helm-controller + ArgoCD), die sich gegenseitig überschreiben.
  flake.modules.nixos.argocd =
    { config, lib, ... }:
    {
      services.k3s.manifests = lib.mkIf (config.services.k3s.role == "server") {
        argo-cd.content = [
          {
            apiVersion = "helm.cattle.io/v1";
            kind = "HelmChart";
            metadata = {
              name = "argo-cd";
              namespace = "kube-system";
            };
            spec = {
              repo = "https://argoproj.github.io/argo-helm";
              chart = "argo-cd";
              version = "8.0.0";
              targetNamespace = "default";
              valuesContent = ''
                dex:
                  enabled: false
                notifications:
                  enabled: false
                applicationSet:
                  enabled: false
                server:
                  extraArgs:
                    - --insecure
              '';
            };
          }
        ];

        # Kein prune: root-app soll sich beim Bootstrap nicht selbst wegräumen.
        root-app.content = [
          {
            apiVersion = "argoproj.io/v1alpha1";
            kind = "Application";
            metadata = {
              name = "root-app";
              namespace = "default";
              finalizers = [ "resources-finalizer.argocd.argoproj.io" ];
            };
            spec = {
              project = "default";
              source = {
                repoURL = "https://github.com/mribrgr/mschuett-lab.git";
                path = "charts/root-app/";
                targetRevision = "HEAD";
              };
              destination = {
                server = "https://kubernetes.default.svc";
                namespace = "default";
              };
              syncPolicy.automated.selfHeal = true;
            };
          }
        ];
      };
    };
}

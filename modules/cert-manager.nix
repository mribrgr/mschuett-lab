{ ... }:
{
  # Im Bootstrap statt als ArgoCD-Application: die CRDs existieren so, bevor ArgoCD die
  # ClusterIssuer synct. Die ClusterIssuer bleiben bewusst in charts/root-app/
  # (letsencrypt-issuers.yaml), damit staging↔prod ohne nixos-rebuild wechselbar ist.
  flake.modules.nixos.cert-manager =
    { lib, config, ... }:
    {
      services.k3s.manifests = lib.mkIf (config.services.k3s.role == "server") {
        cert-manager.content = [
          {
            apiVersion = "helm.cattle.io/v1";
            kind = "HelmChart";
            metadata = {
              name = "cert-manager";
              namespace = "kube-system";
            };
            spec = {
              repo = "https://charts.jetstack.io";
              chart = "cert-manager";
              # cert-manager-Upgrades sind CRD-Migrationen — nicht nebenbei machen.
              version = "1.21.1";
              targetNamespace = "cert-manager";
              createNamespace = true;
              valuesContent = ''
                crds:
                  enabled: true
                # Gateway-API-Unterstützung. Seit cert-manager 1.15 NICHT mehr hinter
                # einem Feature-Gate ("no longer gated behind a feature flag"), muss
                # aber weiterhin explizit eingeschaltet werden. Ohne das ignoriert
                # cert-manager sowohl die Gateway-Annotation als auch den
                # gatewayHTTPRoute-Solver — die Zertifikate würden stillschweigend
                # nie ausgestellt.
                config:
                  apiVersion: controller.config.cert-manager.io/v1alpha1
                  kind: ControllerConfiguration
                  gatewayAPI:
                    enabled: true
              '';
            };
          }
        ];
      };
    };
}

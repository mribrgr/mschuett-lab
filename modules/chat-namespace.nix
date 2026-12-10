{ ... }:
{
  # Eigenes Modul, weil genau EINE Manifest-Datei den Namespace anlegen darf — sonst streiten
  # sich zwei k3s-Addons um dasselbe Objekt.
  flake.modules.nixos.chat-namespace =
    { lib, config, ... }:
    {
      services.k3s.manifests = lib.mkIf (config.services.k3s.role == "server") {
        chat-namespace.content = [
          {
            apiVersion = "v1";
            kind = "Namespace";
            metadata.name = "chat";
          }
        ];
      };
    };
}

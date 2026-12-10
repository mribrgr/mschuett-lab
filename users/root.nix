{
  # Der Public Key steht bewusst literal hier (kein Duplikat: mac/modules/ssh-client.nix kennt nur
  # den Private-Key-Pfad); ihn aus den anderen Welten abzuleiten zöge alle Welten-Locks in einen Eval.
  # Konvention für neue Keys: `~/.ssh/id_<name>` auf der Client-Seite.
  flake.modules.nixos.user-root = _: {
    users.users.root.openssh.authorizedKeys.keys = [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICxGWKrG3PlTZxWzW071IxUEUbJfr6lXQqHC0m+uDdiK macbook-agenix"
    ];
  };
}

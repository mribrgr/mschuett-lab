{ ... }:
{
  # LVM bewusst: erlaubt spätere Volume-Erweiterung/Snapshots, ohne die Partitionstabelle anzufassen.
  # ESP liegt auf /boot (nicht /boot/efi): systemd-boot erwartet genau das.
  flake.modules.nixos.netcup-disk-config =
    { lib, ... }:
    {
      disko.devices = {
        disk.disk1 = {
          device = lib.mkDefault "/dev/vda";
          type = "disk";
          content = {
            type = "gpt";
            partitions = {
              esp = {
                name = "ESP";
                size = "512M";
                type = "EF00";
                content = {
                  type = "filesystem";
                  format = "vfat";
                  mountpoint = "/boot";
                  mountOptions = [ "umask=0077" ];
                };
              };
              root = {
                name = "root";
                size = "100%";
                content = {
                  type = "lvm_pv";
                  vg = "pool";
                };
              };
            };
          };
        };

        lvm_vg.pool = {
          type = "lvm_vg";
          lvs.root = {
            size = "100%FREE";
            content = {
              type = "filesystem";
              format = "ext4";
              mountpoint = "/";
            };
          };
        };
      };
    };
}

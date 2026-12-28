# The disks of NixOS VM tests, none of them worth an fsync.
#
# QEMU's default, cache=writeback, passes each flush of the guest on as an fsync of the
# disk image. The image is deleted with the build, so the one thing that protects it from,
# the build host losing power, ends the test anyway; and on a runner whose jobs share one
# disk, those fsyncs are what every other job waits behind. cache=unsafe drops them.
#
# A test that crashes a VM, or kills its QEMU, still means what it did: QEMU writes a
# flushed image's data and metadata to the host's page cache either way, and that outlives
# the process.
#
# For test VMs only. A VM whose disk is to be kept must not have this.
_:
let
  # For a test's `defaults`. Declaring the option again merges with the type qemu-vm.nix
  # gives it, so this reaches every drive in the list, qemu-vm.nix's own root disk
  # included. `key` lets a test get it from both `lib.checks.mk` and the overlay.
  module =
    { lib, ... }:
    {
      key = "nix-devops#lib.testDisks.module";
      _file = ./test-disks.nix;
      options.virtualisation.qemu.drives = lib.mkOption {
        type = lib.types.listOf (
          lib.types.submodule { config.driveExtraOpts.cache = lib.mkForce "unsafe"; }
        );
      };
    };
in
{
  inherit module;

  # For a flake that calls `pkgs.testers.runNixOSTest` itself: every test of that package
  # set gets the module. `lib.checks.mk`'s nixosTest has it without this.
  overlay = _: prev: {
    testers = prev.testers // {
      runNixOSTest =
        test:
        prev.testers.runNixOSTest {
          imports = [ test ];
          defaults = module;
        };
    };
  };
}

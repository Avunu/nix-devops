# lib.testDisks: every drive of a test's VMs has cache=unsafe, qemu-vm.nix's own root disk,
# an extra disk and one that asks for another cache mode included, whether the test comes
# from lib.checks.mk, the overlay or both; and the VM's start script says so.
{ pkgs, self }:
let
  inherit (pkgs) lib;
  inherit (pkgs.stdenv.hostPlatform) isLinux;

  mk =
    pkgs:
    self.lib.checks.mk {
      inherit pkgs;
      product = "nix-devops";
    };
  overlaid = pkgs.extend self.lib.testDisks.overlay;

  test = {
    nodes.machine = {
      virtualisation.emptyDiskImages = [ 64 ];
      virtualisation.qemu.drives = [
        {
          name = "own";
          file = "/dev/null";
          driveExtraOpts.cache = "writeback";
        }
      ];
    };
    testScript = "";
  };
  tests = {
    checks = (mk pkgs).nixosTest "vm" test;
    overlay = overlaid.testers.runNixOSTest (test // { name = "vm"; });
    both = (mk overlaid).nixosTest "vm" test;
  };
  machine = name: tests.${name}.nodes.machine;
  caches =
    name: map (drive: drive.driveExtraOpts.cache or "") (machine name).virtualisation.qemu.drives;
in
if isLinux then
  (mk pkgs).script "lib-test-disks" { } ''
    echo ${
      (mk pkgs).eval "drives" {
        expected = lib.genAttrs (lib.attrNames tests) (_: lib.replicate 3 "unsafe");
        actual = lib.mapAttrs (name: _: caches name) tests;
        message = "a test VM's drive is not cache=unsafe";
      }
    }
    run=$(echo ${(machine "checks").system.build.vm}/bin/run-*-vm)
    test "$(grep -o 'cache=unsafe' "$run" | wc -l)" = 3
    if grep -E 'cache=(writeback|none|writethrough|directsync)' "$run"; then exit 1; fi
  ''
else
  # The tests are Linux's; elsewhere this has nothing to check.
  (mk pkgs).script "lib-test-disks" { } "true"

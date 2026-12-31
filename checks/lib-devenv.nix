# lib.devenv's launcher by its rules (tests/test_devenv_stack.py), on the
# interpreter it ships with. checks.lib-devenv-run runs it for real.
{ pkgs, self }:
let
  checks = self.lib.checks.mk {
    inherit pkgs;
    product = "nix-devops";
  };
in
checks.script "lib-devenv" { } ''
  ${pkgs.lib.getExe pkgs.python3Minimal} -I ${../tests/test_devenv_stack.py} ${../python} 2>&1 | tee "$out"
''

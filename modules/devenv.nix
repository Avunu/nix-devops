# flakeModules.devenv: devenv's flake-parts module, at the revision this flake
# pins and tests, with its native process manager (lib/devenv/module.nix) in
# every shell. A product imports this instead of devenv's own module, and has
# no `devenv` input: a new devenv reaches it with a nix-devops release, after
# checks.lib-devenv-run and both products' checks have passed on it.
{ inputs, self }:
{
  # One module however many times it is imported.
  key = "${self}/modules/devenv.nix";

  imports = [ inputs.devenv.flakeModules.default ];

  perSystem.devenv.modules = [
    # The option's own default, which a definition replaces.
    inputs.devenv.flakeModules.readDevenvRoot
    (self.lib.devenv.module { inherit (inputs) devenv; })
  ];
}

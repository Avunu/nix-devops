{
  description = "Shared building blocks and conventions for frappe-nix and odoo-nix";

  # nixpkgs, flake-parts and devenv (docs/library.md, design rule 3). Products
  # `follows` the first two and have no devenv of their own: it is pinned here,
  # where checks.lib-devenv-run boots a shell on it, and reaches them only with a
  # release. Anything else heavy is taken as an argument from the product, never
  # as an input here.
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-parts = {
      url = "github:hercules-ci/flake-parts";
      inputs.nixpkgs-lib.follows = "nixpkgs";
    };
    # Releases only: `latest` is the tag devenv moves to each. Its own nixpkgs
    # stays its own, which is what devenv.cachix.org has builds for.
    devenv.url = "github:cachix/devenv/latest";
  };

  # This repository's own cache, public, filled by .github/workflows/cache-populate.yml.
  # Nix takes a nixConfig only from the flake it is run on.
  # devenv's has the devenv CLI, which is otherwise compiled here, Nix included.
  nixConfig = {
    extra-substituters = [
      "https://cache.avunu.io/nix-devops"
      "https://devenv.cachix.org"
    ];
    extra-trusted-public-keys = [
      "nix-devops-1:yB/UIHsKLQXLTkDUo+pIbsDj1R9gpKsjqVpR7ZHu1gE="
      "devenv.cachix.org-1:w1cLUi8dv3hnoSPGAuibQv+f9TZLr6cv/Hm9XgU50cw="
    ];
  };

  outputs =
    { flake-parts, nixpkgs, ... }@inputs:
    let
      inherit (nixpkgs) lib;

      # Every <dir>/<name>.nix and <dir>/<name>/default.nix, as { <name> = path; }.
      # Each output below is built from one directory, so a later phase adds a
      # piece by adding a file, and never edits this one.
      entries =
        dir:
        lib.optionalAttrs (builtins.pathExists dir) (
          lib.mapAttrs' (name: _: lib.nameValuePair (lib.removeSuffix ".nix" name) (dir + "/${name}")) (
            lib.filterAttrs (
              name: type:
              if type == "directory" then
                builtins.pathExists (dir + "/${name}/default.nix")
              else
                lib.hasSuffix ".nix" name && name != "default.nix"
            ) (builtins.readDir dir)
          )
        );

      # db-nocow -> dbNocow.
      camel =
        name:
        let
          words = lib.splitString "-" name;
        in
        lib.concatStrings ([ (lib.head words) ] ++ map lib.toSentenceCase (lib.tail words));
    in
    flake-parts.lib.mkFlake { inherit inputs; } (
      { self, ... }:
      {
        # The systems both products build for. x86_64-darwin is gone from
        # nixpkgs 26.11 and from both products (docs/conventions.md, Systems).
        systems = [
          "x86_64-linux"
          "aarch64-linux"
          "aarch64-darwin"
        ];

        # This flake's package set: nixpkgs that allows exactly one unfree
        # package, google-chrome, which the darwin pdfkiln wrapper runs
        # (packages/pdfkiln.nix). Nothing else here is unfree-allowed.
        # `_module.args.pkgs` is how flake-parts sets perSystem's `pkgs`; its
        # nixpkgs module only supplies the default, which this replaces.
        imports = [
          {
            perSystem =
              { system, ... }:
              {
                _module.args.pkgs = import nixpkgs {
                  inherit system;
                  config.allowUnfreePredicate = pkg: builtins.elem (lib.getName pkg) [ "google-chrome" ];
                };
              };
          }
        ];

        flake = {
          # lib/<name>.nix is `{ lib }: { … }` and becomes lib.<name>: pure
          # functions that take `pkgs` and the product's names as arguments.
          # A kebab-case file name is a camelCase attribute: lib/ci-mode.nix
          # is lib.ciMode.
          lib = lib.mapAttrs' (name: path: lib.nameValuePair (camel name) (import path { inherit lib; })) (
            entries ./lib
          );

          # modules/<name>.nix is `{ inputs, self }: <flake-parts module>`, on this
          # flake's inputs, and becomes flakeModules.<name>, which a product imports.
          flakeModules = lib.mapAttrs (_: path: flake-parts.lib.importApply path { inherit inputs self; }) (
            entries ./modules
          );
        };

        perSystem =
          { pkgs, ... }:
          {
            # packages/<name>.nix is `{ pkgs, … }: derivation`, called with callPackage,
            # and becomes packages.<system>.<name>.
            packages = lib.mapAttrs (_: path: pkgs.callPackage path { }) (entries ./packages);

            # checks/<name>.nix is `{ pkgs, self }: derivation` and becomes
            # checks.<system>.<name>. CI builds every one of them.
            checks = lib.mapAttrs (_: path: import path { inherit pkgs self; }) (entries ./checks);

            # `nix fmt`: nixfmt-rs, as both products use. Files the nix driver
            # passes go straight through; a bare `nix fmt` formats the tree.
            formatter = pkgs.writeShellScriptBin "nixfmt" ''
              [ "$#" -gt 0 ] && exec ${lib.getExe pkgs.nixfmt-rs} "$@"
              exec ${pkgs.findutils}/bin/find . \
                \( -path ./.git -o -path ./.direnv -o -name result -o -name 'result-*' \) -prune -o \
                -name '*.nix' -type f -exec ${lib.getExe pkgs.nixfmt-rs} {} +
            '';

            # What `.envrc` enters: the linters CI runs, and nothing else.
            devShells.default = pkgs.mkShellNoCC {
              packages = [
                pkgs.actionlint
                pkgs.deadnix
                pkgs.nixfmt-rs
                pkgs.prek
                pkgs.statix
              ];
            };
          };
      }
    );
}

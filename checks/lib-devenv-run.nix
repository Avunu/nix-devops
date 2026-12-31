# The pinned devenv, run (tests/devenv-stack.sh): a shell made with
# flakeModules.devenv as a product makes one, entered as `nix develop` enters
# it, its stack started, joined, controlled, followed and stopped through the
# `devenv` on its PATH.
#
# This is what keeps a devenv that breaks the stack out of the products: the
# launcher rests on two internal parts of devenv (python/devenv_stack.py), and
# devenv reaches a product only through this flake. It runs in `nix flake
# check`, so in the required `checks` job, on Dependabot's pull requests too.
{ pkgs, self }:
let
  inherit (pkgs) lib;
  inherit (pkgs.stdenv.hostPlatform) system;

  # Fixed at evaluation, as $PWD is for a shell entered with --impure. The
  # sandbox's /tmp is this build's own.
  root = "/tmp/nix-devops-stack";

  python = lib.getExe pkgs.python3Minimal;

  shell =
    extra:
    (self.inputs.flake-parts.lib.mkFlake
      {
        inputs = {
          inherit (self.inputs) nixpkgs;
          self = {
            outPath = root;
            inputs = { };
          };
        };
      }
      {
        imports = [ self.flakeModules.devenv ];
        systems = [ system ];
        perSystem = {
          _module.args.pkgs = pkgs;
          devenv.shells.default.imports = [
            {
              devenv.root = root;
              env.STUB_FROM_SHELL = "shell env";

              tasks."stub:setup" = {
                exec = ''echo "setup $STUB_FROM_SHELL" >> "$DEVENV_ROOT/order"'';
                before = [ "devenv:processes:db" ];
              };

              processes = {
                # Ready by an exec probe, a while after it starts.
                db = {
                  exec = ''
                    echo "db $$" >> "$DEVENV_ROOT/order"
                    echo "db out"; echo "db err" >&2
                    ${pkgs.coreutils}/bin/sleep 1
                    ${pkgs.coreutils}/bin/touch "$DEVENV_ROOT/db-ready"
                    exec ${pkgs.coreutils}/bin/sleep 7001
                  '';
                  ready = {
                    exec = ''test -e "$DEVENV_ROOT/db-ready"'';
                    period = 1;
                    failure_threshold = 60;
                  };
                };
                # Waits for db to be ready.
                web = {
                  exec = ''
                    test -e "$DEVENV_ROOT/db-ready" || echo "web before db" >> "$DEVENV_ROOT/order"
                    echo "web $$" >> "$DEVENV_ROOT/order"
                    exec ${python} -u -m http.server 18080 --bind 127.0.0.1 --directory "$DEVENV_ROOT"
                  '';
                  after = [ "devenv:processes:db" ];
                  ready = {
                    http.get.port = 18080;
                    period = 1;
                    failure_threshold = 60;
                  };
                };
                # Off, but listed: `devenv processes start console` turns it on.
                console = {
                  exec = "exec ${pkgs.coreutils}/bin/sleep 7002";
                  start.enable = false;
                };
              };
            }
            extra
          ];
        };
      }
    ).devShells.${system}.default;

  shells = {
    stack = shell { nix-devops.stack.essential = [ "db" ]; };

    # What a product's port lease is: checked before the start, then held by a
    # process the rest is no use without.
    refused = shell {
      nix-devops.stack.before = ''
        echo "before in $PWD" >&2
        if [ -e "$DEVENV_ROOT/refuse" ]; then echo "the port is taken" >&2; exit 7; fi
      '';
    };
    lost = shell {
      nix-devops.stack.essential = [ "ports" ];
      processes.ports = {
        exec = ''echo "the port went" >&2; exit 3'';
        restart.on = "never";
        ready.exec = "false";
        before = [ "devenv:processes:db" ];
      };
    };

    # The same, lost while the stack runs. db takes a moment to close, and
    # says so: what a manager told twice to stop does not let it do.
    later = shell {
      nix-devops.stack.essential = [ "ports" ];
      processes.ports = {
        exec = ''
          echo "ports $$" >> "$DEVENV_ROOT/order"
          until [ -e "$DEVENV_ROOT/lose" ]; do ${pkgs.coreutils}/bin/sleep 0.1; done
          echo "the port went" >&2
          exit 3
        '';
        restart.on = "never";
        ready.exec = "true";
        before = [ "devenv:processes:db" ];
      };
      processes.db.exec = lib.mkForce ''
        trap '${pkgs.coreutils}/bin/sleep 2; echo "db closed" >> "$DEVENV_ROOT/order"; exit 0' TERM
        ${pkgs.coreutils}/bin/touch "$DEVENV_ROOT/db-ready"
        while :; do ${pkgs.coreutils}/bin/sleep 0.1; done
      '';
    };

    # A project that asks for process-compose has upstream's, untouched.
    optedOut = shell { process.manager.implementation = "process-compose"; };
  };
  # The shell's own derivation, which builds nothing, building the test: its
  # environment is what `nix develop` reads, and shellHook what it runs (and
  # what unsets $out).
  run =
    name: drv:
    drv.overrideAttrs (_: {
      name = "lib-devenv-run-${name}";
      buildPhase = ''
        result=$out
        rm -rf ${root}; mkdir -p ${root}; cd ${root}
        export HOME=${root}/home DEVENV_IN_DIRENV_SHELL=true
        eval "$shellHook"
        # devenv's own wrapper starts with /usr/bin/env, which a sandbox lacks.
        compat=$(dirname "$(type -aP devenv | tail -n 1)")
        cp -rL "$compat" ${root}/compat
        chmod -R u+w ${root}/compat
        patchShebangs ${root}/compat > /dev/null
        PATH=''${PATH//$compat/${root}/compat}
        ${lib.getExe pkgs.bash} ${../tests/devenv-stack.sh} ${name} 2>&1 | tee "$result"
      '';
    });
in
pkgs.linkFarm "lib-devenv-run" (lib.mapAttrs run shells)

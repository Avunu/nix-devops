# The devenv module flakeModules.devenv adds to every shell: devenv's native
# process manager, run by the full CLI's own daemon, so a flake shell can start
# the stack detached and list, restart, follow and stop it
# (python/devenv_stack.py has why the flake integration alone cannot).
{ devenv }:
{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.nix-devops.stack;
  stackLib = import ./. { inherit lib; };
  native = config.process.manager.implementation == "native";
  inherit (pkgs.stdenv.hostPlatform) system;

  stack = stackLib.command {
    inherit pkgs;
    settings = {
      # The full CLI from the same revision as the modules, on devenv's own
      # nixpkgs: the build devenv.cachix.org has.
      devenv = lib.getExe' devenv.packages.${system}.devenv "devenv";
      bash = lib.getExe pkgs.bash;
      tasks = "${config.task.config}";
      inherit (config.devenv) root runtime;
      cache = config.devenv.dotfile;
      before = lib.optionalString (cfg.before != "") "${pkgs.writeShellScript "stack-before" cfg.before}";
      inherit (cfg) essential;
      scope = lib.optionalAttrs (cfg.scope != null) cfg.scope;
    };
  };
in
{
  options.nix-devops.stack = {
    before = lib.mkOption {
      type = lib.types.lines;
      default = "";
      description = ''
        Shell run when `devenv up` starts the stack, before the process manager,
        and not when it joins one that is running. When it fails nothing starts.
        What `process.manager.before` is for the other managers: the native one
        refuses that.
      '';
    };

    essential = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "ports" ];
      description = ''
        Processes the stack is no use without. `devenv up -d` returns once they
        are ready. When one ends, the whole stack is stopped and its log is
        printed: by `devenv up`, which then exits 1, or after `devenv up -d`
        into the manager's own log (`processes/daemon.log` in
        $DEVENV_RUNTIME). One stopped by hand (`devenv processes stop`) is not
        one that ended.
      '';
    };

    scope = lib.mkOption {
      default = null;
      description = ''
        A systemd scope the process manager and everything under it runs in,
        where the machine has a user manager; elsewhere it runs without one.
      '';
      type = lib.types.nullOr (
        lib.types.submodule {
          options = {
            name = lib.mkOption {
              type = lib.types.strMatching "[A-Za-z0-9_.-]+";
              description = "The unit's name, before the launcher's PID.";
            };
            description = lib.mkOption {
              type = lib.types.str;
              default = "";
              description = "The unit's description.";
            };
            properties = lib.mkOption {
              type = lib.types.attrsOf lib.types.str;
              default = { };
              example = {
                MemoryHigh = "60%";
              };
              description = "Properties for `systemd-run -p`.";
            };
          };
        }
      );
    };
  };

  config = lib.mkMerge [
    # devenv's default under the flake integration is process-compose. A
    # project can still set it back; then none of the below applies, and
    # `devenv up` is upstream's.
    { process.manager.implementation = lib.mkDefault "native"; }

    (lib.mkIf (native && config.processes != { }) {
      # Replaces the launcher rather than running under it: nothing is left for
      # that to wait for, and a signal reaches `stack` itself.
      process.manager.command = ''exec ${lib.getExe stack} up "$@"'';

      # After devenv's flake-compat, which puts its wrapper first the same way.
      enterShell = lib.mkAfter ''
        export PATH=${stackLib.shim { inherit pkgs stack; }}/bin:$PATH
      '';
    })
  ];
}

# devenv's native process manager in a flake shell (docs/library.md,
# Development shell). devenv itself is this flake's input, so the products get
# the one its checks have run (checks.lib-devenv-run) and never one of their own.
#
# A product imports flakeModules.devenv (modules/devenv.nix) and sees only
# `nix-devops.stack` (./module.nix); these are its parts.
{ lib }:

let
  pythonLib = import ../python { inherit lib; };

  modules =
    pkgs:
    pkgs.runCommandLocal "devenv-stack-modules" { } ''
      mkdir -p $out
      cp --no-preserve=mode ${../../python/devenv_stack.py} $out/devenv_stack.py
      cp --no-preserve=mode ${../../python/native_manager.py} $out/native_manager.py
    '';
in
{
  # The devenv module: `module { devenv }`, `devenv` this flake's input.
  module = import ./module.nix;

  # `<name> {up,down,processes …}` (python/devenv_stack.py) on `settings`, the
  # attributes of its Settings.
  command =
    {
      pkgs,
      settings,
      name ? "devenv-stack",
      python ? pkgs.python3Minimal,
    }:
    pythonLib.command {
      inherit pkgs name python;
      modules = modules pkgs;
      imports = "import devenv_stack";
      main = "devenv_stack.main(sys.argv[1:], ${builtins.toJSON "${pkgs.writeText "${name}.json" (builtins.toJSON settings)}"})";
    };

  # `devenv`, as a flake shell has it: `down` and `processes` are `stack`'s (a
  # `command`), and everything else devenv's own flake wrapper's, the next
  # `devenv` on PATH. `up` goes there too: the wrapper re-enters the shell
  # when that is stale, and then runs process.manager.command, which is
  # `stack` again.
  shim =
    { pkgs, stack }:
    pkgs.writeShellScriptBin "devenv" ''
      case "''${1:-}" in
        down | processes) exec ${lib.getExe stack} "$@" ;;
      esac
      self="$(${pkgs.coreutils}/bin/readlink -f "''${BASH_SOURCE[0]}")"
      while IFS= read -r candidate; do
        if [ "$(${pkgs.coreutils}/bin/readlink -f "$candidate")" != "$self" ]; then
          case "''${1:-}" in
            up | test | tasks | version) exec "$candidate" "$@" ;;
          esac
          # The wrapper has no other command: it answers `help`, and anything it
          # does not know, with its usage and a failure. This adds to that, and
          # not to a command a later devenv may have.
          "$candidate" "$@" && exit
          rc=$?
          echo "down            Stop the processes"
          echo "processes       List, wait for, start, stop and restart the running processes, and read their logs"
          echo
          echo "'up' takes -d to return once they have started, and the names of processes to start only those."
          exit "$rc"
        fi
      done < <(type -aP devenv)
      echo "devenv: not in a devenv shell" >&2
      exit 1
    '';
}

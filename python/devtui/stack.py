"""The stack: which manager runs it, and starting it detached, as it is or
after re-evaluating the shell.

The stack's processes are fixed when `devenv up` evaluates them, so a change
that alters them (an OCA repository's addons path, a Frappe app in the uv
workspace) only takes effect from a fresh evaluation. Under devenv's flake
integration, `devenv up` is a wrapper (devenv's src/modules/flake-compat.nix)
that runs the shell's own process manager as it was loaded when the shell is a
direnv one ($DIRENV_DIR, or $DEVENV_IN_DIRENV_SHELL=true), and re-enters
`nix develop` first, re-evaluating, otherwise. So:

  - start: `devenv up -D` with the shell's environment;
  - rebuild: stop the project, then the same command with neither variable
    set, which re-evaluates the flake and starts what it now says.

-D is process-compose's spelling of detached, and lib.devenv's `devenv up`
takes it too, so one command line starts either. Both export PC_TUI_ENABLED=0
(devenv's process-compose manager reads it): the TUI is the interface, and the
manager serves its socket in the background, so the stack outlives the TUI.
Standard library only.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence

import native_manager
from native_manager import Error

from devtui import pc

Client = pc.Client | native_manager.Client
Process = pc.Process | native_manager.Process

__all__ = ["Client", "Error", "Process", "client", "command", "environment"]

UP = ("devenv", "up", "-D")

#: What makes devenv's flake wrapper use the loaded shell rather than
#: re-entering it.
LOADED_SHELL = (
    "DIRENV_DIR",
    "DIRENV_FILE",
    "DIRENV_DIFF",
    "DIRENV_WATCHES",
    "DEVENV_IN_DIRENV_SHELL",
)


def client(socket: str = "") -> Client:
    """The stack's manager: process-compose on `socket` (the spec's
    "stack.socket"), or on the $PC_SOCKET_PATH its shell exports, and
    otherwise devenv's native one."""
    if socket or os.environ.get("PC_SOCKET_PATH"):
        return pc.Client(socket or None)
    return native_manager.Client()


def command(
    up: Sequence[str] = (), rebuild: Sequence[str] = (), *, fresh: bool
) -> list[str]:
    if fresh and rebuild:
        return list(rebuild)
    return list(up or UP)


def environment(
    base: Mapping[str, str] | None = None, *, fresh: bool
) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    env["PC_TUI_ENABLED"] = "0"
    env["DEVENV_PROCESS_MANAGER_BACKGROUND"] = "1"
    if fresh:
        for name in LOADED_SHELL:
            env.pop(name, None)
    return env

"""devenv's native process manager, over its unix socket.

The manager (the daemon behind `devenv up`, devenv-processes in Rust) listens
on $DEVENV_RUNTIME/processes/native.sock and speaks newline-delimited JSON:
one request per connection, one response back; `attach` keeps the connection
open and streams events instead. This is the client both halves of the shared
development shell use: python/devenv_stack.py, which starts and stops the
manager, and the TUI (python/devtui), which watches it.

The protocol is devenv's own (devenv-processes/src/manager.rs, ApiRequest and
ApiResponse) and promises no stability, so this repository pins devenv and
runs this client against it (checks.lib-devenv-run). Read leniently here: a
field a release adds or drops is not an error.

Standard library only, and Python 3.11.
"""

from __future__ import annotations

import errno
import json
import os
import socket
import struct
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: ProcessPhase (devenv-processes/src/manager.rs) in the one word the TUI and
#: `devenv processes list` print. `not_started` is a process with
#: start.enable = false that nobody has started: off, not down.
STATES = {
    "ready": "up",
    "waiting": "starting",
    "starting": "starting",
    "stopping": "down",
    "stopped": "down",
    "exited": "done",
    "gave_up": "failed",
    "not_started": "off",
}

#: Phases a process does not leave by itself.
ENDED = frozenset({"stopped", "exited", "gave_up"})


class Error(Exception):
    """A request the manager answered with an error, or did not answer."""


class Unavailable(Error):
    """Nothing is listening on the socket: the stack is not running."""


@dataclass(frozen=True)
class Process:
    name: str
    status: str
    restarts: int = 0
    # What process-compose's client (devtui/pc.py) also reports and the native
    # manager does not: a probe shows in the phase, and it names no pid.
    ready: str = ""
    has_probe: bool = False
    exit_code: int = 0
    pid: int = 0

    @property
    def state(self) -> str:
        """up, starting, done (exited and not to be restarted), failed (given
        up on), down, or off (never started, start.enable = false)."""
        return STATES.get(self.status, "down")

    @property
    def running(self) -> bool:
        return self.status in ("starting", "ready")


def _process(row: Any) -> Process:
    row = row if isinstance(row, dict) else {}
    restarts = row.get("restart_count", 0)
    return Process(
        name=str(row.get("name", "")),
        status=str(row.get("phase", "")),
        restarts=restarts if isinstance(restarts, int) else 0,
    )


def event_processes(event: dict[str, Any]) -> list[Process]:
    """The processes an `attach` event tells of: all of them in the snapshot it
    opens with, one in a status change, none in a log line."""
    if event.get("event") == "status":
        return [_process(event.get("info"))]
    rows = event.get("processes") if event.get("event") == "snapshot" else None
    return [_process(row) for row in rows] if isinstance(rows, list) else []


def processes_dir(runtime: str | None = None) -> Path:
    """Where the manager keeps its socket, PID file and logs."""
    base = runtime or os.environ.get("DEVENV_RUNTIME", "")
    if not base:
        raise Unavailable("not in a devenv shell ($DEVENV_RUNTIME is not set)")
    return Path(base) / "processes"


def _peer_pid(sock: socket.socket) -> int | None:
    """The process that listens on the other end, as the kernel knows it: a
    PID file can outlive its manager and name a stranger."""
    try:
        if sys.platform == "darwin":
            # sys/un.h: SOL_LOCAL, LOCAL_PEERPID.
            return struct.unpack("i", sock.getsockopt(0, 0x002, 4))[0] or None
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        return struct.unpack("3i", creds)[0] or None
    except (OSError, AttributeError):
        return None


def _is_manager(pid: int) -> bool:
    """Whether `pid` runs `devenv daemon-processes` (this user's or not)."""
    try:
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        if sys.platform != "darwin":
            return False
        found = subprocess.run(
            ["/bin/ps", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            check=False,
        )
        argv = found.stdout.split()
    return b"daemon-processes" in argv


class Client:
    """The native manager of the shell whose runtime directory is `runtime`
    (default $DEVENV_RUNTIME), or the one on `path`."""

    def __init__(
        self,
        path: str | None = None,
        *,
        runtime: str | None = None,
        timeout: float = 5.0,
    ) -> None:
        self._path = path
        self._runtime = runtime
        self.timeout = timeout

    @property
    def path(self) -> Path:
        if self._path:
            return Path(self._path)
        return processes_dir(self._runtime) / "native.sock"

    @property
    def pid_file(self) -> Path:
        return self.path.with_name("native-manager.pid")

    # -- the wire ------------------------------------------------------------------

    def _connect(self, timeout: float | None) -> socket.socket:
        path = self.path
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(str(path))
        except OSError as exc:
            sock.close()
            if exc.errno in (errno.ENOENT, errno.ECONNREFUSED):
                raise Unavailable(f"nothing is listening on {path}") from exc
            raise Error(f"{path}: {exc}") from exc
        return sock

    def request(self, command: str, *, timeout: float | None = -1, **args: Any) -> Any:
        """One request, its answer decoded. `timeout` None waits for as long as
        the work takes (`wait`, and `start`, which runs the tasks before it)."""
        limit = self.timeout if timeout == -1 else timeout
        with self._connect(limit) as sock:
            try:
                sock.sendall(json.dumps({"command": command, **args}).encode() + b"\n")
                with sock.makefile("rb") as stream:
                    line = stream.readline()
            except OSError as exc:
                raise Error(f"{command}: {exc or 'timed out'}") from exc
        if not line:
            # It accepted and hung up: on its way down.
            raise Unavailable(f"{command}: the process manager closed the connection")
        try:
            answer = json.loads(line)
        except ValueError as exc:
            raise Error(f"{command}: not JSON: {line[:80]!r}") from exc
        if not isinstance(answer, dict):
            raise Error(f"{command}: unexpected answer {answer!r}")
        if answer.get("status") == "error":
            raise Error(str(answer.get("message", "unknown error")))
        return answer

    def events(self) -> Iterator[dict[str, Any]]:
        """`attach`: a snapshot, then each status change and log line, until
        the manager stops or drops this client."""
        with self._connect(self.timeout) as sock:
            sock.sendall(b'{"command": "attach"}\n')
            sock.settimeout(None)
            with sock.makefile("rb") as stream:
                while True:
                    try:
                        line = stream.readline()
                        event = json.loads(line) if line else None
                    except ConnectionError:
                        return
                    except ValueError:
                        continue
                    if event is None:
                        return
                    if isinstance(event, dict):
                        if event.get("status") == "error":
                            raise Error(str(event.get("message", "unknown error")))
                        yield event

    # -- asking ----------------------------------------------------------------------

    def alive(self) -> bool:
        """Whether there is a manager, one on its way down included: a stack
        started before it is gone would be handed to it."""
        return self.pid() is not None

    def pid(self) -> int | None:
        """The running manager, or None. The socket's own peer first; without
        an answer there, the PID file, if what it names is a manager."""
        try:
            with self._connect(self.timeout) as sock:
                pid = _peer_pid(sock)
            if pid:
                return pid
        except Error:
            pass
        try:
            pid = int(self.pid_file.read_text().strip())
        except (OSError, ValueError, Error):
            return None
        return pid if _is_manager(pid) else None

    def processes(self) -> list[Process]:
        rows = self.request("list").get("processes", [])
        found = [_process(row) for row in rows] if isinstance(rows, list) else []
        return sorted(found, key=lambda p: p.name)

    def process(self, name: str) -> Process:
        return _process(self.request("status", name=name).get("info"))

    def logs(self, name: str, limit: int = 500) -> list[str]:
        """The last `limit` lines of each stream. The manager keeps the two
        apart, so when both have output each is headed by its name."""
        answer = self.request("logs", name=name, lines=limit)
        out, err = (
            str(answer.get(stream, "") or "").splitlines()
            for stream in ("stdout", "stderr")
        )
        if out and err:
            return ["==> stdout <==", *out, "", "==> stderr <==", *err]
        return out or err

    def wait(self, timeout: float | None = None) -> None:
        """Until every process is ready, or has ended, or waits on one that is
        off. The caller looks at how each ended up."""
        self.request("wait", timeout=timeout)

    # -- telling ---------------------------------------------------------------------

    def start(self, name: str) -> None:
        self.start_all([name])

    def start_all(self, names: list[str]) -> None:
        """Start `names` and what they need. One already up is left alone."""
        outcome = self.request("start", timeout=None, names=names).get("outcome", {})
        unknown = outcome.get("unknown") or []
        failed = outcome.get("failed") or []
        if unknown:
            raise Error(
                f"{', '.join(unknown)}: not known to the running stack, which was"
                " started from another configuration; `devenv down`, then start it"
            )
        if failed:
            raise Error(f"could not start {', '.join(failed)}")

    def stop(self, name: str) -> None:
        self.request("stop", timeout=60, name=name)

    def restart(self, name: str) -> None:
        self.request("restart", timeout=None, name=name)

    def _stopping(self, pid: int) -> Path:
        return self.path.with_name(f"stopping-{pid}")

    def stopping(self, pid: int) -> bool:
        """Whether `shutdown` has asked the manager `pid` to stop."""
        return self._stopping(pid).exists()

    def forget_stopped(self) -> None:
        """Clear what `shutdown` left for managers that are gone."""
        for marker in self.path.parent.glob("stopping-*"):
            marker.unlink(missing_ok=True)

    def shutdown(self) -> None:
        """Ask the manager to stop every process and then itself. Returns at
        once: `alive` (or `pid`) says when it has.

        It is asked once, however many ask (`devenv down` in two terminals, or
        beside a `devenv up` that saw the stack fail): a second signal has it
        kill what has not stopped yet, a database that is closing included.
        """
        pid = self.pid()
        if pid is None:
            return
        marker = self._stopping(pid)
        try:
            marker.touch(mode=0o600, exist_ok=False)
        except FileExistsError:
            return
        except OSError:
            pass
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            pass
        except OSError as exc:
            marker.unlink(missing_ok=True)
            raise Error(f"could not stop the process manager ({pid}): {exc}") from exc

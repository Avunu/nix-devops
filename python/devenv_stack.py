"""devenv's native process manager from a flake shell: what `devenv up`,
`devenv down` and `devenv processes` run (lib.devenv, docs/library.md).

devenv's flake integration has the native manager only in part. Its `devenv`
is a wrapper with `up`, `test`, `tasks` and `version`; its `up` runs
`devenv-tasks run` in the foreground, which supervises the processes but opens
no control socket and writes no PID file, so nothing can list, restart or stop
them, and every argument is ignored. The full CLI has all of it, in the
`devenv daemon-processes CONFIG` that its own `devenv up -d` re-executes: a
manager that reads one JSON file and needs no devenv.nix. This starts that
one, from the same pinned devenv, with the tasks the flake evaluated.

`daemon-processes` is hidden, so internal, and so is the byte it waits for on
stdin before it starts. That is why devenv is an input of nix-devops, and why
checks.lib-devenv-run runs all of this against it: a devenv that changes either
fails there, before a product sees it.

The settings are a JSON file lib/devenv writes at evaluation. Standard library
only, and Python 3.11.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import native_manager
from native_manager import Client, Error, Process, Unavailable

PREFIX = "devenv:processes:"

#: The marker byte that lets a daemon start (devenv-core/src/ports/handoff.rs).
#: The other marker hands over a reserved port; under the flake integration
#: devenv's port allocator reserves none.
START = b"\x01"

#: How long the manager may take to publish itself, an essential process to be
#: ready, and the whole stack to stop, in seconds.
PUBLISH = 120
ESSENTIAL = 120
STOP = 120

#: How an essential process is lost. Not `stopped`: someone stopped that one, or
#: the whole stack.
LOST = frozenset({"exited", "gave_up"})

#: The one argument that makes this the watcher of a detached stack, and how
#: often that looks, in seconds.
WATCH = "--watch-essential"
INTERVAL = 1.0


@dataclass(frozen=True)
class Settings:
    #: The full CLI, and the bash its exec probes run in.
    devenv: str
    bash: str
    tasks: Path
    root: str
    runtime: str
    cache: str
    #: A script run before a cold start; its failure is the start's.
    before: str = ""
    #: Processes the stack is no use without: one that ends takes it down.
    essential: tuple[str, ...] = ()
    #: A systemd scope for the manager: {name, description, properties}.
    scope: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str) -> Settings:
        data = json.loads(Path(path).read_text())
        return cls(
            devenv=data["devenv"],
            bash=data["bash"],
            tasks=Path(data["tasks"]),
            root=data["root"],
            runtime=data["runtime"],
            cache=data["cache"],
            before=data.get("before") or "",
            essential=tuple(data.get("essential") or ()),
            scope=data.get("scope") or {},
        )


def say(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# -- what to start ----------------------------------------------------------------------


def _names(tasks: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        task["name"].removeprefix(PREFIX): task
        for task in tasks
        if task["name"].startswith(PREFIX)
    }


def _enabled(task: dict[str, Any]) -> bool:
    start = (task.get("process") or {}).get("start") or {}
    return start.get("enable", True) is not False


def _needs(tasks: Sequence[dict[str, Any]], names: Sequence[str]) -> set[str]:
    """The tasks `names` need, themselves included: `after`, others' `before`
    and `wantedBy`, through tasks of every type."""
    edges: dict[str, set[str]] = {}
    for task in tasks:
        name = task["name"]
        for dep in task.get("after") or []:
            edges.setdefault(name, set()).add(dep.rsplit("@", 1)[0])
        for key in ("before", "wanted_by"):
            for dep in task.get(key) or []:
                edges.setdefault(dep.rsplit("@", 1)[0], set()).add(name)
    found: set[str] = set()
    todo = [PREFIX + name for name in names]
    while todo:
        task_name = todo.pop()
        if task_name not in found:
            found.add(task_name)
            todo.extend(edges.get(task_name, ()))
    return found


def select(
    tasks: list[dict[str, Any]], names: Sequence[str]
) -> tuple[list[str], list[str], str]:
    """What `devenv up [NAME…]` launches, as the full CLI decides it: the roots,
    the processes to launch, and the run mode. With names, `tasks` is edited:
    those start whatever start.enable says, with the enabled ones they need,
    and no other does. Without, every process is a root, so one that is off is
    listed and can be started later."""
    known = _names(tasks)
    if not known:
        raise Error("No 'processes' option defined: https://devenv.sh/processes/")
    if not names:
        return (
            [PREFIX + name for name in known],
            [name for name, task in known.items() if _enabled(task)],
            "all",
        )
    names = list(dict.fromkeys(names))
    unknown = [name for name in names if name not in known]
    if unknown:
        raise Error(
            f"no such process: {', '.join(unknown)} (there are: {', '.join(known)})"
        )
    needed = _needs(tasks, names)
    for name, task in known.items():
        enable = name in names or (_enabled(task) and PREFIX + name in needed)
        process = task.get("process") or {}
        task["process"] = {**process, "start": {"enable": enable}}
    return [PREFIX + name for name in names], names, "before"


# -- starting -------------------------------------------------------------------------------


@contextlib.contextmanager
def _lock(directory: Path) -> Iterator[None]:
    """One start at a time: a second `devenv up` waits, then finds the first's."""
    with open(directory / "devenv-stack.lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _scoped(scope: dict[str, Any], argv: list[str]) -> list[str]:
    """`argv` in a systemd scope of its own, where there is a user manager to
    ask. systemd-run is PATH's: it has to talk to the one that is running.
    With --scope it execs `argv`, so the PID and the file descriptors are ours.
    """
    if not scope or not shutil.which("systemd-run"):
        return argv
    probe = subprocess.run(
        ["systemctl", "--user", "show-environment"], capture_output=True, check=False
    )
    if probe.returncode != 0:
        return argv
    properties = [
        word
        for key, value in (scope.get("properties") or {}).items()
        for word in ("-p", f"{key}={value}")
    ]
    return [
        "systemd-run",
        "--user",
        "--scope",
        "--quiet",
        "--collect",
        f"--unit={scope['name']}-{os.getpid()}",
        f"--description={scope.get('description') or scope['name']}",
        *properties,
        "--",
        *argv,
    ]


def _tail(path: Path, lines: int = 20) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return ""


def _launch(
    settings: Settings, directory: Path, config: dict[str, Any], client: Client
) -> None:
    """Start the manager in a session of its own, and return once it has
    published its PID, which it does after its socket is up."""
    config_file = directory / "daemon-config.json"
    log_file = directory / "daemon.log"
    # The environment is in it, secrets included. The daemon deletes it.
    config_file.unlink(missing_ok=True)
    handle = os.open(config_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with open(handle, "w") as out:
        json.dump(config, out)
    client.pid_file.unlink(missing_ok=True)
    client.forget_stopped()
    # Appended to, by the manager and by `_watch_detached`'s watcher.
    log_file.write_bytes(b"")

    ours, theirs = socket.socketpair()
    with ours, theirs, open(log_file, "ab") as log:
        argv = [settings.devenv, "daemon-processes", str(config_file)]
        child = subprocess.Popen(
            _scoped(settings.scope, argv),
            cwd=settings.root,
            stdin=theirs,
            stdout=subprocess.DEVNULL,
            stderr=log,
            start_new_session=True,
        )
        theirs.close()
        with contextlib.suppress(BrokenPipeError):
            ours.sendall(START)

    deadline = time.monotonic() + PUBLISH
    while True:
        with contextlib.suppress(OSError, ValueError):
            if int(client.pid_file.read_text().strip()) == child.pid:
                return
        code = child.poll()
        if code is None and time.monotonic() > deadline:
            child.terminate()
            code = f"nothing for {PUBLISH} s"
        if code is not None:
            config_file.unlink(missing_ok=True)
            raise Error(
                f"the process manager did not start ({code}); {log_file}:\n"
                + _tail(log_file)
            )
        time.sleep(0.05)


def _dead(settings: Settings, processes: Sequence[Process]) -> list[Process]:
    return [p for p in processes if p.name in settings.essential and p.status in LOST]


def _give_up(client: Client, dead: Sequence[Process]) -> int:
    """An essential process is gone: say why, and stop the rest."""
    for process in dead:
        say(f"\n{process.name} ended ({process.status}); its log ends:")
        with contextlib.suppress(Error):
            for line in client.logs(process.name, 20):
                say(f"  {line}")
    say("Stopping: the stack does not run without it.")
    stop(client)
    return 1


def _await_essential(
    settings: Settings, client: Client, launched: Sequence[str]
) -> list[Process]:
    """Until each essential process is ready; those that ended instead."""
    names = set(settings.essential) & set(launched)
    deadline = time.monotonic() + ESSENTIAL
    while names:
        found = [p for p in client.processes() if p.name in names]
        dead = _dead(settings, found)
        if dead:
            return dead
        if all(p.status in ("ready", "stopped") for p in found):
            break
        if time.monotonic() > deadline:
            say(
                f"{', '.join(sorted(names))}: not ready after {ESSENTIAL} s;"
                " see `devenv processes logs`"
            )
            break
        time.sleep(0.1)
    return []


def _watch_detached(settings: Settings, directory: Path) -> None:
    """Leave `watch` behind for a stack no `devenv up` follows."""
    if not settings.essential:
        return
    with open(directory / "daemon.log", "ab") as log:
        subprocess.Popen(
            [sys.argv[0], WATCH],
            cwd=settings.root,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )


def watch(settings: Settings, client: Client) -> int:
    """Stop the stack when an essential process ends, as `follow` does; until
    then, wait for it to stop. The manager itself knows of no such thing."""
    pid = client.pid()
    while pid is not None and client.pid() == pid and not client.stopping(pid):
        dead: list[Process] = []
        # Busy, or on its way down.
        with contextlib.suppress(Error):
            dead = _dead(settings, client.processes())
        if dead:
            return _give_up(client, dead)
        time.sleep(INTERVAL)
    return 0


def up(settings: Settings, names: Sequence[str], *, detach: bool) -> int:
    client = Client(runtime=settings.runtime)
    directory = native_manager.processes_dir(settings.runtime)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    tasks = json.loads(settings.tasks.read_text())
    roots, launch, mode = select(tasks, names)

    with _lock(directory):
        pid = client.pid()
        cold = pid is None
        if cold:
            if settings.before:
                code = subprocess.run(
                    [settings.bash, settings.before], cwd=settings.root, check=False
                ).returncode
                if code != 0:
                    return code
            _launch(
                settings,
                directory,
                {
                    "tasks": tasks,
                    "roots": roots,
                    "run_mode": mode,
                    "runtime_dir": str(directory),
                    "cache_dir": settings.cache,
                    "env": dict(os.environ),
                    "bash": settings.bash,
                    "exit_on_idle": False,
                    "supervisor": "native",
                },
                client,
            )
        else:
            client.start_all(launch)

    if detach:
        dead: list[Process] = []
        try:
            dead = _await_essential(settings, client, launch)
        finally:
            # On Ctrl-C too, which leaves the stack running. One found running
            # has its own, or the `devenv up` it was started by.
            if cold and not dead:
                _watch_detached(settings, directory)
        if dead:
            return _give_up(client, dead)
        state = "Started" if cold else "Already running"
        say(f"{state} (PID {client.pid()}). `devenv processes list` shows the stack,")
        say("`devenv processes logs NAME` a log, `devenv down` stops it.")
        return 0
    return follow(settings, client, owner=cold)


# -- following ---------------------------------------------------------------------------------


class _Interrupted(Exception):
    pass


#: Colours for the names in a followed log, one per process in turn.
COLOURS = (36, 33, 35, 32, 34, 96, 93, 95, 92, 94)


class _Printer:
    def __init__(self) -> None:
        self.colour = sys.stdout.isatty() and "NO_COLOR" not in os.environ
        self.width = 0
        self.names: dict[str, int] = {}

    def __call__(self, name: str, text: str, *, dim: bool = False) -> None:
        self.width = max(self.width, len(name))
        head = f"{name:<{self.width}} |"
        if self.colour:
            code = self.names.setdefault(name, COLOURS[len(self.names) % len(COLOURS)])
            head = f"\x1b[{code}m{head}\x1b[0m"
            text = f"\x1b[2m{text}\x1b[0m" if dim else text
        print(head, text, flush=True)


def follow(settings: Settings, client: Client, *, owner: bool) -> int:
    """Every process's log until the stack stops. Ctrl-C stops the stack this
    command started (`owner`), and only leaves one it found running."""

    def interrupt(_signum: int, _frame: Any) -> None:
        raise _Interrupted

    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    previous = {number: signal.signal(number, interrupt) for number in signals}
    show = _Printer()
    phases: dict[str, str] = {}
    try:
        if not owner:
            say("Following the running stack; Ctrl-C leaves it running.")
        while True:
            with contextlib.suppress(Unavailable):
                for event in client.events():
                    if event.get("event") == "log":
                        show(str(event.get("name", "")), str(event.get("line", "")))
                        continue
                    seen = native_manager.event_processes(event)
                    for process in seen:
                        if phases.get(process.name) != process.status:
                            phases[process.name] = process.status
                            show(process.name, f"({process.status})", dim=True)
                    dead = _dead(settings, seen)
                    if dead:
                        return _give_up(client, dead)
            # The stream ended: the manager is gone, or dropped a reader that
            # stood still (a paused terminal).
            if client.pid() is None:
                break
            time.sleep(0.2)
        if client.pid_file.exists():
            say("The process manager died; `devenv up` starts the stack again.")
            return 1
        say("The stack was stopped.")
        return 0
    except (_Interrupted, BrokenPipeError):
        # A second Ctrl-C reaches `stop`, which passes it on.
        if not owner:
            with contextlib.suppress(OSError):
                say("\nThe stack is still running; `devenv down` stops it.")
            return 0
        with contextlib.suppress(OSError):
            say("\nStopping the stack…")
        return stop(client)
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


# -- stopping -------------------------------------------------------------------------------------


def stop(client: Client) -> int:
    """Stop every process and the manager. Each process has its own shutdown
    timeout; past STOP, or on a second Ctrl-C, the manager is told again, and
    then kills what is left."""
    pid = client.pid()
    if pid is None:
        return 0

    def gone(seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if not _running(pid):
                return True
            time.sleep(0.1)
        return False

    client.shutdown()
    for patience in (STOP, 10):
        try:
            if gone(patience):
                return 0
            say(f"The process manager ({pid}) is still up; insisting.")
        except (_Interrupted, KeyboardInterrupt):
            say("Stopping now.")
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
    if gone(10):
        return 0
    say(f"The process manager ({pid}) does not stop.")
    return 1


def _running(pid: int) -> bool:
    # Ours to reap when this command started it.
    with contextlib.suppress(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


# -- the command line -----------------------------------------------------------------------------


def _table(processes: Sequence[Process]) -> str:
    rows = [("NAME", "STATE", "PHASE", "RESTARTS")]
    rows += [(p.name, p.state, p.status, str(p.restarts)) for p in processes]
    widths = [max(len(row[i]) for row in rows) for i in range(4)]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip()
        for row in rows
    )


def _json(processes: Sequence[Process]) -> str:
    return json.dumps(
        [
            {
                "name": p.name,
                "state": p.state,
                "phase": p.status,
                "restarts": p.restarts,
            }
            for p in processes
        ]
    )


def _wait(client: Client, timeout: float) -> int:
    try:
        client.wait(timeout)
    except Unavailable:
        raise
    except Error:
        waiting = [p.name for p in client.processes() if p.state == "starting"]
        say(f"not ready after {timeout:g} s: {', '.join(waiting) or 'unknown'}")
        return 1
    failed = [p.name for p in client.processes() if p.state == "failed"]
    if failed:
        say(f"failed: {', '.join(failed)}")
        return 1
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="devenv", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)

    def add_up(group: Any) -> None:
        up_ = group.add_parser("up", help="start the stack, or join it")
        up_.add_argument("names", nargs="*", metavar="PROCESS")
        # -D and --detached are process-compose's, which `devenv up` took here
        # before the native manager. The full CLI's are -d and --detach.
        up_.add_argument(
            "-d",
            "--detach",
            "-D",
            "--detached",
            action="store_true",
            help="return once it has started",
        )

    add_up(commands)
    commands.add_parser("down", help="stop the stack")
    group = commands.add_parser(
        "processes", help="look at and control the running stack"
    ).add_subparsers(dest="action", required=True)
    add_up(group)
    group.add_parser("down", help="stop the stack")
    group.add_parser("attach", help="follow every process's log")
    listing = group.add_parser("list", help="every process and its state")
    listing.add_argument("--json", action="store_true")
    status = group.add_parser("status", help="one process")
    status.add_argument("name")
    status.add_argument("--json", action="store_true")
    logs = group.add_parser("logs", help="the end of a process's log")
    logs.add_argument("name")
    logs.add_argument("-n", "--lines", type=int, default=100)
    for verb, about in (
        ("start", "start one process, and what it needs"),
        ("restart", "restart one process"),
        ("stop", "stop one process"),
    ):
        group.add_parser(verb, help=about).add_argument("name")
    wait = group.add_parser(
        "wait", help="until every process is ready; exits 1 if one has failed"
    )
    wait.add_argument("--timeout", type=float, default=120)
    return parser


def _run(settings: Settings, args: argparse.Namespace) -> int:
    command = args.action if args.command == "processes" else args.command
    if command == "up":
        return up(settings, args.names, detach=args.detach)
    client = Client(runtime=settings.runtime)
    if client.pid() is None:
        say("The stack is not running; `devenv up` starts it.")
        return 1
    if command == "down":
        return stop(client)
    if command == "attach":
        return follow(settings, client, owner=False)
    if command == "list":
        processes = client.processes()
        print(_json(processes) if args.json else _table(processes))
    elif command == "status":
        found = [client.process(args.name)]
        print(_json(found) if args.json else _table(found))
    elif command == "logs":
        print("\n".join(client.logs(args.name, args.lines)))
    elif command == "wait":
        return _wait(client, args.timeout)
    else:
        getattr(client, command)(args.name)
    return 0


def _without_tui(argv: Sequence[str]) -> list[str]:
    """`argv` without process-compose's -t and --tui, which a script with no
    terminal passed to `devenv up` to turn its text UI off."""
    if "up" not in argv[:2]:
        return list(argv)
    kept = [arg for arg in argv if not re.fullmatch(r"(-t|--tui)(=.*)?", arg)]
    if len(kept) != len(argv):
        say("devenv: up has no text UI to turn on or off; -t is ignored.")
    return kept


def main(argv: Sequence[str], settings_file: str) -> int:
    if list(argv) == [WATCH]:
        settings = Settings.load(settings_file)
        return watch(settings, Client(runtime=settings.runtime))
    args = _parser().parse_args(_without_tui(argv))
    try:
        return _run(Settings.load(settings_file), args)
    except Error as exc:
        say(f"devenv: {exc}")
        return 1
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        # `devenv processes logs web | head`: the reader has seen enough.
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        return 0

"""python/devenv_stack.py's rules on their own: what `devenv up [NAME…]`
starts, and the command line. What it does with a real manager is
tests/devenv-stack.sh's.

Run: python -I tests/test_devenv_stack.py <python/>
"""

import copy
import os
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

if len(sys.argv) < 2:
    sys.exit("usage: test_devenv_stack.py <python dir>")
sys.path.insert(0, sys.argv.pop(1))

import devenv_stack
from native_manager import Error

P = devenv_stack.PREFIX


def process(name, enable=True, **task):
    return {"name": P + name, "process": {"start": {"enable": enable}}, **task}


# api needs db through a task, and cache through cache's own `before`; seed is
# selected by api; mail is what api needs and is off; docs is nobody's.
TASKS = [
    process("api", after=["app:migrate@succeeded", P + "mail@started"]),
    {"name": "app:migrate", "after": [P + "db"]},
    process("db"),
    process("cache", before=[P + "api"]),
    process("seed", wanted_by=[P + "api"]),
    process("mail", enable=False),
    process("docs"),
]


class SelectTest(unittest.TestCase):
    def select(self, *names):
        tasks = copy.deepcopy(TASKS)
        roots, launch, mode = devenv_stack.select(tasks, names)
        on = {
            t["name"].removeprefix(P)
            for t in tasks
            if t["name"].startswith(P) and t["process"]["start"]["enable"]
        }
        return [r.removeprefix(P) for r in roots], launch, mode, on

    def test_everything(self):
        roots, launch, mode, on = self.select()
        self.assertEqual(roots, ["api", "db", "cache", "seed", "mail", "docs"])
        self.assertEqual(launch, ["api", "db", "cache", "seed", "docs"])
        self.assertEqual(mode, "all")
        self.assertNotIn("mail", on)

    def test_some(self):
        roots, launch, mode, on = self.select("api", "api")
        self.assertEqual((roots, launch, mode), (["api"], ["api"], "before"))
        # What it needs, if on; docs is not started.
        self.assertEqual(on, {"api", "db", "cache", "seed"})
        self.assertEqual(self.select("mail")[3], {"mail"})

    def test_nobody(self):
        with self.assertRaisesRegex(Error, r"no such process: a, b \(there are: api,"):
            self.select("a", "api", "b")
        with self.assertRaisesRegex(Error, "No 'processes' option"):
            devenv_stack.select([TASKS[1]], [])

    def test_no_process_settings(self):
        tasks = [{"name": P + "bare", "process": None}]
        self.assertEqual(devenv_stack.select(tasks, [])[1], ["bare"])
        devenv_stack.select(tasks, ["bare"])
        self.assertEqual(tasks[0]["process"], {"start": {"enable": True}})


class ScopeTest(unittest.TestCase):
    SCOPE: ClassVar[dict[str, Any]] = {
        "name": "stub",
        "description": "",
        "properties": {"MemoryHigh": "60%"},
    }

    def scoped(self, *, installed, manager):
        done = subprocess.CompletedProcess([], 0 if manager else 1)
        with (
            mock.patch("shutil.which", return_value="/x" if installed else None),
            mock.patch("subprocess.run", return_value=done),
        ):
            return devenv_stack._scoped(self.SCOPE, ["devenv", "x"])

    def test_scope(self):
        argv = self.scoped(installed=True, manager=True)
        self.assertEqual(argv[:3], ["systemd-run", "--user", "--scope"])
        self.assertIn(f"--unit=stub-{os.getpid()}", argv)
        self.assertIn("--description=stub", argv)
        self.assertEqual(argv[-5:], ["-p", "MemoryHigh=60%", "--", "devenv", "x"])

    def test_no_user_manager(self):
        plain = ["devenv", "x"]
        self.assertEqual(self.scoped(installed=False, manager=True), plain)
        self.assertEqual(self.scoped(installed=True, manager=False), plain)
        self.assertEqual(devenv_stack._scoped({}, plain), plain)


class CommandLineTest(unittest.TestCase):
    def test_detached(self):
        for flag in ("-d", "-D", "--detach", "--detached"):
            args = devenv_stack._parser().parse_args(["up", flag, "web"])
            self.assertEqual((args.detach, args.names), (True, ["web"]), flag)
        self.assertFalse(devenv_stack._parser().parse_args(["up"]).detach)

    def test_tui(self):
        with mock.patch.object(devenv_stack, "say") as say:
            for flag in ("-t=false", "--tui=0", "-t", "--tui"):
                kept = devenv_stack._without_tui(["up", flag, "-d", "web"])
                self.assertEqual(kept, ["up", "-d", "web"], flag)
            self.assertEqual(say.call_count, 4)
            say.reset_mock()
            for argv in (["up", "web"], ["processes", "logs", "-t"]):
                self.assertEqual(devenv_stack._without_tui(argv), argv)
            say.assert_not_called()

    def test_refused(self):
        for argv in (["up", "-x"], ["up", "--det"], ["processes"], ["nonsense"]):
            with (
                self.subTest(argv),
                open(os.devnull, "w") as null,
                mock.patch("sys.stderr", null),
                self.assertRaises(SystemExit) as caught,
            ):
                devenv_stack._parser().parse_args(argv)
            self.assertEqual(caught.exception.code, 2)


class TailTest(unittest.TestCase):
    def test_missing(self):
        self.assertEqual(devenv_stack._tail(Path("/nowhere/log")), "")


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0], "-v"])

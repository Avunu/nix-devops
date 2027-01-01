"""python/dev_data.py against python/dev_data_server.py, with a stub identity
provider, and a real rclone and age.

Usage: test_dev_data.py PYTHON_DIR
"""

import base64
import contextlib
import hashlib
import http.client
import http.cookiejar
import http.server
import json
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar
from unittest import mock

sys.path.insert(0, sys.argv.pop(1))

import dev_data
import dev_data_server as server_module

DATA = b"PGDMP" + bytes(range(256)) * 4000
STAMP = "20261230-072416"


def serve(server) -> None:
    threading.Thread(target=server.serve_forever, daemon=True).start()


class Provider(http.server.BaseHTTPRequestHandler):
    """An OpenID provider, for one user at a time: `claims` is laid over the ID
    token, and `discovery` over what it says of itself."""

    claims: ClassVar[dict] = {}
    discovery: ClassVar[dict] = {}
    codes: ClassVar[dict] = {}
    base = ""
    scope = ""

    def do_GET(self):
        if self.path == "/.well-known/openid-configuration":
            self.answer(
                {
                    "issuer": Provider.base + "/",
                    "authorization_endpoint": Provider.base + "/authorize",
                    "token_endpoint": Provider.base + "/token",
                    **Provider.discovery,
                }
            )
            return
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
        Provider.codes["c1"] = q
        Provider.scope = q["scope"]
        self.send_response(302)
        self.send_header(
            "Location",
            q["redirect_uri"]
            + "?"
            + urllib.parse.urlencode({"code": "c1", "state": q["state"]}),
        )
        self.end_headers()

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        form = dict(urllib.parse.parse_qsl(body))
        asked = Provider.codes.pop(form["code"])
        basic = base64.b64decode(self.headers["Authorization"].split()[1]).decode()
        assert basic == "dev-data:s3cret%2F", basic
        assert server_module.s256(form["code_verifier"]) == asked["code_challenge"]
        claims = {
            "iss": Provider.base + "/",
            "aud": "dev-data",
            "sub": "u1",
            "exp": time.time() + 60,
            "nonce": asked["nonce"],
            "preferred_username": "zoe",
            "groups": ["dev-shop"],
            **Provider.claims,
        }
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
        self.answer({"id_token": f"e30.{payload.decode()}.sig"})

    def answer(self, value):
        answer = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    def log_message(self, *_args):
        pass


class Loopback(http.cookiejar.DefaultCookiePolicy):
    """Browsers take a Secure cookie from http://127.0.0.1; urllib does not."""

    def return_ok_secure(self, _cookie, _request):
        return True


def browse(url):
    """A browser: it follows redirects and keeps cookies. It returns only when
    the command has answered the last one."""
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar(Loopback()))
    )
    try:
        opener.open(url, timeout=10).read()
    except urllib.error.URLError:
        pass


class Clock:
    """The time module, with its sleep replaced. dev_data is given this in place
    of `time`, not time.sleep itself: a subprocess polls with time.sleep from its
    own thread, and a patch of that would count those polls as waits."""

    def __init__(self, sleep):
        self.sleep = sleep

    def __getattr__(self, name):
        return getattr(time, name)


@contextlib.contextmanager
def quick_waits():
    """dev_data's own waits return at once, and each one is counted."""
    sleep = mock.MagicMock(name="sleep")
    with mock.patch.object(dev_data, "time", Clock(sleep)):
        yield sleep


def stamp(**ago):
    return f"{datetime.now(UTC) - timedelta(**ago):%Y%m%d-%H%M%S}"


class Maker(socketserver.ThreadingUnixStreamServer):
    """What the service asks for a copy. `make` gets the project and answers."""

    daemon_threads = True

    def __init__(self, path, make):
        self.asked = []

        class Asked(socketserver.StreamRequestHandler):
            def handle(self):
                project = self.rfile.readline().decode().strip()
                self.server.asked.append(project)
                said = make(project)
                if said is not None:
                    self.wfile.write(json.dumps(said).encode() + b"\n")

        super().__init__(str(path), Asked)


class DevDataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        root = cls.root = Path(cls.tmp.name)
        subprocess.run(
            ["age-keygen", "-pq", "-o", root / "identity"],
            check=True,
            capture_output=True,
        )
        cls.recipient = subprocess.run(
            ["age-keygen", "-y", root / "identity"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        (root / "secret").write_text("s3cret/\n")
        cls.put("shop", STAMP, DATA)
        cls.put("shop", "20261229-072416", b"older")
        cls.put("bank", STAMP, b"not yours")
        (root / "store/shop/README").write_text("not a copy")

        provider = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        serve(provider)
        cls.addClassCleanup(provider.server_close)
        cls.addClassCleanup(provider.shutdown)
        Provider.base = f"http://127.0.0.1:{provider.server_address[1]}"
        config = {
            "listen_port": 0,
            "url": "http://unset",
            "issuer": Provider.base + "/",
            "client_id": "dev-data",
            "client_secret_file": str(root / "secret"),
            "identity_file": str(root / "identity"),
            "source": str(root / "store"),
            "s3": None,
            "rclone": "rclone",
            "age": "age",
            "projects": {
                "shop": {"groups": ["dev-shop", "dev-shop-external"]},
                "bank": {"groups": ["dev-bank"]},
                "empty": {"groups": ["dev-shop"]},
                "live": {"groups": ["dev-shop"]},
            },
        }
        cls.events = []
        server_module.log = lambda event, **f: cls.events.append((event, f))
        cls.service = server_module.Service(config)
        web = server_module.Server(cls.service)
        cls.url = f"http://127.0.0.1:{web.server_address[1]}"
        cls.service.redirect_uri = cls.url + "/callback"
        serve(web)
        cls.addClassCleanup(web.server_close)
        cls.addClassCleanup(web.shutdown)

    @classmethod
    def put(cls, project, stamp, data, *, claimed=None):
        folder = cls.root / "store" / project
        folder.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(claimed or data).hexdigest()
        name = f"{stamp}.{len(claimed or data)}.{digest}.dump.age"
        subprocess.run(
            ["age", "-r", cls.recipient, "-o", folder / name], input=data, check=True
        )
        return folder / name

    def setUp(self):
        Provider.claims = {}
        Provider.discovery = {}
        self.events.clear()
        out = tempfile.TemporaryDirectory()
        self.addCleanup(out.cleanup)
        self.dest = Path(out.name)

    def maker(self, make, **config):
        """The service with something that makes copies, for this test. They
        are the project "live"'s, which has none before or after."""
        self.addCleanup(shutil.rmtree, self.root / "store/live", ignore_errors=True)
        out = tempfile.TemporaryDirectory()
        self.addCleanup(out.cleanup)
        maker = Maker(Path(out.name) / "make.sock", make)
        serve(maker)
        self.addCleanup(maker.server_close)
        self.addCleanup(maker.shutdown)
        patched = mock.patch.dict(
            self.service.config, make=maker.server_address, **config
        )
        patched.start()
        self.addCleanup(patched.stop)
        self.addCleanup(self.jobs_end)
        return maker

    def jobs_end(self):
        for job in self.service._jobs.values():
            self.assertTrue(job.done.wait(20))
        self.service._jobs.clear()

    def made(self, project, data, **ago):
        name = stamp(**ago)
        self.put(project, name, data)
        return name

    def sign_in(self, project="shop", **kw):
        return dev_data.sign_in(self.url, project, browser=browse, timeout=20, **kw)

    def status(self, path, *, token=None, body=None, headers=()):
        request = urllib.request.Request(
            self.url + path,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                **({"Authorization": f"Bearer {token}"} if token else {}),
                **dict(headers),
            },
        )
        try:
            with dev_data._opener.open(request, timeout=10) as got:
                return got.status
        except urllib.error.HTTPError as exc:
            exc.close()
            return exc.code

    def test_pull(self):
        with self.sign_in() as session:
            copies = session.copies()
            self.assertEqual([c.name for c in copies], [STAMP, "20261229-072416"])
            path = session.fetch(dev_data.pick(copies), self.dest)
            self.assertEqual(path.read_bytes(), DATA)
            self.assertEqual(path.name, f"{STAMP}.dump")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            said = []
            session.fetch(copies[0], self.dest, say=said.append)
            self.assertIn("cached", said[0])
            older = dev_data.pick(copies, "2026-12-29")
            self.assertEqual(session.fetch(older, self.dest).read_bytes(), b"older")
        self.assertIn(
            (
                "download",
                {"project": "shop", "user": "zoe", "copy": STAMP, "whole": True},
            ),
            self.events,
        )
        # Signed out with the block.
        self.assertEqual(self.status("/v1/copies", token=session.token), 401)

    def test_only_the_projects_own_groups(self):
        with self.assertRaisesRegex(dev_data.DevDataError, "none of the groups"):
            self.sign_in("bank")
        with self.assertRaisesRegex(dev_data.DevDataError, "none of the groups"):
            self.sign_in("no-such-project")
        for groups in ([], None, "dev-shop", ["dev-shop-old", "Dev-Shop"]):
            with self.subTest(groups=groups):
                Provider.claims = {"groups": groups}
                with self.assertRaisesRegex(
                    dev_data.DevDataError, "none of the groups"
                ):
                    self.sign_in()
        Provider.claims = {"groups": ["other", "dev-shop-external"]}
        with self.sign_in() as session:
            self.assertEqual(len(session.copies()), 2)

    def test_no_copy_yet(self):
        with self.sign_in("empty") as session:
            self.assertEqual(session.copies(), [])
            with self.assertRaisesRegex(dev_data.DevDataError, "no copy yet"):
                dev_data.pick(session.copies())

    def test_a_copy_of_now_is_made_once_for_everyone(self):
        go = threading.Event()

        def make(project):
            go.wait(10)
            return {"name": self.made(project, b"as it is now")}

        maker = self.maker(make)
        self.made("live", b"an hour old", hours=1)
        with (
            mock.patch.object(server_module, "WAIT_SECONDS", 0.05),
            self.sign_in("live") as one,
            self.sign_in("live") as two,
        ):
            got = []
            said = []
            asking = [
                threading.Thread(
                    target=lambda s=s: got.append(s.current(say=said.append))
                )
                for s in (one, two)
            ]
            for thread in asking:
                thread.start()
            time.sleep(0.4)
            self.assertEqual(got, [])
            go.set()
            for thread in asking:
                thread.join(10)
            self.assertEqual(len(got), 2)
            self.assertEqual(got[0], got[1])
            self.assertEqual(maker.asked, ["live"])
            self.assertEqual(
                said, ["making  a sanitized copy of production as it is now"] * 2
            )
            self.assertEqual(one.fetch(got[0], self.dest).read_bytes(), b"as it is now")
            # Minutes later it is still of now, and nothing is made or said.
            self.assertEqual(two.current(say=said.append), got[0])
            self.assertEqual(maker.asked, ["live"])
            self.assertEqual(len(said), 2)
        self.assertIn(
            ("making", {"project": "live", "user": "zoe"}),
            self.events,
        )

    def test_how_old_a_copy_of_now_may_be(self):
        maker = self.maker(lambda p: {"name": self.made(p, b"new")})
        recent = self.made("live", b"recent", minutes=14)
        with self.sign_in("live") as session:
            self.assertEqual(session.current().name, recent)
            self.assertEqual(maker.asked, [])
            self.service.config["reuse_seconds"] = 60
            self.assertNotEqual(session.current().name, recent)
            self.assertEqual(maker.asked, ["live"])

    def test_one_that_took_long_to_make_is_of_now_when_it_is_done(self):
        maker = self.maker(lambda p: {"name": self.made(p, b"slow", hours=1)})
        with self.sign_in("live") as session:
            first = session.current()
            self.assertEqual(session.current(), first)
        self.assertEqual(maker.asked, ["live"])

    def test_one_that_cannot_be_made(self):
        answers = [{"error": "sanitizing it failed"}, None, {"name": STAMP}, {}]
        maker = self.maker(lambda _p: answers.pop(0))
        kept = self.made("live", b"from before", hours=2)
        with self.sign_in("live") as session:
            with self.assertRaisesRegex(dev_data.DevDataError, "sanitizing it failed"):
                session.current()
            # No answer, a copy that is not there, and nonsense. Asked anew each time.
            for _ in range(3):
                with self.assertRaisesRegex(dev_data.DevDataError, "could not be made"):
                    session.current()
            self.assertEqual(len(maker.asked), 4)
            self.assertEqual([c.name for c in session.copies()], [kept])
            self.service.config["make"] = "/nowhere"
            with self.assertRaisesRegex(dev_data.DevDataError, "could not be made"):
                session.current()
        failed = [f for event, f in self.events if event == "making failed"]
        self.assertEqual(failed[0]["error"], "sanitizing it failed")
        self.assertEqual(len(failed), 5)

    def test_one_that_does_not_even_start(self):
        maker = self.maker(lambda p: {"name": self.made(p, b"next time")})
        with (
            mock.patch.object(
                server_module.threading.Thread, "start", side_effect=RuntimeError
            ),
            self.assertRaises(RuntimeError),
        ):
            self.service.current("live", "zoe")
        # Nobody is left waiting for it.
        with self.sign_in("live") as session:
            self.assertEqual(session.current().suffix, "dump")
        self.assertEqual(maker.asked, ["live"])

    def test_an_exception_is_for_the_log(self):
        self.maker(lambda _p: None)
        self.service.config["make"] = "/nowhere/make.sock"
        with (
            self.sign_in("live") as session,
            self.assertRaisesRegex(dev_data.DevDataError, "could not be made") as told,
        ):
            session.current()
        self.assertNotIn("No such file", str(told.exception))
        (failed,) = [f for event, f in self.events if event == "making failed"]
        self.assertIn("No such file", failed["error"])

    def test_where_nothing_makes_them_the_newest_is_given(self):
        with self.sign_in() as session:
            self.assertEqual(session.current().name, STAMP)
        with (
            self.sign_in("empty") as session,
            self.assertRaisesRegex(dev_data.DevDataError, "no copy yet"),
        ):
            session.current()

    def test_a_token_lasts_while_it_waits(self):
        def make(project):
            time.sleep(1.5)
            return {"name": self.made(project, b"at last")}

        self.maker(make)
        with (
            mock.patch.object(server_module, "WAIT_SECONDS", 0.1),
            mock.patch.object(self.service.tokens, "seconds", 0.8),
            self.sign_in("live") as session,
        ):
            copy = session.current()
            self.assertEqual(session.fetch(copy, self.dest).read_bytes(), b"at last")
            time.sleep(1)
            self.assertEqual(self.status("/v1/copies", token=session.token), 401)

    def test_only_the_wait_for_one_copy_keeps_a_token(self):
        # The groups are read at sign-in: whoever has left them must not stay by asking.
        go = threading.Event()
        self.maker(lambda _p: go.wait(10) and {"error": "x"})
        self.addCleanup(go.set)
        with (
            mock.patch.object(server_module, "WAIT_SECONDS", 0.05),
            mock.patch.object(self.service.tokens, "renew") as renew,
            self.sign_in("live") as mine,
            self.sign_in("shop") as other,
        ):

            def ask(job, token, status):
                self.assertEqual(self.status(f"/v1/jobs/{job}", token=token), status)
                return renew.call_count

            job = self.service.current("live", "zoe")["job"]
            self.assertEqual(ask("x" * 22, mine.token, 404), 0)
            self.assertEqual(ask(job, other.token, 404), 0)
            self.assertEqual(ask(job, mine.token, 200), 1)
            self.assertEqual(ask(job, mine.token, 200), 2)
            go.set()
            self.assertTrue(self.service._jobs[job].done.wait(10))
            self.assertEqual(ask(job, mine.token, 502), 2)
            # Nor the next one, which could fail in its turn, and so on.
            go.clear()
            again = self.service.current("live", "zoe")["job"]
            self.assertNotEqual(again, job)
            self.assertEqual(ask(again, mine.token, 200), 2)

    def test_a_job_is_its_projects_own(self):
        go = threading.Event()
        self.maker(lambda _p: go.wait(10) and {"error": "x"})
        self.addCleanup(go.set)
        with self.sign_in("live") as mine, self.sign_in("shop") as other:
            job = self.service.current("live", "zoe")["job"]
            with mock.patch.object(server_module, "WAIT_SECONDS", 0.05):
                self.assertEqual(self.status(f"/v1/jobs/{job}", token=mine.token), 200)
                for path, token in (
                    (job, other.token),
                    ("x" * 22, mine.token),
                    ("", mine.token),
                ):
                    self.assertEqual(self.status(f"/v1/jobs/{path}", token=token), 404)
                self.assertEqual(self.status(f"/v1/jobs/{job}"), 401)
        self.assertEqual(self.status("/v1/copies", body={}), 401)

    def test_a_wait_outlasts_the_network(self):
        real = dev_data._request
        self.maker(lambda p: {"name": self.made(p, b"through")})
        for where, failures, ends in (
            ("/v1/jobs/", dev_data.PATIENCE - 1, True),
            ("/v1/jobs/", 99, False),
            ("/v1/copies", dev_data.PATIENCE - 1, True),
            ("/v1/copies", 99, False),
        ):
            left = [failures]

            def flaky(url, left=left, where=where, **kw):
                if where in url and left[0]:
                    left[0] -= 1
                    raise dev_data.Unreachable("cannot reach the dev-data service")
                return real(url, **kw)

            with (
                self.subTest(where=where, failures=failures),
                self.sign_in("live") as session,
                mock.patch.object(dev_data, "_request", flaky),
                quick_waits(),
            ):
                self.service.config["reuse_seconds"] = 0
                if ends:
                    self.assertEqual(session.current().suffix, "dump")
                else:
                    with self.assertRaises(dev_data.Unreachable):
                        session.current()

    def test_an_answer_cut_short(self):
        real = dev_data._request
        self.maker(lambda p: {"name": self.made(p, b"whole")})
        cut = mock.MagicMock()
        cut.__enter__.return_value.read.side_effect = [
            http.client.IncompleteRead(b'{"jo'),
            ConnectionResetError("reset by peer"),
            b'{"jo',
        ]
        left = ["/jobs/"] * 3

        def flaky(url, **kw):
            if left and left[0] in url:
                left.pop()
                return cut
            return real(url, **kw)

        with (
            self.sign_in("live") as session,
            mock.patch.object(dev_data, "_request", flaky),
            quick_waits() as slept,
        ):
            self.assertEqual(session.current().suffix, "dump")
            self.assertEqual(slept.call_count, 3)
            left[:] = ["/v1/copies"]
            cut.__enter__.return_value.read.side_effect = [b"{}"]
            with self.assertRaisesRegex(dev_data.DevDataError, "with no copy"):
                session.current()
            left[:] = ["/v1/copies"]
            cut.__enter__.return_value.read.side_effect = ConnectionResetError("reset")
            with self.assertRaisesRegex(dev_data.DevDataError, "did not arrive whole"):
                session.copies()

    def test_a_token_for_someone_else(self):
        for claims in (
            {"aud": "grafana"},
            {"aud": ["dev-data", "grafana"]},
            {"iss": "https://elsewhere/"},
            {"nonce": "x"},
            {"exp": time.time() - 3600},
        ):
            with self.subTest(claims=claims):
                Provider.claims = claims
                with self.assertRaisesRegex(
                    dev_data.DevDataError, "did not sign you in"
                ):
                    self.sign_in()

    def test_a_code_works_once_and_with_its_verifier(self):
        held = {
            "project": "shop",
            "user": "zoe",
            "challenge": server_module.s256("v" * 43),
        }
        code = self.service.codes.add(held)
        self.assertEqual(
            self.status("/token", body={"code": code, "verifier": "w" * 43}), 400
        )
        self.assertEqual(
            self.status("/token", body={"code": code, "verifier": "v" * 43}), 400
        )
        code = self.service.codes.add(held)
        self.assertEqual(
            self.status("/token", body={"code": code, "verifier": "v" * 43}), 200
        )
        self.assertEqual(
            self.status("/token", body={"code": code, "verifier": "v" * 43}), 400
        )
        for body in ({}, {"code": 1, "verifier": 2}, [], "x"):
            self.assertEqual(self.status("/token", body=body), 400)

    def test_the_callback_belongs_to_the_browser_that_began(self):
        where, cookie = self.service.begin(
            {
                "project": "shop",
                "port": "5000",
                "challenge": "c" * 43,
                "state": "s" * 32,
            }
        )
        self.assertIn("code_challenge_method=S256", where)
        state = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(where).query))[
            "state"
        ]
        path = f"/callback?error=x&state={state}"
        ask = lambda value: self.status(
            path, headers={"Cookie": f"{server_module.COOKIE}={value}"}
        )
        self.assertEqual(self.status(path), 400)
        body, _, mac = cookie.partition(".")
        forged = base64.urlsafe_b64encode(
            base64.urlsafe_b64decode(body).replace(b"5000", b"6000")
        ).decode()
        for bad in ("other", ".", body, f"{body}.", f"{forged}.{mac}", f"{body}.x"):
            with self.subTest(bad=bad):
                self.assertEqual(ask(bad), 400)
        # Another sign-in's cookie, though good, is not this one's.
        _, another = self.service.begin(
            {
                "project": "shop",
                "port": "5000",
                "challenge": "c" * 43,
                "state": "s" * 32,
            }
        )
        self.assertEqual(ask(another), 400)
        self.assertEqual(ask(cookie), 302)
        late = self.service._unseal(cookie) | {"until": time.monotonic() - 1}
        self.assertEqual(ask(self.service._seal(late)), 400)

    def test_beginning_many_ends_nobodys_sign_in(self):
        def go(url):
            # Begun, then a crowd, then finished.
            real = self.service.finish

            def finish(query, cookie):
                for _ in range(1200):
                    self.service.begin(
                        {
                            "project": "shop",
                            "port": "5000",
                            "challenge": "c" * 43,
                            "state": "s" * 32,
                        }
                    )
                return real(query, cookie)

            self.service.finish = finish
            self.addCleanup(setattr, self.service, "finish", real)
            browse(url)

        with dev_data.sign_in(self.url, "shop", browser=go, timeout=20) as session:
            self.assertEqual(len(session.copies()), 2)

    def test_the_provider_is_found_by_its_issuer(self):
        self.addCleanup(setattr, self.service, "_endpoints", None)
        ask = lambda: self.status(
            "/login?"
            + urllib.parse.urlencode(
                {
                    "project": "shop",
                    "port": "5000",
                    "challenge": "c" * 43,
                    "state": "s" * 32,
                }
            )
        )
        for said in (
            {"issuer": "https://elsewhere/"},
            {"token_endpoint": "ftp://elsewhere/token"},
            {"token_endpoint": None},
        ):
            with self.subTest(said=said):
                self.service._endpoints = None
                Provider.discovery = said
                self.assertEqual(ask(), 502)
        # Not remembered: the next one asks again.
        Provider.discovery = {}
        self.assertEqual(ask(), 302)

    def test_another_providers_claim_and_scopes(self):
        self.addCleanup(self.service.config.pop, "groups_claim", None)
        self.addCleanup(self.service.config.pop, "scopes", None)
        self.service.config["groups_claim"] = "https://example.com/roles"
        self.service.config["scopes"] = ["openid", "roles"]
        with self.assertRaisesRegex(dev_data.DevDataError, "none of the groups"):
            self.sign_in()
        Provider.claims = {"groups": [], "https://example.com/roles": ["dev-shop"]}
        with self.sign_in() as session:
            self.assertEqual(len(session.copies()), 2)
        self.assertEqual(Provider.scope, "openid roles")

    def test_a_head_request_is_not_a_download(self):
        with self.sign_in() as session:
            request = urllib.request.Request(
                f"{self.url}/v1/copies/{STAMP}",
                method="HEAD",
                headers={"Authorization": f"Bearer {session.token}"},
            )
            with dev_data._opener.open(request, timeout=10) as got:
                self.assertEqual(got.headers["Content-Length"], str(len(DATA)))
        self.assertNotIn("download", [event for event, _ in self.events])

    def test_a_listing_that_hangs(self):
        slow = self.root / "slow"
        slow.write_text("#!/bin/sh\nexec sleep 30\n")
        slow.chmod(0o755)
        with self.sign_in() as session:
            self.addCleanup(
                self.service.config.update, rclone=self.service.config["rclone"]
            )
            self.service.config["rclone"] = str(slow)
            self.addCleanup(
                setattr,
                server_module,
                "LISTING_SECONDS",
                server_module.LISTING_SECONDS,
            )
            server_module.LISTING_SECONDS = 0.2
            with self.assertRaisesRegex(dev_data.DevDataError, "cannot be listed"):
                session.copies()

    def test_a_folder_that_cannot_be_written(self):
        blocked = self.dest / "file"
        blocked.write_text("")
        with self.sign_in() as session:
            copy = dev_data.pick(session.copies())
            with self.assertRaisesRegex(dev_data.DevDataError, "cannot keep the copy"):
                session.fetch(copy, blocked)

    def test_login_takes_only_what_the_command_sends(self):
        good = {
            "project": "shop",
            "port": "5000",
            "challenge": "c" * 43,
            "state": "s" * 32,
        }
        ask = lambda **kw: self.status(
            "/login?" + urllib.parse.urlencode({**good, **kw})
        )
        self.assertEqual(ask(), 302)
        for bad in (
            {"port": "80"},
            {"port": "70000"},
            {"port": "5000@evil.example"},
            {"challenge": "short"},
            {"state": "a b"},
            {"project": "../shop"},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(ask(**bad), 400)

    def test_nothing_without_a_token(self):
        for path in ("/v1/copies", f"/v1/copies/{STAMP}"):
            self.assertEqual(self.status(path), 401)
            self.assertEqual(self.status(path, token="x" * 43), 401)
        with self.sign_in() as session:
            for name in ("..", "20200101-000000", "%2e%2e%2fbank"):
                self.assertEqual(
                    self.status(f"/v1/copies/{name}", token=session.token), 404
                )

    def test_an_expired_token(self):
        short = server_module.Expiring(0.01)
        token = short.add({})
        time.sleep(0.05)
        self.assertIsNone(short.get(token))
        few = server_module.Expiring(60, most=2)
        first = few.add({"n": 1})
        few.add({"n": 2})
        few.add({"n": 3})
        self.assertIsNone(few.get(first))

    def test_a_damaged_copy_is_not_kept(self):
        for stamp, claimed in (
            ("20261231-000001", b"longer than what is there"),
            ("20261231-000002", b"WRONG"),
        ):
            path = self.put("shop", stamp, b"right", claimed=claimed)
            self.addCleanup(path.unlink)
            with self.subTest(stamp), self.sign_in() as session:
                copy = dev_data.pick(session.copies(), stamp)
                with self.assertRaises(dev_data.DevDataError):
                    session.fetch(copy, self.dest)
                self.assertEqual([p for p in self.dest.rglob("*") if p.is_file()], [])

    def test_the_client_refuses(self):
        for url in ("http://data.example.com", "ftp://x", "data.example.com"):
            with self.assertRaisesRegex(dev_data.DevDataError, "https"):
                dev_data.sign_in(url, "shop", browser=browse)
        with self.assertRaisesRegex(dev_data.DevDataError, "nobody signed in"):
            dev_data.sign_in(self.url, "shop", browser=lambda _u: None, timeout=0.2)
        session = dev_data.Session(self.url, "shop", "t")
        for name, suffix in (("../../x", "dump"), (STAMP, "../x")):
            with self.assertRaisesRegex(dev_data.DevDataError, "cannot store"):
                session.fetch(dev_data.Copy(name, 1, "0" * 64, suffix), self.dest)

    def test_another_page_cannot_end_the_wait(self):
        def nosy(url):
            port = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))[
                "port"
            ]

            def go():
                try:
                    urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/?error=x&state=guess"
                    )
                except urllib.error.HTTPError as exc:
                    exc.close()
                browse(url)

            threading.Thread(target=go, daemon=True).start()

        with dev_data.sign_in(self.url, "shop", browser=nosy, timeout=20) as session:
            self.assertEqual(len(session.copies()), 2)


if __name__ == "__main__":
    unittest.main()

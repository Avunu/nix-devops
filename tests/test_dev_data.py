"""python/dev_data.py against python/dev_data_server.py, with a stub identity
provider, and a real rclone and age.

Usage: test_dev_data.py PYTHON_DIR
"""

import base64
import hashlib
import http.cookiejar
import http.server
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import ClassVar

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

"""Development data: the service that hands out sanitized database copies.

The other half of python/dev_data.py, which has the client's side of the
protocol. Standard library only; rclone reads the bucket and age decrypts.

    GET  /login?project&port&challenge&state   the browser, from the command
    GET  /callback?code&state                  the browser, from the provider
    POST /token {code, verifier}               -> {token, expires_in}
    GET  /v1/copies                            -> {copies: [{name, size, ...}]}
    GET  /v1/copies/<name>                     the copy, decrypted
    POST /v1/sign-out
    GET  /healthz

Who may have a project's copies is `projects.<project>.groups`: a user in any
one of them, by the `groups` claim of the ID token. A token is for one project.
Codes and tokens are in memory, so a restart ends every session, and one
instance runs.

The configuration is a JSON file:

    listen_port, url, issuer, authorize_url, token_url, client_id,
    client_secret_file, identity_file,
    source            an rclone path holding <project>/<object>
    s3                {endpoint, region, access_key_file, secret_key_file}, or
                      null when `source` is a directory
    rclone, age       the binaries
    projects          {<project>: {groups: [...]}}

An object is named for its content, so the listing alone says what a complete
download is:

    <YYYYMMDD-HHMMSS>.<size>.<sha256>.<suffix>.age
"""

import base64
import hashlib
import hmac
import html
import http.server
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

OBJECT = re.compile(
    r"(?P<name>\d{8}-\d{6})\.(?P<size>\d{1,15})\.(?P<sha256>[0-9a-f]{64})"
    r"\.(?P<suffix>[a-z0-9]+(?:\.[a-z0-9]+)*)\.age"
)
_TOKENISH = re.compile(r"[A-Za-z0-9_-]{16,128}")
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_PROJECT = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
SIGN_IN_SECONDS = 600
CODE_SECONDS = 60
TOKEN_SECONDS = 900
DOWNLOADS = 4
COOKIE = "__Host-dev-data"
_CHUNK = 1 << 18


def log(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, **fields}), flush=True)


def s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


class Refused(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class Expiring:
    """Secrets that are looked up by hash, end by themselves, and are few."""

    def __init__(self, seconds: float, most: int = 1000) -> None:
        self.seconds = seconds
        self.most = most
        self._lock = threading.Lock()
        self._held: dict[bytes, tuple[float, dict]] = {}

    @staticmethod
    def _key(secret: str) -> bytes:
        return hashlib.sha256(secret.encode()).digest()

    def add(self, value: dict) -> str:
        secret = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self._lock:
            self._held = {k: v for k, v in self._held.items() if v[0] > now}
            while len(self._held) >= self.most:
                self._held.pop(next(iter(self._held)))
            self._held[self._key(secret)] = (now + self.seconds, value)
        return secret

    def get(self, secret: str, *, take: bool = False) -> dict | None:
        with self._lock:
            held = self._held.get(self._key(secret))
            if held and take:
                del self._held[self._key(secret)]
        return held[1] if held and held[0] > time.monotonic() else None


class Service:
    def __init__(self, config: dict) -> None:
        self.config = config
        self.projects: dict[str, dict] = config["projects"]
        self.client_secret = Path(config["client_secret_file"]).read_text().strip()
        self.redirect_uri = config["url"].rstrip("/") + "/callback"
        self.pending = Expiring(SIGN_IN_SECONDS)
        self.codes = Expiring(CODE_SECONDS)
        self.tokens = Expiring(TOKEN_SECONDS)
        self.downloads = threading.BoundedSemaphore(DOWNLOADS)
        self.rclone_env = dict(os.environ)
        if s3 := config.get("s3"):
            self.rclone_env |= {
                "RCLONE_CONFIG": "/dev/null",
                "RCLONE_CONFIG_DEVDATA_TYPE": "s3",
                "RCLONE_CONFIG_DEVDATA_PROVIDER": "Other",
                "RCLONE_CONFIG_DEVDATA_NO_CHECK_BUCKET": "true",
                "RCLONE_CONFIG_DEVDATA_ENDPOINT": s3["endpoint"],
                "RCLONE_CONFIG_DEVDATA_REGION": s3["region"],
                "RCLONE_CONFIG_DEVDATA_ACCESS_KEY_ID": Path(s3["access_key_file"])
                .read_text()
                .strip(),
                "RCLONE_CONFIG_DEVDATA_SECRET_ACCESS_KEY": Path(s3["secret_key_file"])
                .read_text()
                .strip(),
            }

    # ── sign-in ──────────────────────────────────────────────────────────
    def begin(self, query: dict[str, str]) -> tuple[str, str]:
        """(where to send the browser, its cookie)."""
        port = query.get("port", "")
        if not (
            _PROJECT.fullmatch(query.get("project", ""))
            and _CHALLENGE.fullmatch(query.get("challenge", ""))
            and _TOKENISH.fullmatch(query.get("state", ""))
            and re.fullmatch(r"[1-9]\d{3,4}", port)
            and 1024 <= int(port) <= 65535
        ):
            raise Refused(400, "This address is made by the command, not by hand.")
        sign_in = {
            "project": query["project"],
            "port": int(port),
            "challenge": query["challenge"],
            "state": query["state"],
            "nonce": secrets.token_urlsafe(24),
            "verifier": secrets.token_urlsafe(48),
        }
        cookie = self.pending.add(sign_in)
        return (
            self.config["authorize_url"]
            + "?"
            + urllib.parse.urlencode(
                {
                    "response_type": "code",
                    "client_id": self.config["client_id"],
                    "redirect_uri": self.redirect_uri,
                    "scope": "openid profile",
                    "state": cookie,
                    "nonce": sign_in["nonce"],
                    "code_challenge": s256(sign_in["verifier"]),
                    "code_challenge_method": "S256",
                }
            ),
            cookie,
        )

    def finish(self, query: dict[str, str], cookie: str) -> str:
        """Where to send the browser: the command's loopback port."""
        state = query.get("state", "")
        # The browser that began is the one that ends: another's callback
        # address does nothing here.
        if not cookie or not hmac.compare_digest(state.encode(), cookie.encode()):
            raise Refused(400, "This sign-in was not started in this browser.")
        sign_in = self.pending.get(state, take=True)
        if sign_in is None:
            raise Refused(400, "This sign-in has ended. Run the command again.")

        def back(**fields: str) -> str:
            return f"http://127.0.0.1:{sign_in['port']}/?" + urllib.parse.urlencode(
                {**fields, "state": sign_in["state"]}
            )

        project = sign_in["project"]
        if not query.get("code"):
            log("sign-in failed", project=project, error=query.get("error", "")[:80])
            return back(error="sign_in_failed")
        try:
            claims = self.exchange(query["code"], sign_in)
        except Exception as exc:  # noqa: BLE001 - whatever went wrong, nobody is signed in
            log("sign-in failed", project=project, error=f"{type(exc).__name__}: {exc}")
            return back(error="sign_in_failed")
        user = str(claims.get("preferred_username") or claims["sub"])
        groups = claims.get("groups")
        allowed = set(self.projects.get(project, {}).get("groups", ()))
        if not isinstance(groups, list) or not allowed & {str(g) for g in groups}:
            log("refused", project=project, user=user)
            return back(error="access_denied")
        log("signed in", project=project, user=user)
        return back(
            code=self.codes.add(
                {"project": project, "user": user, "challenge": sign_in["challenge"]}
            )
        )

    def exchange(self, code: str, sign_in: dict) -> dict:
        """The provider's code for the ID token's claims.

        The token comes straight from the provider over TLS, so its signature
        adds nothing (OpenID Connect Core 3.1.3.7, 6). Its claims are checked.
        """
        basic = ":".join(
            urllib.parse.quote(v, safe="")
            for v in (self.config["client_id"], self.client_secret)
        )
        request = urllib.request.Request(
            self.config["token_url"],
            data=urllib.parse.urlencode(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self.redirect_uri,
                    "code_verifier": sign_in["verifier"],
                }
            ).encode(),
            headers={
                "Authorization": "Basic " + base64.b64encode(basic.encode()).decode(),
                "Accept": "application/json",
                "User-Agent": "nix-devops-dev-data-server/1",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as answer:
            token = json.loads(answer.read(1 << 20))["id_token"]
        payload = token.split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
        audience = claims["aud"]
        if isinstance(audience, str):
            audience = [audience]
        if claims["iss"] != self.config["issuer"]:
            raise ValueError("another issuer")
        if audience != [self.config["client_id"]]:
            raise ValueError("another audience")
        if not hmac.compare_digest(str(claims["nonce"]), sign_in["nonce"]):
            raise ValueError("another nonce")
        if float(claims["exp"]) < time.time() - 60:
            raise ValueError("expired")
        return claims

    def token(self, body: dict) -> dict:
        code, verifier = body.get("code"), body.get("verifier")
        # Taken whether or not the verifier fits: one try.
        held = self.codes.get(code, take=True) if isinstance(code, str) else None
        if (
            held is None
            or not isinstance(verifier, str)
            or not hmac.compare_digest(s256(verifier), held["challenge"])
        ):
            raise Refused(400, "the code is not good, or no longer")
        return {
            "token": self.tokens.add(
                {"project": held["project"], "user": held["user"]}
            ),
            "expires_in": TOKEN_SECONDS,
        }

    # ── the copies ───────────────────────────────────────────────────────
    def _folder(self, project: str) -> str:
        return self.config["source"].rstrip("/") + "/" + project

    def copies(self, project: str) -> dict[str, dict]:
        """name -> {object, name, size, sha256, suffix}"""
        done = subprocess.run(
            [self.config["rclone"], "lsf", "--files-only", self._folder(project)],
            env=self.rclone_env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if done.returncode == 3:  # no such directory: none yet
            return {}
        if done.returncode != 0:
            log("listing failed", project=project, error=done.stderr[-500:])
            raise Refused(502, "the copies cannot be listed just now")
        found = {}
        for line in done.stdout.splitlines():
            if m := OBJECT.fullmatch(line):
                found[m["name"]] = {
                    "object": line,
                    "name": m["name"],
                    "size": int(m["size"]),
                    "sha256": m["sha256"],
                    "suffix": m["suffix"],
                }
        return found

    def send(self, project: str, copy: dict, out) -> bool:
        """The copy in clear, to OUT. False when it did not all come: what was
        sent is then short of its Content-Length, which the client sees."""
        path = f"{self._folder(project)}/{copy['object']}"
        with (
            subprocess.Popen(
                [self.config["rclone"], "cat", path],
                env=self.rclone_env,
                stdout=subprocess.PIPE,
            ) as read,
            subprocess.Popen(
                [self.config["age"], "-d", "-i", self.config["identity_file"]],
                stdin=read.stdout,
                stdout=subprocess.PIPE,
            ) as clear,
        ):
            assert read.stdout and clear.stdout
            read.stdout.close()
            sent = 0
            try:
                while chunk := clear.stdout.read(_CHUNK):
                    sent += len(chunk)
                    if sent > copy["size"]:
                        break
                    out.write(chunk)
            finally:
                # Both, whether they ended or the reader went away.
                clear.stdout.close()
                clear.terminate()
                read.terminate()
        return sent == copy["size"]


class Handler(http.server.BaseHTTPRequestHandler):
    server: "Server"
    protocol_version = "HTTP/1.1"
    server_version = "dev-data"
    sys_version = ""
    timeout = 120

    def answer(
        self,
        status: int,
        body: bytes = b"",
        kind: str = "application/json",
        **headers: str,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self._common()
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _common(self) -> None:
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'")

    def answer_json(self, value: dict) -> None:
        self.answer(200, json.dumps(value).encode())

    def page(self, status: int, text: str) -> None:
        body = (
            '<!doctype html><meta charset="utf-8"><title>Development data</title>'
            f"<h1>Development data</h1><p>{html.escape(text)}</p>"
        )
        self.answer(status, body.encode(), "text/html; charset=utf-8")

    def bearer(self) -> tuple[str, dict]:
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        held = self.server.service.tokens.get(token) if token else None
        if scheme.lower() != "bearer" or held is None:
            raise Refused(401, "sign in again")
        return token, held

    def cookie(self) -> str:
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE:
                return value
        return ""

    def body(self) -> dict:
        length = self.headers.get("Content-Length", "")
        if not length.isdigit() or int(length) > 4096:
            self.close_connection = True
            raise Refused(400, "not a request this takes")
        try:
            value = json.loads(self.rfile.read(int(length)))
        except ValueError:
            value = None
        if not isinstance(value, dict):
            raise Refused(400, "not a request this takes")
        return value

    def route(self, browser: bool, act) -> None:
        try:
            act()
        except Refused as exc:
            if browser:
                self.page(exc.status, str(exc))
            else:
                self.answer(exc.status, json.dumps({"error": str(exc)}).encode())
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    def do_GET(self) -> None:
        url = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(url.query))
        service = self.server.service
        if url.path == "/healthz":
            self.answer(200, b"ok\n", "text/plain")
        elif url.path == "/":
            self.page(200, "Sanitized database copies, for the command line.")
        elif url.path == "/login":

            def begin() -> None:
                where, cookie = service.begin(query)
                # Lax: the provider's redirect back is a cross-site navigation.
                self.answer(
                    302,
                    Location=where,
                    Set_Cookie=f"{COOKIE}={cookie}; Path=/; Max-Age={SIGN_IN_SECONDS}; "
                    "Secure; HttpOnly; SameSite=Lax",
                )

            self.route(True, begin)
        elif url.path == "/callback":
            self.route(
                True,
                lambda: self.answer(
                    302,
                    Location=service.finish(query, self.cookie()),
                    Set_Cookie=f"{COOKIE}=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Lax",
                ),
            )
        elif url.path == "/v1/copies":

            def listing() -> None:
                _, held = self.bearer()
                copies = service.copies(held["project"]).values()
                self.answer_json(
                    {
                        "copies": [
                            {k: v for k, v in c.items() if k != "object"}
                            for c in copies
                        ]
                    }
                )

            self.route(False, listing)
        elif url.path.startswith("/v1/copies/"):
            self.route(False, lambda: self.download(url.path.rsplit("/", 1)[-1]))
        else:
            self.answer(404, b'{"error": "nothing here"}')

    do_HEAD = do_GET

    def download(self, name: str) -> None:
        service = self.server.service
        _, held = self.bearer()
        copy = service.copies(held["project"]).get(name)
        if copy is None:
            raise Refused(404, "there is no such copy")
        if not service.downloads.acquire(blocking=False):
            raise Refused(503, "too many downloads at once; try again in a minute")
        whole = False
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(copy["size"]))
            self._common()
            self.end_headers()
            if self.command != "HEAD":
                whole = service.send(held["project"], copy, self.wfile)
                if not whole:
                    self.close_connection = True
        finally:
            service.downloads.release()
            log(
                "download",
                project=held["project"],
                user=held["user"],
                copy=name,
                whole=whole,
            )

    def do_POST(self) -> None:
        service = self.server.service
        path = urllib.parse.urlsplit(self.path).path
        if path == "/token":
            self.route(False, lambda: self.answer_json(service.token(self.body())))
        elif path == "/v1/sign-out":

            def sign_out() -> None:
                self.body()
                token, _ = self.bearer()
                service.tokens.get(token, take=True)
                self.answer_json({})

            self.route(False, sign_out)
        else:
            self.close_connection = True
            self.answer(404, b'{"error": "nothing here"}')

    def log_message(self, *_args) -> None:
        # The paths carry codes. log() says what matters.
        pass


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, service: Service) -> None:
        self.service = service
        # Loopback: the tunnel's connector is beside it, and nothing else is.
        super().__init__(("127.0.0.1", service.config["listen_port"]), Handler)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: dev-data-server CONFIG.json", file=sys.stderr)
        return 2
    service = Service(json.loads(Path(argv[0]).read_text()))
    log("ready", projects=sorted(service.projects))
    Server(service).serve_forever()
    return 0

"""Development data: download a project's sanitized database copy.

The client of python/dev_data_server.py. Product-independent and standard
library only. A product imports it in-process, on whatever interpreter its own
command line runs on (3.11 and up), or runs it as a command
(`lib.devData.command` builds one).

    with sign_in(url, project, say=print) as session:
        copy = session.current(say=print)          production as it is now
        path = session.fetch(copy, dest_dir)

`current` waits while the copy is made, which can take minutes. The ones made
before are in `session.copies()`, and `pick` finds one by its date.

`sign_in` opens the browser at the service, which sends it on to the identity
provider, and waits on a loopback port for the one-time code that comes back.
The code is useless without the PKCE verifier this process holds. The token it
buys is good for one project and some minutes, and is never written down.
"""

import argparse
import base64
import contextlib
import hashlib
import hmac
import http.client
import http.server
import json
import os
import re
import secrets
import socketserver
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Self

#: Cloudflare's browser check refuses Python's own.
USER_AGENT = "nix-devops-dev-data/1"
SIGN_IN_SECONDS = 300
#: How often in a row the service may be out of reach while a copy is made.
PATIENCE = 6
_CHUNK = 1 << 20


class DevDataError(Exception):
    """A user-facing failure; `details` are further lines."""

    def __init__(self, message: str, *details: str) -> None:
        super().__init__(message)
        self.message = message
        self.details = details


class Unreachable(DevDataError):
    """No answer from the service itself: worth asking again."""


@dataclass(frozen=True)
class Copy:
    """One copy. `name` is when its data is from, YYYYMMDD-HHMMSS (UTC)."""

    name: str
    size: int
    sha256: str
    suffix: str


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The API never redirects, and a bearer token must not follow one."""

    def redirect_request(self, *_args, **_kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _base(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    local = parts.hostname in ("127.0.0.1", "localhost", "::1")
    if parts.scheme != "https" and not (parts.scheme == "http" and local):
        raise DevDataError(
            f"the dev-data service must be an https:// address, not {url!r}"
        )
    return url.rstrip("/")


def _request(url: str, *, token: str | None = None, body: dict | None = None):
    headers = {"User-Agent": USER_AGENT}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    try:
        return _opener.open(
            urllib.request.Request(url, data=data, headers=headers), timeout=60
        )
    except urllib.error.HTTPError as exc:
        with exc:
            text = exc.read(4096).decode(errors="replace")
        try:
            message = str(json.loads(text)["error"])
        except (ValueError, KeyError, TypeError):
            message = f"HTTP {exc.code}"
            if exc.code >= 502:  # what is in front of it says so, not the service
                raise Unreachable(
                    f"cannot reach the dev-data service: {message}"
                ) from None
        raise DevDataError(f"the dev-data service refused: {message}") from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise Unreachable(f"cannot reach the dev-data service: {reason}") from None


def _answer(url: str, **how) -> dict:
    """The JSON it answers with, all of it: a connection can also end half way."""
    try:
        with _request(url, **how) as answer:
            return json.load(answer)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise Unreachable(
            f"the dev-data service's answer did not arrive whole: {exc}"
        ) from None


def _copy(said: dict) -> Copy:
    return Copy(said["name"], int(said["size"]), said["sha256"], said["suffix"])


@dataclass(frozen=True)
class Session:
    url: str
    project: str
    token: str

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc) -> None:
        # Best effort: it ends by itself soon.
        with contextlib.suppress(DevDataError):
            _request(f"{self.url}/v1/sign-out", token=self.token, body={}).close()

    def copies(self) -> list[Copy]:
        found = _answer(f"{self.url}/v1/copies", token=self.token)["copies"]
        return sorted(
            map(_copy, found),
            key=lambda c: c.name,
            reverse=True,
        )

    def current(self, *, say: Callable[[str], None] = lambda _line: None) -> Copy:
        """A copy of production as it is now, which is made for this unless one
        was made minutes ago. It returns when the copy is there."""
        began = told = time.monotonic()
        silent = 0
        said: dict = {}
        while "copy" not in said:
            try:
                if "job" in said:
                    job = urllib.parse.quote(str(said["job"]), safe="")
                    said = _answer(f"{self.url}/v1/jobs/{job}", token=self.token)
                else:
                    # Asked twice, where the answer was lost, it is the same job.
                    said = _answer(f"{self.url}/v1/copies", token=self.token, body={})
                    if "job" in said:
                        say("making  a sanitized copy of production as it is now")
                if "job" not in said and "copy" not in said:
                    raise DevDataError("the dev-data service answered with no copy")
                silent = 0
            except Unreachable:
                # It goes on being made meanwhile.
                silent += 1
                if silent >= PATIENCE:
                    raise
                time.sleep(5)
            if "job" in said and time.monotonic() - told >= 60:
                told = time.monotonic()
                say(f"        still at it, {(told - began) / 60:.0f} min")
        return _copy(said["copy"])

    def fetch(
        self,
        copy: Copy,
        dest: Path,
        *,
        keep: int = 2,
        use_cache: bool = True,
        say: Callable[[str], None] = lambda _line: None,
    ) -> Path:
        """Download COPY into DEST, checked, and keep the newest KEEP there."""
        # Both name a file here, and came from the network.
        if not re.fullmatch(r"\d{8}-\d{6}", copy.name) or not re.fullmatch(
            r"[a-z0-9.]{1,20}", copy.suffix
        ):
            raise DevDataError("the dev-data service named a copy this cannot store")
        folder = Path(dest) / re.sub(
            r"[^A-Za-z0-9._-]", "_", f"dev-data-{self.project}"
        )
        path = folder / f"{copy.name}.{copy.suffix}"
        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            folder.chmod(0o700)
            if use_cache and path.is_file() and _sha256(path) == copy.sha256:
                say(f"cached  {path.name}")
            else:
                say(f"fetch   {path.name} ({copy.size / 1e6:.1f} MB)")
                self._download(copy, path)
            old = sorted(p for p in folder.iterdir() if p != path)
            for stale in old[: max(len(old) - keep + 1, 0)]:
                stale.unlink()
        except OSError as exc:
            raise DevDataError(f"cannot keep the copy in {folder}: {exc}") from None
        return path

    def _download(self, copy: Copy, path: Path) -> None:
        partial = path.with_name(path.name + ".partial")
        partial.unlink(missing_ok=True)
        digest = hashlib.sha256()
        have = 0
        try:
            fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with (
                os.fdopen(fd, "wb") as out,
                _request(f"{self.url}/v1/copies/{copy.name}", token=self.token) as got,
            ):
                while chunk := got.read(_CHUNK):
                    have += len(chunk)
                    if have > copy.size:
                        break
                    digest.update(chunk)
                    out.write(chunk)
            if have != copy.size or digest.hexdigest() != copy.sha256:
                raise DevDataError(
                    f"the download of {copy.name} is not what the service listed "
                    f"({have} of {copy.size} bytes)",
                    "Try again.",
                )
            partial.replace(path)
        except OSError as exc:
            raise DevDataError(f"downloading {copy.name}: {exc}") from None
        finally:
            partial.unlink(missing_ok=True)


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def pick(copies: Sequence[Copy], at: str | None = None) -> Copy:
    """The newest copy, or the newest whose name starts with AT, a date or time
    in digits with any of the usual separators."""
    if not copies:
        raise DevDataError(
            "there is no copy yet", "One is made when you ask for no date or time."
        )
    newest = sorted(copies, key=lambda c: c.name, reverse=True)
    if not at:
        return newest[0]
    digits = re.sub(r"[-_:T Z]", "", at.strip())
    if not re.fullmatch(r"\d{4,14}", digits):
        raise DevDataError(f"{at!r} is not a date or time, such as 2026-12-30")
    for copy in newest:
        if copy.name.replace("-", "").startswith(digits):
            return copy
    raise DevDataError(f"no copy matches {at}", "There are:", *(c.name for c in newest))


_PAGE = """<!doctype html><meta charset="utf-8"><title>{title}</title>
<body style="font:1rem system-ui;margin:4rem auto;max-width:30rem">
<h1 style="font-size:1.3rem">{title}</h1><p>{text}</p>"""


class _Landing(http.server.BaseHTTPRequestHandler):
    """Where the browser brings the code. Anything without our state is ignored,
    so another page cannot end the wait."""

    server: "_Listener"

    def do_GET(self) -> None:
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
        if not hmac.compare_digest(
            query.get("state", "").encode(), self.server.state.encode()
        ):
            self.send_error(404)
            return
        code, error = query.get("code"), query.get("error")
        if code:
            page = ("Signed in", "You can close this tab. The terminal has the rest.")
        else:
            page = ("Not signed in", "The terminal says why. You can close this tab.")
        body = _PAGE.format(title=page[0], text=page[1]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)
        self.server.result = (code, error)

    def log_message(self, *_args) -> None:
        pass


class _Listener(socketserver.TCPServer):
    allow_reuse_address = True

    def __init__(self, port: int, state: str) -> None:
        self.state = state
        self.result: tuple[str | None, str | None] | None = None
        super().__init__(("127.0.0.1", port), _Landing)

    def get_request(self):
        request, address = super().get_request()
        # A connection that says nothing must not hold the wait.
        request.settimeout(5)
        return request, address

    def handle_error(self, _request, _address) -> None:
        pass


_REFUSALS = {
    "access_denied": "your account is in none of the groups that may have this project's data",
    "sign_in_failed": "the identity provider did not sign you in",
}


def sign_in(
    url: str,
    project: str,
    *,
    port: int = 0,
    say: Callable[[str], None] = lambda _line: None,
    browser: Callable[[str], object] = webbrowser.open,
    timeout: float = SIGN_IN_SECONDS,
) -> Session:
    base = _base(url)
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    state = secrets.token_urlsafe(24)
    try:
        listener = _Listener(port, state)
    except OSError as exc:
        raise DevDataError(f"cannot listen on 127.0.0.1:{port}: {exc}") from None
    with listener:
        here = listener.server_address[1]
        address = f"{base}/login?" + urllib.parse.urlencode(
            {"project": project, "port": here, "challenge": challenge, "state": state}
        )
        say("Sign in in your browser. If none opened, go to:")
        say(f"  {address}")
        if os.environ.get("SSH_CONNECTION"):
            say(f"Over SSH, forward the port first: ssh -L {here}:127.0.0.1:{here} ...")

        def show() -> None:
            with contextlib.suppress(Exception):
                browser(address)

        # Beside the wait: a $BROWSER may not return until it is closed.
        threading.Thread(target=show, daemon=True).start()
        deadline = time.monotonic() + timeout
        while listener.result is None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise DevDataError(f"nobody signed in within {timeout:.0f} seconds")
            listener.timeout = left
            listener.handle_request()
        code, error = listener.result
    if not code:
        raise DevDataError(
            _REFUSALS.get(error or "", "the sign-in was refused"),
            f"Project: {project}",
        )
    given = _answer(f"{base}/token", body={"code": code, "verifier": verifier})
    return Session(base, project, str(given["token"]))


def main(
    argv: Sequence[str],
    *,
    label: str,
    prog: str | None = None,
    browser: Callable[[str], object] = webbrowser.open,
) -> int:
    p = argparse.ArgumentParser(
        prog=prog, description="Sanitized copies of a project's database."
    )
    p.add_argument("mode", choices=("list", "fetch"))
    p.add_argument("url", help="the dev-data service")
    p.add_argument("project", help="the project's name there")
    p.add_argument(
        "--at",
        help="an earlier copy, the newest of this date or time, instead of one of now",
    )
    p.add_argument("--dest", type=Path, default=Path("."), help="download directory")
    p.add_argument("--port", type=int, default=0, help="loopback port for the sign-in")
    args = p.parse_args(list(argv))

    def say(line: str) -> None:
        print(line, file=sys.stderr, flush=True)

    try:
        with sign_in(
            args.url, args.project, port=args.port, say=say, browser=browser
        ) as session:
            if args.mode == "list":
                for copy in session.copies():
                    print(f"{copy.name}\t{copy.size}")
                return 0
            if args.at:
                copy = pick(session.copies(), args.at)
            else:
                copy = session.current(say=say)
            print(session.fetch(copy, args.dest, say=say))
    except DevDataError as exc:
        print(f"{label}: {exc.message}", *exc.details, sep="\n  ", file=sys.stderr)
        return 1
    return 0

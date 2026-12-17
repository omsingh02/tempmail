"""HTTP API client and XDG state/token helpers."""

from __future__ import annotations

import getpass
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

LOCAL_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


MAX_RAW = 1 << 20  # bytes of a message we read; codes and links live at the top


class UpstreamError(Exception):
    """Error surfaced from upstream API calls or local configuration."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def die(msg: str, code: int = 1) -> None:
    """Print an error message to stderr and exit."""
    print(msg, file=sys.stderr)
    sys.exit(code)


def api_url() -> str:
    """Return the validated base URL from TEMPMAIL_URL or ~/.config/tempmail/url."""
    raw = (os.environ.get("TEMPMAIL_URL") or "").strip()
    if not raw:
        try:
            raw = (config_dir() / "url").read_text(encoding="utf-8").strip()
        except OSError:
            raw = ""
    raw = raw.rstrip("/")
    if not raw:
        raise UpstreamError(400, "no API URL: set TEMPMAIL_URL or run `tempmail login`")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise UpstreamError(400, f"invalid TEMPMAIL_URL: {raw}")
    if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise UpstreamError(400, f"not sending your token over plain http to {parsed.hostname}: use https")
    return raw


def config_dir() -> Path:
    """Return the per-user configuration directory."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "tempmail"


def last_file() -> Path:
    """Return the path storing the most recently created local part."""
    return config_dir() / "last"


def normalize_local(raw: str) -> str | None:
    """Extract and validate a local address part, stripping any @domain suffix."""
    local = urllib.parse.unquote(raw or "").split("@", 1)[0]
    return local if LOCAL_RE.fullmatch(local) else None


def read_token() -> str:
    """Load the API bearer token from env or config without exiting."""
    tok = (os.environ.get("TEMPMAIL_TOKEN") or "").strip()
    if not tok:
        try:
            tok = (config_dir() / "token").read_text(encoding="utf-8").strip()
        except OSError:
            tok = ""
    if not tok:
        raise UpstreamError(401, "no token: set TEMPMAIL_TOKEN or run `tempmail login`")
    return tok


def token() -> str:
    """Load the API bearer token or exit if missing."""
    try:
        return read_token()
    except UpstreamError as e:
        die(e.message)
        raise  # unreachable; keeps type checkers happy


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would resend the bearer token to wherever a redirect points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"redirect to {newurl} refused: set TEMPMAIL_URL to it", headers, fp)


_opener = urllib.request.build_opener(_NoRedirect)


def req(path: str, method: str = "GET", body: dict | None = None, timeout: float = 15):
    """Open an authenticated HTTP request against TEMPMAIL_URL."""
    url = api_url() + path
    headers = {"authorization": "Bearer " + read_token(), "user-agent": "tempmail-cli"}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["content-type"] = "application/json"
    request = urllib.request.Request(url, data=data, method=method, headers=headers)
    return _opener.open(request, timeout=timeout)


def try_fetch_raw(mid: int | str) -> bytes:
    """Fetch raw RFC 5322 message bytes or raise UpstreamError."""
    try:
        with req(f"/v1/messages/{mid}/raw") as r:
            return r.read(MAX_RAW)
    except urllib.error.HTTPError as e:
        msg = "no such message" if e.code == 404 else f"{e.code}: could not fetch message"
        raise UpstreamError(e.code, msg) from e
    except OSError as e:
        raise UpstreamError(502, f"cannot reach upstream: {e}") from e


def try_api(path: str, method: str = "GET", body: dict | None = None):
    """Call a JSON API endpoint or raise UpstreamError."""
    try:
        with req(path, method, body) as r:
            return json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise UpstreamError(401, "token rejected: run `tempmail login`") from e
        detail = e.read().decode(errors="replace")[:200] or e.msg
        raise UpstreamError(e.code, f"{e.code}: {detail}") from e
    except OSError as e:
        raise UpstreamError(502, f"cannot reach upstream: {e}") from e
    except ValueError as e:
        raise UpstreamError(502, "upstream sent invalid JSON") from e


def fetch_raw(mid: int | str) -> bytes:
    """Fetch raw message bytes or exit on error."""
    try:
        return try_fetch_raw(mid)
    except UpstreamError as e:
        die(e.message)
        raise


def api(path: str, method: str = "GET", body: dict | None = None):
    """Call a JSON API endpoint or exit on error."""
    try:
        return try_api(path, method, body)
    except UpstreamError as e:
        die(e.message)


def write_private(name: str, text: str) -> None:
    """Write a file in the config dir readable only by this user."""
    cfg = config_dir()
    cfg.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(cfg / name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def configured() -> bool:
    """True when both the backend URL and the token are available."""
    try:
        api_url()
        read_token()
    except UpstreamError:
        return False
    return True


def login() -> None:
    """Ask for the backend URL and token, prove them against the backend, then keep them."""
    print("backend url: ", end="", file=sys.stderr, flush=True)
    os.environ["TEMPMAIL_URL"] = sys.stdin.readline().strip()
    os.environ["TEMPMAIL_TOKEN"] = getpass.getpass("token: ").strip()
    try_api("/v1/addresses")
    write_private("url", api_url())
    write_private("token", read_token())
    print(f"saved to {config_dir()}", file=sys.stderr)


def remember(local: str) -> None:
    """Persist the most recently created local part for `tempmail wait`."""
    clean_local = normalize_local(local)
    if clean_local:
        write_private("last", clean_local)


def read_last() -> str | None:
    """Return the last remembered valid local part, if any."""
    try:
        val = last_file().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return val if val and LOCAL_RE.fullmatch(val) else None

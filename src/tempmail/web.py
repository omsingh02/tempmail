"""Sandboxed local web UI and JSON proxy server."""

from __future__ import annotations

import concurrent.futures
import contextlib
import http.server
import importlib.resources
import json
import re
import shutil
import subprocess
import sys
import threading
import urllib.parse
import webbrowser
from functools import cache

from .client import UpstreamError, api_url, die, normalize_local, read_last, remember, token, try_api, try_fetch_raw
from .parse import clean, parse
from .sanitize import sanitize_email_html

CACHE_BYTES = 32 << 20  # parsed-mail cache budget
RAW_MAX = 1 << 17  # the Raw tab shows only this much of a message


@cache
def load_static(name: str) -> bytes:
    """Load packaged static asset bytes."""
    return importlib.resources.files("tempmail").joinpath("static", name).read_bytes()


class MailStore:
    """In-memory byte-bounded cache of parsed messages backed by a worker pool."""

    def __init__(self, max_bytes: int = CACHE_BYTES) -> None:
        self._lock = threading.Lock()
        self._cache: dict[int, tuple[dict, int]] = {}
        self._bytes = 0
        self._max_bytes = max_bytes
        self._pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)

    def get_parsed(self, mid: int) -> dict:
        key = int(mid)
        with self._lock:
            hit = self._cache.get(key)
        if hit is not None:
            return hit[0]
        raw = try_fetch_raw(key)
        parsed = parse(raw)
        entry = {
            "id": key,
            "from": parsed["from"],
            "to": parsed["to"],
            "date": parsed["date"],
            "subject": parsed["subject"],
            "text": parsed["text"],
            "raw_text": parsed["raw_text"][:RAW_MAX],
            "size": len(raw),
            "has_html": bool(parsed["html"]),
            "safe_html": sanitize_email_html(parsed["html"]) if parsed["html"] else "",
            "attachments": parsed["attachments"],
            "codes": parsed["codes"],
            "links": parsed["links"],
        }
        n = len(entry["text"]) + len(entry["raw_text"]) + len(entry["safe_html"])
        with self._lock:
            if key in self._cache:
                self._bytes -= self._cache.pop(key)[1]
            while self._cache and self._bytes + n > self._max_bytes:
                self._bytes -= self._cache.pop(next(iter(self._cache)))[1]
            if n <= self._max_bytes:
                self._cache[key] = (entry, n)
                self._bytes += n
        return entry

    def list_messages(self, local: str) -> list[dict]:
        items = try_api(f"/v1/messages?address={urllib.parse.quote(local)}") or []
        items.sort(key=lambda m: (m.get("ts") or 0, m.get("id") or 0), reverse=True)

        def summarize(m: dict) -> dict:
            try:
                p = self.get_parsed(m["id"])
                return {
                    "id": m["id"],
                    "ts": m.get("ts"),
                    "local": m.get("local"),
                    "from": p["from"] or m.get("from", ""),
                    "subject": p["subject"],
                    "size": m.get("size"),
                    "codes": p["codes"],
                    "attachments": p["attachments"],
                    "has_html": p["has_html"],
                }
            except UpstreamError:
                return {
                    "id": m["id"],
                    "ts": m.get("ts"),
                    "local": m.get("local"),
                    "from": m.get("from", ""),
                    "subject": "(unavailable)",
                    "size": m.get("size"),
                    "codes": [],
                    "attachments": [],
                    "has_html": False,
                }

        return list(self._pool.map(summarize, items))

    def close(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=True)


def make_handler(store: MailStore, server_port: int):
    """Build an HTTP handler class locked to localhost:server_port with strict CSP."""
    allowed_hosts = {f"127.0.0.1:{server_port}", f"localhost:{server_port}"}
    app_csp = (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "frame-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'self'; require-trusted-types-for 'script'"
    )
    mail_csp = (
        "sandbox allow-popups allow-popups-to-escape-sandbox; default-src 'none'; "
        "style-src 'unsafe-inline'; frame-ancestors 'self'; "
    )
    remote = "https: http: data:"
    # Remote images and fonts tell the sender you opened the mail, so they load only on request.
    mail_csp_images = mail_csp + f"img-src {remote}; font-src {remote}"
    mail_csp = mail_csp + "img-src data:"

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args) -> None:
            pass

        def _send_security_headers(self, framed: bool = False, images: bool = False) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Cache-Control", "no-store")
            if framed:
                self.send_header("Content-Security-Policy", mail_csp_images if images else mail_csp)
                self.send_header("X-Frame-Options", "SAMEORIGIN")
            else:
                self.send_header("Content-Security-Policy", app_csp)
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Cross-Origin-Opener-Policy", "same-origin")

        def _send_bytes(self, status: int, ctype: str, data: bytes, framed: bool = False, images: bool = False) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Vary", "Sec-Fetch-Dest, Sec-Fetch-Mode, Sec-Fetch-Site")
            self._send_security_headers(framed=framed, images=images)
            self.end_headers()
            self.wfile.write(data)

        def _send_json(self, status: int, payload: object) -> None:
            self._send_bytes(status, "application/json; charset=utf-8", json.dumps(payload).encode("utf-8"))

        def _check_origin(self, api_route: bool = False, write: bool = False) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            if host not in allowed_hosts:
                self._send_json(403, {"error": "forbidden host"})
                return False
            if api_route:
                site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
                if site and site not in ("same-origin", "none"):
                    self._send_json(403, {"error": "forbidden cross-site request"})
                    return False
                if write and site == "none":
                    self._send_json(403, {"error": "forbidden request"})
                    return False
                origin = (self.headers.get("Origin") or "").strip().lower()
                if origin and origin != f"http://{host}":
                    self._send_json(403, {"error": "forbidden origin"})
                    return False
            return True

        def do_GET(self) -> None:
            u = urllib.parse.urlsplit(self.path)
            path = u.path
            qs = urllib.parse.parse_qs(u.query)
            if not self._check_origin(api_route=path.startswith("/api/"), write=False):
                return
            try:
                if path == "/":
                    return self._send_bytes(200, "text/html; charset=utf-8", load_static("index.html"))
                if path == "/app.css":
                    return self._send_bytes(200, "text/css; charset=utf-8", load_static("app.css"))
                if path == "/app.js":
                    return self._send_bytes(200, "application/javascript; charset=utf-8", load_static("app.js"))
                if path == "/api/addresses":
                    addrs = try_api("/v1/addresses") or []
                    return self._send_json(200, {"addresses": addrs, "default_local": read_last()})
                if path == "/api/messages":
                    local = normalize_local((qs.get("address") or [""])[0])
                    if not local:
                        return self._send_json(400, {"error": "invalid address"})
                    return self._send_json(200, store.list_messages(local))
                m = re.fullmatch(r"/api/messages/(\d+)", path)
                if m:
                    mid = int(m.group(1))
                    detail = dict(store.get_parsed(mid))
                    detail.pop("safe_html", None)
                    return self._send_json(200, detail)
                m_html = re.fullmatch(r"/api/messages/(\d+)/html", path)
                if m_html:
                    entry = store.get_parsed(int(m_html.group(1)))
                    if not entry["has_html"]:
                        return self._send_bytes(404, "text/plain; charset=utf-8", b"no html body", framed=True)
                    return self._send_bytes(
                        200,
                        "text/html; charset=utf-8",
                        entry["safe_html"].encode("utf-8"),
                        framed=True,
                        images=qs.get("images") == ["1"],
                    )
                return self._send_json(404, {"error": "not found"})
            except UpstreamError as e:
                status = e.code if 400 <= e.code < 600 else 502
                return self._send_json(status, {"error": e.message})

        def do_POST(self) -> None:
            u = urllib.parse.urlsplit(self.path)
            if not self._check_origin(api_route=True, write=True):
                return
            if u.path != "/api/addresses":
                return self._send_json(404, {"error": "not found"})
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                return self._send_json(400, {"error": "invalid content-length"})
            if length < 0 or length > 4096:
                return self._send_json(400, {"error": "payload too large"})
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise TypeError("object required")
            except (json.JSONDecodeError, TypeError, UnicodeDecodeError):
                return self._send_json(400, {"error": "invalid json"})
            label = clean(body.get("label"))[:32] or None
            expect = clean(body.get("expect")).lower().lstrip("@")[:128] or None
            try:
                ttl_s = int(body.get("ttl_s") or 3600)
            except (TypeError, ValueError):
                return self._send_json(400, {"error": "invalid ttl_s"})
            ttl_s = max(60, min(86400, ttl_s))
            try:
                created = try_api("/v1/addresses", "POST", {"label": label, "expect": expect, "ttl_s": ttl_s})
                if isinstance(created, dict) and created.get("local"):
                    remember(created["local"])
                return self._send_json(201, created)
            except UpstreamError as e:
                status = e.code if 400 <= e.code < 600 else 502
                return self._send_json(status, {"error": e.message})

        def do_DELETE(self) -> None:
            u = urllib.parse.urlsplit(self.path)
            if not self._check_origin(api_route=True, write=True):
                return
            m = re.fullmatch(r"/api/addresses/([^/]+)", u.path)
            if not m:
                return self._send_json(404, {"error": "not found"})
            local = normalize_local(m.group(1))
            if not local:
                return self._send_json(400, {"error": "invalid address"})
            try:
                res = try_api(f"/v1/addresses/{urllib.parse.quote(local)}", "DELETE")
                return self._send_json(200, res or {"ok": True})
            except UpstreamError as e:
                status = e.code if 400 <= e.code < 600 else 502
                return self._send_json(status, {"error": e.message})

    return Handler


def open_browser(url: str) -> None:
    """Open URL in the user's browser if available."""
    if shutil.which("xdg-open"):
        try:
            subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return
        except OSError:
            pass
    with contextlib.suppress(webbrowser.Error, OSError):
        webbrowser.open(url)


def serve_ui(local: str | None = None, port: int = 0, no_open: bool = False) -> None:
    """Start the loopback web UI server until interrupted."""
    try:
        api_url()
    except UpstreamError as e:
        die(e.message)
    token()
    norm_local = None
    if local:
        norm_local = normalize_local(local)
        if not norm_local:
            die("invalid local address")
    store = MailStore()

    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = Server(("127.0.0.1", port), lambda *a, **kw: None)
    actual_port = srv.server_address[1]
    srv.RequestHandlerClass = make_handler(store, actual_port)
    query = f"?address={urllib.parse.quote(norm_local)}" if norm_local else ""
    url = f"http://127.0.0.1:{actual_port}/{query}"
    print(url, flush=True)
    if not no_open:
        open_browser(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped", file=sys.stderr)
    finally:
        srv.server_close()
        store.close()

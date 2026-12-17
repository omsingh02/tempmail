from __future__ import annotations

import base64
import email.message
import http.server
import io
import json
import os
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
from unittest import mock

from tempmail import cli, client, parse, sanitize, web


def _make_sample_email(sender: str, subject: str, plain: str, html_body: str, attachment: tuple[str, bytes] | None = None) -> bytes:
    msg = email.message.EmailMessage()
    msg["From"] = sender
    msg["To"] = "dev123@mail.example"
    msg["Date"] = "Mon, 15 Dec 2026 07:00:00 +0000"
    msg["Subject"] = subject
    msg.set_content(plain)
    msg.add_alternative(html_body, subtype="html")
    if attachment:
        fname, data = attachment
        msg.add_attachment(data, maintype="text", subtype="plain", filename=fname)
    return msg.as_bytes()


class MockUpstreamState:
    def __init__(self) -> None:
        self.addresses: list[dict] = []
        self.messages: list[dict] = []
        self.raw_by_id: dict[int, bytes] = {}
        self.deleted: list[str] = []
        self.ids_only = False  # stream events carry no mail, so the client must fetch it
        self.paths: list[str] = []  # every upstream GET, as requested
        self.raw_failures = 0  # next N raw fetches answer 503


def start_mock_upstream(state: MockUpstreamState):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args) -> None:
            pass

        def _send_json(self, status: int, obj: object) -> None:
            raw = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.headers.get("Authorization") != "Bearer test-token":
                return self._send_json(401, {"error": "unauthorized"})
            state.paths.append(self.path)
            u = urllib.parse.urlsplit(self.path)
            qs = urllib.parse.parse_qs(u.query)
            if u.path == "/v1/addresses":
                return self._send_json(200, state.addresses)
            if u.path == "/v1/messages":
                addr = (qs.get("address") or [None])[0]
                items = [m for m in state.messages if not addr or m.get("local") == addr]
                return self._send_json(200, items)
            if u.path == "/v1/messages/latest":
                latest = state.messages[-1]["id"] if state.messages else 0
                return self._send_json(200, {"id": latest})
            if u.path.startswith("/v1/messages/") and u.path.endswith("/raw"):
                mid = int(u.path.split("/")[3])
                if mid not in state.raw_by_id:
                    return self._send_json(404, {"error": "missing"})
                if state.raw_failures > 0:
                    state.raw_failures -= 1
                    return self._send_json(503, {"error": "busy"})
                raw = state.raw_by_id[mid]
                self.send_response(200)
                self.send_header("Content-Type", "message/rfc822")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            if u.path == "/v1/stream":
                since = int((qs.get("since") or ["0"])[0])
                addr = (qs.get("address") or [""])[0]
                payload_chunks = []
                for m in state.messages:
                    if m["local"] == addr and m["id"] > since:
                        evt = {"id": m["id"]}
                        if not state.ids_only:
                            evt["raw"] = base64.b64encode(state.raw_by_id[m["id"]]).decode("ascii")
                        payload_chunks.append(f"event: message\ndata: {json.dumps(evt)}\n\n".encode())
                body = b"".join(payload_chunks)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.headers.get("Authorization") != "Bearer test-token":
                return self._send_json(401, {"error": "unauthorized"})
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length) or b"{}")
            local = f"{body.get('label') or 'box'}-1"
            created = {
                "local": local,
                "address": f"{local}@mail.example",
                "expect": body.get("expect"),
                "messages": 0,
                "expires": 4_000_000_000_000,
            }
            state.addresses.append(created)
            self._send_json(201, created)

        def do_DELETE(self) -> None:
            if self.headers.get("Authorization") != "Bearer test-token":
                return self._send_json(401, {"error": "unauthorized"})
            local = urllib.parse.unquote(self.path.rsplit("/", 1)[-1])
            state.deleted.append(local)
            state.addresses = [a for a in state.addresses if a["local"] != local]
            self._send_json(200, {"ok": True})

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv


class TempmailTests(unittest.TestCase):
    def test_otp_link_and_sender_matching(self) -> None:
        raw_text = (
            "Order code: 999999\n"
            "Postal code 110001\n"
            "Your verification code is 482-913\n"
            "Copyright 2026 Example Inc.\n"
        )
        self.assertEqual(parse.find_codes(raw_text), ["482913"])

        bare_line_text = "Confirm your signup\n\n731904\n\nValid for 10 minutes."
        self.assertEqual(parse.find_codes(bare_line_text), ["731904"])

        htm = (
            '<a href="https://example.com/unsubscribe?u=1">Unsubscribe</a>'
            '<a href="https://example.com/logo.png">logo</a>'
            '<a href="https://example.com/auth/verify?t=abc">Verify email</a>'
        )
        links = parse.find_links(htm, "")
        self.assertEqual(links, [("https://example.com/auth/verify?t=abc", "Verify email")])

        self.assertEqual(parse.clean("Hi\u202e\x07 there"), "Hi there")
        self.assertTrue(parse.sender_ok("GitHub <noreply@mail.github.com>", "github.com"))
        self.assertFalse(parse.sender_ok("Phish <a@notgithub.com>", "github.com"))
        self.assertFalse(parse.sender_ok('"security@github.com" <a@evil.test>', "github.com"))
        self.assertFalse(parse.sender_ok("ok@github.com, a@evil.test", "github.com"))
        self.assertFalse(parse.sender_ok("github.com", "github.com"))
        self.assertTrue(parse.sender_ok("x@GitHub.com", "@GitHub.com"))

    def test_hostile_html_is_scanned_in_linear_time(self) -> None:
        for bomb in ('<a href="http://x' * 4000, "<a " * 20000, "<" * 60000, "<script " * 8000):
            t0 = time.perf_counter()
            parse.find_links(bomb, "")
            parse.strip_html(bomb)
            self.assertLess(time.perf_counter() - t0, 2, bomb[:12])

    def test_html_sanitizer_strips_xss_and_preserves_safe_markup(self) -> None:
        dirty = (
            "<script>alert(1)</script>"
            '<iframe src="https://evil.test"></iframe>'
            '<style>p{color:red} body{background:expression(alert(1))}</style></style>'
            '<p style="color: expression(1); background: java\x00script:1" onclick="alert(2)">Hello</p>'
            '<a href="javascript:alert(3)">Bad link</a>'
            '<a href="https://example.com/verify">Verify</a>'
            '<img src="data:image/png;base64,iVBORw0KGgo=" alt="ok">'
        )
        out = sanitize.sanitize_email_html(dirty)
        self.assertNotIn("<script", out)
        self.assertNotIn("<iframe", out)
        self.assertNotIn("onclick", out)
        self.assertNotIn("javascript:", out)
        self.assertNotIn("expression(", out)
        self.assertIn('href="https://example.com/verify" target="_blank" rel="noopener noreferrer"', out)
        self.assertIn('src="data:image/png;base64,iVBORw0KGgo="', out)

    def test_token_stays_with_the_configured_host(self) -> None:
        seen: list[str | None] = []

        class Elsewhere(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args) -> None:
                pass

            def do_GET(self) -> None:
                seen.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"[]")

        elsewhere = http.server.HTTPServer(("127.0.0.1", 0), Elsewhere)

        class Redirector(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args) -> None:
                pass

            def do_GET(self) -> None:
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{elsewhere.server_address[1]}/")
                self.send_header("Content-Length", "0")
                self.end_headers()

        redirector = http.server.HTTPServer(("127.0.0.1", 0), Redirector)
        for srv in (elsewhere, redirector):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            env = {"TEMPMAIL_URL": f"http://127.0.0.1:{redirector.server_address[1]}", "TEMPMAIL_TOKEN": "secret"}
            with mock.patch.dict(os.environ, env, clear=True), self.assertRaises(client.UpstreamError) as ctx:
                client.try_api("/v1/addresses")
            self.assertIn("redirect", ctx.exception.message)
            self.assertEqual(seen, [])
            plain = {**env, "TEMPMAIL_URL": "http://mail.example.com"}
            with mock.patch.dict(os.environ, plain, clear=True), self.assertRaises(client.UpstreamError) as ctx:
                client.api_url()
            self.assertIn("https", ctx.exception.message)
        finally:
            for srv in (elsewhere, redirector):
                srv.shutdown()
                srv.server_close()

    def test_login_proves_the_credentials_before_saving_them(self) -> None:
        srv = start_mock_upstream(MockUpstreamState())
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp}, clear=True):
                cfg = Path(tmp) / "tempmail"
                for token in ("wrong", "test-token"):
                    with (
                        mock.patch.object(client.sys, "stdin", io.StringIO(url + "\n")),
                        mock.patch.object(client.getpass, "getpass", return_value=token),
                    ):
                        if token == "wrong":
                            with self.assertRaises(client.UpstreamError):
                                client.login()
                            self.assertFalse(cfg.exists())
                        else:
                            client.login()
                self.assertEqual((cfg / "token").read_text(), "test-token")
                self.assertEqual((cfg / "token").stat().st_mode & 0o077, 0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_cli_end_to_end_and_exit_codes(self) -> None:
        state = MockUpstreamState()
        wrong_raw = _make_sample_email("promo@other.test", "Promo", "Use code 111222", "<p>111222</p>")
        good_raw = _make_sample_email(
            "noreply@mail.github.com",
            "GitHub OTP",
            "Your code is 654321",
            '<p>Code 654321</p><a href="https://github.com/verify?t=1">Verify</a>',
            attachment=("info.txt", b"hello"),
        )
        state.messages = [
            {"id": 10, "ts": 1000, "local": "gh-1", "from": "promo@other.test", "size": len(wrong_raw)},
            {"id": 11, "ts": 2000, "local": "gh-1", "from": "noreply@mail.github.com", "size": len(good_raw)},
        ]
        state.raw_by_id = {10: wrong_raw, 11: good_raw}

        srv = start_mock_upstream(state)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": tmp,
                    "XDG_CONFIG_HOME": tmp,
                    "TEMPMAIL_URL": f"http://127.0.0.1:{srv.server_address[1]}",
                    "TEMPMAIL_TOKEN": "test-token",
                    "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
                }

                # New address + SSE match + filtered sender
                proc = subprocess.run(
                    [sys.executable, "-m", "tempmail", "gh", "-e", "github.com", "-t", "5", "--raw"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                lines = proc.stdout.strip().splitlines()
                self.assertEqual(lines, ["gh-1@mail.example", "654321"])
                last_path = Path(tmp) / "tempmail" / "last"
                self.assertEqual(last_path.read_text(encoding="utf-8"), "gh-1")
                self.assertEqual(last_path.stat().st_mode & 0o777, 0o600)

                # ls, show, rm
                ls_proc = subprocess.run(
                    [sys.executable, "-m", "tempmail", "ls"], env=env, capture_output=True, text=True, check=True
                )
                self.assertIn("gh-1@mail.example", ls_proc.stdout)

                show_proc = subprocess.run(
                    [sys.executable, "-m", "tempmail", "show", "11"], env=env, capture_output=True, text=True, check=True
                )
                self.assertIn("GitHub OTP", show_proc.stdout)
                self.assertIn("654321", show_proc.stdout)

                subprocess.run(
                    [sys.executable, "-m", "tempmail", "rm", "gh-1@mail.example"],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(state.deleted, ["gh-1"])

                # Missing token fails cleanly with exit code 1
                no_tok_env = {k: v for k, v in env.items() if k != "TEMPMAIL_TOKEN"}
                fail_proc = subprocess.run(
                    [sys.executable, "-m", "tempmail", "ls"],
                    check=False,
                    env=no_tok_env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(fail_proc.returncode, 1)
                self.assertIn("no token", fail_proc.stderr)

                # Missing URL fails cleanly with exit code 1
                no_url_env = {k: v for k, v in env.items() if k != "TEMPMAIL_URL"}
                no_url_proc = subprocess.run(
                    [sys.executable, "-m", "tempmail", "ls"],
                    check=False,
                    env=no_url_env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(no_url_proc.returncode, 1)
                self.assertIn("no API URL", no_url_proc.stderr)

                # Waiting on an empty inbox exits 124, with or without --new
                subprocess.run([sys.executable, "-m", "tempmail", "empty", "-a"], env=env, capture_output=True, check=True)
                for extra in ([], ["--new"]):
                    timeout_proc = subprocess.run(
                        [sys.executable, "-m", "tempmail", "wait", "-t", "1", *extra],
                        check=False,
                        env=env,
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(timeout_proc.returncode, 124, timeout_proc.stderr)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_watcher_keeps_going_when_upstream_hiccups(self) -> None:
        state = MockUpstreamState()
        good = _make_sample_email("noreply@example.com", "OTP", "Your code is 222222", "<p>x</p>")
        state.messages = [{"id": 4, "local": "w-1"}, {"id": 5, "local": "w-1"}]
        state.raw_by_id = {5: good}  # 4 is gone: 404, skipped; 5 fails twice with 503 first
        state.ids_only, state.raw_failures = True, 2
        srv = start_mock_upstream(state)
        try:
            env = {"TEMPMAIL_URL": f"http://127.0.0.1:{srv.server_address[1]}", "TEMPMAIL_TOKEN": "test-token"}
            with (
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(cli.time, "sleep"),
                mock.patch.object(cli, "copy", return_value=True),
            ):
                self.assertEqual(cli.watch("w-1", None, 30), "222222")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_mail_cache_is_bounded_by_bytes(self) -> None:
        big = _make_sample_email("a@b.test", "s", "x" * 50_000, "<p>x</p>", attachment=("a.txt", b"z" * 4_000_000))
        store = web.MailStore(max_bytes=300_000)
        try:
            with mock.patch.object(web, "try_fetch_raw", return_value=big):
                for i in range(1, 20):
                    entry = store.get_parsed(i)
            self.assertLessEqual(store._bytes, 300_000)
            self.assertLess(len(store._cache), 19)
            self.assertLessEqual(len(entry["raw_text"]), web.RAW_MAX)
            self.assertEqual(entry["size"], len(big))
        finally:
            store.close()

    def test_web_ui_routes_csp_and_origin_checks(self) -> None:
        state = MockUpstreamState()
        mail_raw = _make_sample_email(
            "noreply@example.com",
            "Welcome",
            "Code 246810",
            '<script>evil()</script><p>Hi <a href="https://example.com/verify">Verify</a></p>',
        )
        state.addresses = [{"local": "ui-1", "address": "ui-1@mail.example", "expect": None, "messages": 1, "expires": 4_000_000_000_000}]
        state.messages = [{"id": 1, "ts": 1000, "local": "ui-1", "from": "noreply@example.com", "size": len(mail_raw)}]
        state.raw_by_id = {1: mail_raw}

        upstream = start_mock_upstream(state)
        store = web.MailStore()
        ui_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), lambda *a, **kw: None)
        ui_srv.daemon_threads = True
        ui_port = ui_srv.server_address[1]
        ui_srv.RequestHandlerClass = web.make_handler(store, ui_port)
        ui_thread = threading.Thread(target=ui_srv.serve_forever, daemon=True)
        ui_thread.start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                patched_env = {
                    "XDG_CONFIG_HOME": tmp,
                    "HOME": tmp,
                    "TEMPMAIL_URL": f"http://127.0.0.1:{upstream.server_address[1]}",
                    "TEMPMAIL_TOKEN": "test-token",
                }
                with mock.patch.dict(os.environ, patched_env, clear=True):
                    base = f"http://127.0.0.1:{ui_port}"
                    with urllib.request.urlopen(f"{base}/") as r:
                        self.assertEqual(r.status, 200)
                        self.assertIn("require-trusted-types-for 'script'", r.headers["Content-Security-Policy"])
                        self.assertIn(b"<h1>tempmail</h1>", r.read())

                    with urllib.request.urlopen(f"{base}/api/messages?address=ui-1") as r:
                        msgs = json.loads(r.read())
                        self.assertEqual(len(msgs), 1)
                        self.assertEqual(msgs[0]["codes"], ["246810"])

                    with urllib.request.urlopen(f"{base}/api/messages/1") as r:
                        self.assertEqual(json.loads(r.read())["size"], len(mail_raw))
                    self.assertNotIn("/v1/messages", state.paths)  # detail must not list every message upstream

                    with urllib.request.urlopen(f"{base}/api/messages/1/html") as r:
                        self.assertIn("sandbox allow-popups", r.headers["Content-Security-Policy"])
                        self.assertNotIn("https:", r.headers["Content-Security-Policy"])
                        body = r.read().decode("utf-8")
                        self.assertNotIn("<script", body)
                        self.assertIn('href="https://example.com/verify"', body)

                    with urllib.request.urlopen(f"{base}/api/messages/1/html?images=1") as r:
                        self.assertIn("img-src https:", r.headers["Content-Security-Policy"])

                    # Cross-site POST rejected
                    bad_req = urllib.request.Request(
                        f"{base}/api/addresses",
                        data=b"{}",
                        method="POST",
                        headers={"Host": f"127.0.0.1:{ui_port}", "Sec-Fetch-Site": "cross-site"},
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(bad_req)
                    self.assertEqual(ctx.exception.code, 403)

                    # Bad Host header rejected (DNS rebinding guard)
                    rebinding_req = urllib.request.Request(
                        f"{base}/api/addresses",
                        headers={"Host": "evil.example:80"},
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx2:
                        urllib.request.urlopen(rebinding_req)
                    self.assertEqual(ctx2.exception.code, 403)
        finally:
            ui_srv.shutdown()
            ui_srv.server_close()
            store.close()
            upstream.shutdown()
            upstream.server_close()


if __name__ == "__main__":
    unittest.main()

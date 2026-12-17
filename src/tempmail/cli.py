"""CLI entrypoint and SSE watcher for tempmail."""

from __future__ import annotations

import argparse
import base64
import http.client
import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse

from .client import (
    UpstreamError,
    api,
    configured,
    die,
    fetch_raw,
    login,
    normalize_local,
    read_last,
    remember,
    req,
    try_fetch_raw,
)
from .parse import clean, parse, sender_ok
from .web import serve_ui

DESCRIPTION = """tempmail: make a disposable address, wait for the code or link, copy it.

  tempmail [label] [-e DOMAIN]   new address (copied), wait for first code/link, copy it
  tempmail wait [local] [--new]  wait on an existing address (default: the last one);
                                 --new ignores mail it already has
  tempmail ls                    list live addresses
  tempmail show ID               print a message body
  tempmail rm LOCAL              delete an address and its mail
  tempmail ui [local]            browse addresses and mail in a local web UI
  tempmail login                 save the backend URL and token (asked on first run)

Config: TEMPMAIL_URL (or ~/.config/tempmail/url), TEMPMAIL_TOKEN (or ~/.config/tempmail/token)
Exit: 0 got code/link, 1 error, 124 timeout.
"""


def copy(text: str) -> bool:
    """Copy text to the first available platform clipboard tool."""
    for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"], ["clip.exe"]):
        if shutil.which(cmd[0]):
            try:
                res = subprocess.run(
                    cmd,
                    check=False,
                    input=text.encode("utf-8"),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
                if res.returncode == 0:
                    return True
            except (OSError, subprocess.SubprocessError):
                continue
    return False


def handle(m: dict, expect: str | None) -> str | None:
    """Parse an incoming message event and copy the first extracted code or link."""
    raw = base64.b64decode(m["raw"]) if "raw" in m else try_fetch_raw(m["id"])
    p = parse(raw)
    print(f"from    {p['from']}\nsubject {p['subject']}", file=sys.stderr)
    if not sender_ok(p["from"], expect):
        print(f"ignored: sender is not {expect} (read it with: tempmail show {m['id']})", file=sys.stderr)
        return None
    hit = (p["codes"] or [None])[0] or (p["links"][0][0] if p["links"] else None)
    if not hit:
        print("(no code or link in this one, still waiting)", file=sys.stderr)
        return None
    for c in p["codes"][:2]:
        print(f"code    {c}", file=sys.stderr)
    for u, a in p["links"][:2]:
        print(f"link    {u}" + (f"   [{a}]" if a else ""), file=sys.stderr)
    ok = copy(hit)
    print("copied" if ok else "(no clipboard found)", file=sys.stderr)
    return hit


def watch(local: str, expect: str | None, timeout: int, since: int = 0) -> str | None:
    """Stream SSE events for local until a matching code/link arrives or timeout expires."""
    deadline = time.time() + timeout if timeout else None
    last, delay = since, 2.0
    while True:
        left = deadline - time.time() if deadline else 60.0
        if left <= 0:
            return None
        why = None
        try:
            with req(f"/v1/stream?address={urllib.parse.quote(local)}&since={last}", timeout=min(60.0, left)) as r:
                delay = 2.0
                ev, data = None, []
                for line in r:
                    if deadline and time.time() > deadline:
                        return None
                    text_line = line.decode("utf-8", "replace").rstrip("\r\n")
                    if text_line.startswith("event:"):
                        ev = text_line[6:].strip()
                    elif text_line.startswith("data:"):
                        data.append(text_line[5:].strip())
                    elif not text_line:
                        if ev == "message" and data:
                            hit, last = on_message("".join(data), expect, last)
                            if hit:
                                return hit
                        ev, data = None, []
        except urllib.error.HTTPError as e:
            if e.code not in (408, 429) and e.code < 500:
                die(f"stream refused: {e.code} {e.msg}")
            why = f"upstream {e.code}"
        except TimeoutError:
            pass
        except (OSError, http.client.HTTPException, UpstreamError) as e:
            why = str(e) or type(e).__name__
        if why:
            print(f"({why}; retrying in {delay:.0f}s)", file=sys.stderr)
        time.sleep(min(delay, left) if deadline else delay)
        if why:
            delay = min(delay * 2, 30.0)


def on_message(payload: str, expect: str | None, last: int) -> tuple[str | None, int]:
    """Handle one SSE message; return (hit, new cursor). The cursor moves only once the mail is dealt with."""
    try:
        m = json.loads(payload)
        mid = int(m["id"])
    except (ValueError, KeyError, TypeError):
        return None, last
    try:
        return handle(m, expect), max(last, mid)
    except UpstreamError as e:
        if e.code >= 500:
            raise  # transient: reconnect and see this message again
        print(f"skipped {mid}: {e.message}", file=sys.stderr)
    except ValueError as e:
        print(f"skipped {mid}: {e}", file=sys.stderr)
    return None, max(last, mid)


def finish(hit: str | None, raw_mode: bool) -> None:
    """Exit with 0 on extracted value (printing cleanly when --raw) or 124 on timeout."""
    if hit is None:
        die("timeout: nothing arrived", 124)
    if raw_mode:
        print(hit)
    sys.exit(0)


def main(argv: list[str] | None = None) -> None:
    try:
        run(argv)
    except UpstreamError as e:
        die(e.message)
    except KeyboardInterrupt:
        sys.exit(130)


def run(argv: list[str] | None) -> None:
    a = list(sys.argv[1:] if argv is None else argv)
    cmd = a[0] if a and a[0] in ("wait", "ls", "show", "rm", "ui", "login") else "new"
    if cmd != "new":
        a = a[1:]
    ap = argparse.ArgumentParser(
        prog="tempmail" + ("" if cmd == "new" else " " + cmd),
        description=DESCRIPTION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("arg", nargs="?", help="label (new) / local part (wait, rm, ui) / message id (show)")
    ap.add_argument("-e", "--expect", help="sender domain you expect, e.g. github.com")
    ap.add_argument("-t", "--timeout", type=int, default=300, help="seconds to wait, 0 = forever (default 300)")
    ap.add_argument("--ttl", type=int, default=3600, help="address lifetime in seconds (default 3600)")
    ap.add_argument("-a", "--address", action="store_true", help="only create the address, copy it, exit")
    ap.add_argument("--new", action="store_true", help="wait: ignore mail already received")
    ap.add_argument("--raw", action="store_true", help="print just the code/link on stdout")
    ap.add_argument("--port", type=int, default=0, help="ui: port to bind on 127.0.0.1 (default random)")
    ap.add_argument("--no-open", action="store_true", help="ui: print URL without opening browser")
    args = ap.parse_args(a)
    expect = (args.expect or "").lower().lstrip("@") or None
    if cmd == "login" or (not configured() and sys.stdin.isatty() and sys.stderr.isatty()):
        login()
        if cmd == "login":
            return

    if cmd == "ui":
        serve_ui(args.arg, port=args.port, no_open=args.no_open)
        return
    if cmd == "ls":
        for x in api("/v1/addresses") or []:
            exp = x.get("expires") or 0
            left = max(0, int((exp / 1000 - time.time()) / 60)) if exp else 0
            print(f"{x['address']:<34} {x.get('messages', 0):>3} msg  {left:>5}m left  {x.get('expect') or ''}")
        return
    if cmd == "show":
        if not (args.arg or "").isdigit():
            die("usage: tempmail show ID")
        p = parse(fetch_raw(args.arg))
        print(f"from    {p['from']}\nsubject {p['subject']}\n")
        print("\n".join(clean(line) for line in p["text"].splitlines() if line.strip())[:4000])
        return
    if cmd == "rm":
        local = normalize_local(args.arg or "")
        if not local:
            die("usage: tempmail rm LOCAL")
        api(f"/v1/addresses/{urllib.parse.quote(local)}", "DELETE")
        return

    if cmd == "wait":
        raw_local = args.arg or read_last()
        local = normalize_local(raw_local or "")
        if not local:
            die("no address to wait on")
        match = [x for x in (api("/v1/addresses") or []) if x.get("local") == local]
        if not match:
            die("unknown or expired address")
        expect = expect or match[0].get("expect")
        since = (api("/v1/messages/latest") or {}).get("id", 0) if args.new else 0
        finish(watch(local, expect, args.timeout, since=since), args.raw)

    r = api("/v1/addresses", "POST", {"label": args.arg, "expect": expect, "ttl_s": args.ttl})
    remember(r["local"])
    ok = copy(r["address"])
    print(r["address"] if (args.address or args.raw or not sys.stdout.isatty()) else f"{r['address']}" + ("   (copied)" if ok else ""))
    if args.address:
        return
    print("waiting...", file=sys.stderr)
    try:
        finish(watch(r["local"], expect, args.timeout), args.raw)
    except KeyboardInterrupt:
        print(f"\nstopped; resume with: tempmail wait {r['local']}", file=sys.stderr)
        sys.exit(130)

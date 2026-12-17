"""RFC 5322 message parsing plus OTP code and verification link extraction."""

from __future__ import annotations

import email
import email.policy
import email.utils
import html.parser
import re
import time

MAX_HTML = 1 << 20  # hostile mail must not cost more than this to scan
_BAD = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")

NOT_OTP = re.compile(
    r"\b(?:zip|postal|promo|discount|coupon|voucher|gift|referral|invite|tracking|order|reference|ref|error|tax|product|item)[\s-]*(?:code|pin)\W*(?:is\W*)?\Z",
    re.IGNORECASE,
)
OTP_PATS = [
    r"(?i)\b(?:code|otp|pin|passcode|token)\b\W{0,12}(?:is\W{0,3})?(\d{3}[- ]\d{3,4}|\d{4,8})\b",
    r"(?i)\b(\d{4,8})\s+is\s+your\b",
    r"(?i)\b(?:use|enter)\s+(?:code\s+)?(\d{4,8})\s+to\b",
]

GOOD = (
    "verify",
    "verification",
    "confirm",
    "activate",
    "validate",
    "token",
    "magic",
    "auth",
    "signup",
    "callback",
    "approve",
    "claim",
)
BAD = ("unsubscribe", "opt-out", "optout", "privacy", "terms", "preferences", "view-in-browser", "view-online")


def clean(s: object) -> str:
    """Strip control/bidi characters and collapse whitespace."""
    return " ".join(_BAD.sub(" ", str(s or "")).split())


class _Scan(html.parser.HTMLParser):
    """One linear pass over HTML: visible text plus (href, anchor text) pairs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.links: list[tuple[str, str]] = []
        self._skip = False
        self._href: str | None = None
        self._anchor: list[str] = []

    def _end_anchor(self) -> None:
        if self._href:
            self.links.append((self._href, clean("".join(self._anchor))))
        self._href, self._anchor = None, []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in ("script", "style", "title"):
            self._skip = True
        elif tag == "body":
            self._skip = False
        elif tag == "a":
            self._end_anchor()
            href = (dict(attrs).get("href") or "").strip()
            if href[:8].lower().startswith(("http://", "https://")) and len(href.split()) == 1 and not _BAD.search(href):
                self._href = href
        self.text.append("\n" if tag == "br" else " ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "title"):
            self._skip = False
        elif tag == "a":
            self._end_anchor()
        self.text.append("\n" if tag in ("p", "div", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6") else " ")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.text.append(data)
            if self._href:
                self._anchor.append(data)


def scan_html(h: str) -> _Scan:
    s = _Scan()
    s.feed(h or "")
    s.close()
    s._end_anchor()
    return s


def strip_html(h: str) -> str:
    """Convert HTML into rough plain text for fallback inspection and OTP matching."""
    return "".join(scan_html(h).text)


def find_codes(text: str) -> list[str]:
    """Extract likely OTP/verification numeric codes from subject and body text."""
    out: list[str] = []
    for p in OTP_PATS:
        for m in re.finditer(p, text):
            if NOT_OTP.search(text[max(0, m.start(1) - 40) : m.start(1)]):
                continue
            code = re.sub(r"[- ]", "", m.group(1))
            if code not in out:
                out.append(code)
    if not out:
        # Bare number alone on its line near a verification cue; skip calendar years.
        years = {str(y) for y in range(time.localtime().tm_year - 5, time.localtime().tm_year + 6)}
        lines = text.splitlines()
        for i, ln in enumerate(lines):
            ln = ln.strip()
            if re.fullmatch(r"\d{4,8}", ln) and ln not in years:
                ctx = " ".join(lines[max(0, i - 2) : i + 3])
                if re.search(r"(?i)\b(?:code|otp|verif\w*|confirm\w*|passcode)\b", ctx):
                    out.append(ln)
                    break
    return out


def score(url: str, anchor: str = "") -> int:
    """Rank candidate HTTP(S) URLs for verification/confirmation likelihood."""
    u, a = url.lower(), anchor.lower()
    if any(b in u or b in a for b in BAD) or u.split("?")[0].endswith(
        (".png", ".jpg", ".gif", ".svg", ".css", ".js", ".ico")
    ):
        return -1
    return sum(35 for g in GOOD if g in u) + sum(45 for g in GOOD if g in a)


def find_links(htm: str, text: str) -> list[tuple[str, str]]:
    """Extract and score likely verification links from HTML anchors and plain text."""
    found: dict[str, str] = {}
    for u, a in scan_html(htm).links:
        found.setdefault(u, a)
    for u in re.findall(r"""https?://[^\s<>"'`{}|\\^]+""", text or ""):
        if not _BAD.search(u):
            found.setdefault(u.rstrip(".,;:)]}"), "")
    ranked = sorted(((score(u, a), u, a) for u, a in found.items()), reverse=True)
    return [(u, a) for s, u, a in ranked if s > 0]


def _header(msg: email.message.EmailMessage, name: str) -> str:
    try:
        return clean(msg[name])
    except (KeyError, TypeError, ValueError, UnicodeError):
        return ""


def parse(raw: bytes) -> dict:
    """Parse raw RFC 5322 email bytes into sanitized text, metadata, codes, and links."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)

    def body(kind: str) -> str:
        try:
            p = msg.get_body(preferencelist=(kind,))
            return p.get_content() if p else ""
        except (KeyError, LookupError, TypeError, ValueError, UnicodeError):
            return ""

    plain, htm = body("plain"), body("html")[:MAX_HTML]
    text = plain if plain.strip() else strip_html(htm)
    subject = _header(msg, "subject")
    attachments: list[dict] = []
    try:
        for part in msg.iter_attachments():
            payload = part.get_payload(decode=True) or b""
            attachments.append(
                {
                    "filename": clean(part.get_filename() or "attachment"),
                    "content_type": clean(part.get_content_type()),
                    "size": len(payload),
                }
            )
    except (LookupError, TypeError, ValueError, UnicodeError):
        attachments = []
    return {
        "from": _header(msg, "from"),
        "to": _header(msg, "to"),
        "date": _header(msg, "date"),
        "subject": subject,
        "text": text,
        "plain": plain,
        "html": htm,
        "raw_text": raw.decode("utf-8", "replace"),
        "attachments": attachments,
        "codes": find_codes(f"{subject}\n{text}"),
        "links": find_links(htm, plain),
    }


def sender_ok(sender: str, expect: str | None) -> bool:
    """Check that every From address is on expect's domain or a subdomain of it."""
    if not expect:
        return True
    expect = expect.lower().lstrip("@")
    hosts = [a.rpartition("@")[2].lower() if "@" in a else "" for _, a in email.utils.getaddresses([sender or ""])]
    return bool(hosts) and all(h == expect or h.endswith("." + expect) for h in hosts)

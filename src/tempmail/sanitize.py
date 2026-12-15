"""Allowlist HTML and CSS sanitizer for untrusted email bodies."""

from __future__ import annotations

import html
import html.parser
import re
import urllib.parse

_DROP_CONTENT = frozenset(
    {
        "script",
        "noscript",
        "iframe",
        "frame",
        "frameset",
        "object",
        "embed",
        "applet",
        "base",
        "meta",
        "link",
        "form",
        "input",
        "button",
        "textarea",
        "select",
        "option",
        "svg",
        "math",
        "template",
        "slot",
        "title",
        "audio",
        "video",
        "source",
        "track",
    }
)
_DROP_VOID = frozenset({"meta", "link", "base", "input", "embed", "source", "track"})
_SKIP_SHELL = frozenset({"html", "head", "body"})
_VOID_TAGS = frozenset({"br", "hr", "img", "col"})
_ALLOW_TAGS = _VOID_TAGS | frozenset(
    {
        "style",
        "div",
        "span",
        "p",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "strong",
        "b",
        "em",
        "i",
        "u",
        "s",
        "del",
        "ins",
        "small",
        "sub",
        "sup",
        "blockquote",
        "pre",
        "code",
        "ul",
        "ol",
        "li",
        "dl",
        "dt",
        "dd",
        "table",
        "caption",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "th",
        "td",
        "colgroup",
        "a",
        "center",
        "font",
    }
)
_GLOBAL_ATTRS = frozenset(
    {"class", "id", "dir", "lang", "align", "valign", "width", "height", "bgcolor", "color", "style", "title"}
)
_TAG_ATTRS = {
    "a": frozenset({"href"}),
    "img": frozenset({"src", "alt"}),
    "td": frozenset({"colspan", "rowspan"}),
    "th": frozenset({"colspan", "rowspan"}),
    "table": frozenset({"cellpadding", "cellspacing", "border"}),
    "font": frozenset({"size", "face", "color"}),
}
_SAFE_IMG_DATA = re.compile(r"^data:image/(?:png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=\s]+$", re.IGNORECASE)
_BAD_CSS = re.compile(r"(?:@import|expression\s*\(|javascript\s*:|vbscript\s*:|-moz-binding|behavior\s*:)", re.IGNORECASE)


def _safe_url(value: str, for_img: bool = False) -> str | None:
    raw = (value or "").strip()
    compact = re.sub(r"[\x00-\x20\x7f]+", "", raw)
    if not compact:
        return None
    if not for_img and compact.startswith("#"):
        return raw
    if for_img and _SAFE_IMG_DATA.match(compact):
        return compact
    scheme = urllib.parse.urlsplit(compact).scheme.lower()
    allowed = ("http", "https") if for_img else ("http", "https", "mailto")
    return raw if scheme in allowed else None


def _clean_css(css_text: str) -> str:
    txt = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+", "", css_text or "")
    txt = re.sub(r"</\s*style", "", txt, flags=re.IGNORECASE)
    return _BAD_CSS.sub("/* blocked */", txt)


class _EmailHTMLSanitizer(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.drop_stack: list[str] = []
        self.in_style = False

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if self.drop_stack:
            if t in _DROP_CONTENT and t not in _DROP_VOID:
                self.drop_stack.append(t)
            return
        if t in _DROP_CONTENT:
            if t not in _DROP_VOID:
                self.drop_stack.append(t)
            return
        if t in _SKIP_SHELL or t not in _ALLOW_TAGS:
            return
        allowed = _GLOBAL_ATTRS | _TAG_ATTRS.get(t, frozenset())
        parts: list[str] = []
        has_href = False
        for k, v in attrs:
            kl = (k or "").lower()
            if not kl or kl.startswith("on") or kl not in allowed:
                continue
            val = v or ""
            if kl == "href":
                safe = _safe_url(val, for_img=False)
                if not safe:
                    continue
                val = safe
                has_href = True
            elif kl == "src":
                safe = _safe_url(val, for_img=(t == "img"))
                if not safe:
                    continue
                val = safe
            elif kl == "style":
                val = _clean_css(val)
            parts.append(f'{kl}="{html.escape(val, quote=True)}"')
        if t == "a" and has_href:
            parts.extend(['target="_blank"', 'rel="noopener noreferrer"'])
        if t == "style":
            self.in_style = True
        attr_str = (" " + " ".join(parts)) if parts else ""
        self.out.append(f"<{t}{attr_str}>")

    def handle_startendtag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if self.drop_stack or t in _DROP_CONTENT:
            return
        if t in _VOID_TAGS:
            self.handle_starttag(t, attrs)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self.drop_stack:
            if t in self.drop_stack:
                while self.drop_stack:
                    if self.drop_stack.pop() == t:
                        break
            return
        if t in _SKIP_SHELL or t in _VOID_TAGS or t not in _ALLOW_TAGS:
            return
        if t == "style":
            self.in_style = False
        self.out.append(f"</{t}>")

    def handle_data(self, data: str) -> None:
        if self.drop_stack:
            return
        if self.in_style:
            self.out.append(_clean_css(data))
        else:
            self.out.append(html.escape(data, quote=False))


def sanitize_email_html(raw_html: str) -> str:
    """Wrap sanitized email markup inside a self-contained light HTML document."""
    parser = _EmailHTMLSanitizer()
    parser.feed(raw_html or "")
    parser.close()
    body = "".join(parser.out)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="referrer" content="no-referrer"><title>Email body</title>'
        "<style>:root{color-scheme:light;}html,body{margin:0;padding:16px 20px;"
        "background:#ffffff;color:#1f2328;font-family:system-ui,-apple-system,sans-serif;"
        "font-size:14px;line-height:1.55;overflow-wrap:anywhere;}img{max-width:100%;height:auto;}"
        "pre,code{white-space:pre-wrap;word-break:break-word;}a{color:#0969da;}table{max-width:100%;}"
        "</style></head><body>" + body + "</body></html>"
    )

"""Shared HTML decoding and HTML5-repairing Selector parsing helpers."""

from __future__ import annotations

from email.message import Message
import re

from html5lib import HTMLParser, getTreeBuilder
from parsel import Selector

from .adapters import EXCLUDED, NAVIGATION, NON_CONTENT

_MAIN_LANDMARKS = '//main[not(@role) or @role="main"] | //*[@role="main" and not(self::main)]'
_HTML_MIMES = frozenset({"text/html", "application/xhtml+xml", ""})


def decode_html(body: bytes, content_type: str = "text/html") -> tuple[str, str]:
    """Decode raw HTTP body bytes into `(mime, text)` with NULs replaced safely."""
    msg = Message()
    msg["Content-Type"] = content_type or "text/html"
    mime = msg.get_content_type()
    charset = msg.get_content_charset() or "utf-8-sig"
    try:
        text = body.decode(charset, errors="replace")
    except LookupError:
        text = body.decode("utf-8-sig", errors="replace")
    return mime, re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "\ufffd", text)


def parse_html_selector(text: str, mime: str = "text/html") -> Selector:
    """Parse HTML into a parsel Selector, repairing broken libxml trees via html5lib when needed."""
    html = Selector(text=text, type="html")
    if mime != "text/html":
        return html
    landmarks = [node for node in html.xpath(_MAIN_LANDMARKS) if not node.xpath(NON_CONTENT)]
    nested_in_nav = bool(landmarks) and any(node.xpath(NAVIGATION) for node in landmarks)
    body_text_len = len(
        " ".join(html.xpath("//body//text()[not(ancestor::script or ancestor::style)]").getall()).split()
    )
    non_nav_words = len(
        " ".join(
            html.xpath("//body//text()[not(ancestor::script or ancestor::style or ancestor::nav or ancestor::footer)]").getall()
        ).split()
    )
    severely_truncated = (body_text_len < 15 or non_nav_words < 15) and len(text) > 500
    if not nested_in_nav and not severely_truncated:
        return html
    # A malformed end tag can leave a main landmark under nav or truncate body
    # in libxml's recovery tree. Verify the HTML5 tree restores content outside chrome.
    try:
        repaired_root = HTMLParser(tree=getTreeBuilder("lxml"), namespaceHTMLElements=False).parse(
            text, scripting=True
        ).getroot()
    except Exception:
        return html
    if repaired_root is None:
        return html
    repaired = Selector(root=repaired_root, type="html")
    if nested_in_nav and len(landmarks) == 1:
        visible = [node for node in repaired.xpath(_MAIN_LANDMARKS) if not node.xpath(EXCLUDED)]
        if len(visible) == 1:
            old, new = landmarks[0], visible[0]
            title = "normalize-space(string((.//h1)[1]))"
            if (old.root.tag == new.root.tag and all(old.attrib.get(attr) == new.attrib.get(attr) for attr in ("id", "role"))
                    and old.xpath(title).get() == new.xpath(title).get()):
                return repaired
    repaired_visible = [
        node for node in repaired.xpath(_MAIN_LANDMARKS) if not node.xpath(EXCLUDED) and not node.xpath(NAVIGATION)
    ]
    if nested_in_nav and len(repaired_visible) >= 1:
        return repaired
    repaired_len = len(
        " ".join(
            repaired.xpath(
                "//body//text()[not(ancestor::script or ancestor::style or ancestor::nav or ancestor::footer)]"
            ).getall()
        ).split()
    )
    if severely_truncated and repaired_len >= max(20, min(body_text_len, non_nav_words) * 2):
        return repaired
    return html


def parse_html_bytes(body: bytes, content_type: str = "text/html") -> tuple[str, str, Selector | None]:
    """Decode bytes and parse once if content-type is HTML/XHTML."""
    mime, text = decode_html(body, content_type)
    if mime not in _HTML_MIMES:
        return mime, text, None
    return mime, text, parse_html_selector(text, mime or "text/html")

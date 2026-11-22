"""Extract observed links, stream sitemap members, and freeze family samples."""

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from email.message import Message
from html.parser import HTMLParser
from io import BytesIO
from typing import Literal
from urllib.parse import parse_qsl, quote, urlsplit

from defusedxml.ElementTree import iterparse
from xml.etree.ElementTree import ParseError
from scrapy import Selector

from .adapters import iiif_documents, is_omeka, kinds, unpack
from .urls import origin

_TOPICS = {
    "collection": {"collection", "collections"},
    "exhibition": {"exhibition", "exhibitions", "exhibit", "exhibits"},
    "object": {"artwork", "artworks", "object", "objects", "works"},
    "api": {"api", "iiif", "omeka", "json"},
    "visit": {"visit", "visiting"},
    "sitemap": {"sitemap", "sitemaps"},
}
_ASSET = re.compile(
    r"\.(?:avif|bmp|gif|ico|jpe?g|png|svg|tiff?|webp|pdf|zip|mp[34]|mov|webm|woff2?|css|js)$",
    re.IGNORECASE,
)
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_WORDS = re.compile(r"[a-z0-9]+")
_EXHIBITIONS = r"(?:art )?exhibit(?:ion)?s?"
_ON_VIEW = r"(?:(?:now |currently )?on view|now showing)"
_CURRENT_EXHIBITIONS = rf"(?:(?:current|{_ON_VIEW}) {_EXHIBITIONS}|{_EXHIBITIONS} {_ON_VIEW})"
_CURRENT_LANDING = re.compile(rf"(?:(?:see|view|explore) (?:all )?)?{_CURRENT_EXHIBITIONS}")
_CURRENT_HEADING = re.compile(rf"{_CURRENT_EXHIBITIONS}(?: \d+ results?)?")
_CURRENT_DETAIL = re.compile(
    rf"(?:{_CURRENT_EXHIBITIONS} *[:–—] *(.+)|exhibition *[:–—] *(.+) \({_ON_VIEW}\))"
)
_EXHIBITION_BADGE = re.compile(r"(?:(?:event *, *)?exhibition|exhibition *, *event)")
_STATUS_BADGE = re.compile(_ON_VIEW)
_OTHER_STATUS = re.compile(
    r"^(?:archived?|past|previous|upcoming|future)\b|^exhibitions? (?:archive|calendar|coming soon)\b"
)
_UTILITY_LINK = re.compile(
    r"^(?:(?:book|buy|get|purchase|reserve) (?:your )?)?(?:tickets?|admissions?|reservations?)\b"
    r"|^(?:see|view|browse|explore) all\b|^(?:learn|read|find out) more$"
)
_UTILITY_PATH = re.compile(
    r"^(?:(?:past|previous|upcoming|future|archive)[-_](?:exhibitions?|exhibits?|events?)"
    r"|(?:exhibitions?|exhibits?|events?)[-_]archive|archive|archives|past|upcoming|future|calendar"
    r"|admissions?|tickets?|ticketing|booking|reservations?|register)$"
)
_HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
_SECTION_WRAPPERS = {"article", "main", "section"}
_GROUP_WRAPPERS = _SECTION_WRAPPERS | {"div", "header"}
_LABELED_WRAPPERS = _SECTION_WRAPPERS | {"div", "ul", "ol"}
_EXHIBITION_VISIBLE = (
    "not(ancestor-or-self::*[self::aside or self::footer or self::template or self::noscript"
    " or self::script or self::style or @hidden or @inert or @aria-hidden='true'"
    " or @role='contentinfo' or @role='complementary'])"
)


def topics(text):
    words = set(_WORDS.findall(text.lower()))
    return {topic for topic, terms in _TOPICS.items() if terms & words}


def url_topics(url):
    return topics(urlsplit(url).path)


def subtree(url, root):
    base = urlsplit(root).path.rstrip("/")
    path = urlsplit(url).path
    return not base or path == base or path.startswith(base + "/")


def path_variant(url):
    return origin(url), urlsplit(url).path


def query_keys(url):
    return tuple(sorted({key for key, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)}))


def is_asset(url):
    return bool(_ASSET.search(urlsplit(url).path))


def looks_like_sitemap(url):
    return "sitemap" in url_topics(url) and urlsplit(url).path.lower().endswith((".xml", ".gz"))


def exhibition_priority_allowed(url):
    """Exclude recognizable utility and archive destinations, never infer status from a URL."""
    return not any(_UTILITY_PATH.fullmatch(part) for part in urlsplit(url).path.casefold().split("/"))


def _label(text):
    return " ".join(text.casefold().split())


def _node_label(node):
    return _label(" ".join(node.xpath(f".//text()[{_EXHIBITION_VISIBLE}]")))


def _section_links(nodes, cards, headings, boundary=None):
    matches = []
    for node in nodes:
        if node in headings and (
            (boundary is not None and node.tag <= boundary) or _OTHER_STATUS.match(headings[node])
        ):
            return matches, True
        if node in cards:
            matches.append(node)
    return matches, False


def _heading_links(heading, cards, headings):
    # A heading may be wrapped separately from its cards. Use the nearest
    # enclosing group with following cards, never cross a peer heading or region.
    branch = heading
    for parent in heading.iterancestors():
        if parent.tag not in _GROUP_WRAPPERS:
            break
        following = (
            node for sibling in branch.itersiblings() for node in sibling.iter(*_HEADINGS, "a")
        )
        matches, ended = _section_links(following, cards, headings, heading.tag)
        if matches:
            return matches
        if ended or parent.tag in _SECTION_WRAPPERS or parent.get("role") in {"main", "region"} or parent.get("aria-label"):
            break
        branch = parent
    return ()


def _current_exhibition_links(text):
    """Recognize only explicit link labels and cards scoped to a labeled current list."""
    root = Selector(text=text, type="html").root
    headings = {
        node: _node_label(node)
        for node in root.xpath(
            f"//*[({' or '.join('self::' + tag for tag in _HEADINGS)}) and {_EXHIBITION_VISIBLE}"
            " and not(ancestor::a or ancestor::nav or ancestor::*[@role='navigation'])]"
        )
    }
    links = {}
    cards = set()
    for node in root.xpath(f"//a[@href and {_EXHIBITION_VISIBLE}]"):
        href = node.get("href")
        visible = _node_label(node)
        labels = (visible, _label(node.get("aria-label", "")), _label(node.get("title", "")))
        if any(_CURRENT_LANDING.fullmatch(label) for label in labels):
            links[href] = "landing"
            continue
        if not visible or any(_UTILITY_LINK.match(label) or _OTHER_STATUS.match(label) for label in labels):
            continue
        if any(_OTHER_STATUS.match(_label(region.get("aria-label", ""))) for region in node.iterancestors()):
            continue
        badges = {
            _node_label(child) for child in node.iterdescendants("label", "span", "strong", "small", "p")
        }
        exhibit = any(_EXHIBITION_BADGE.fullmatch(label) for label in (*labels, *badges))
        details = (match for label in labels if (match := _CURRENT_DETAIL.fullmatch(label)))
        if any(not _UTILITY_LINK.match(match[1] or match[2]) for match in details) or (
            exhibit and any(_STATUS_BADGE.fullmatch(label) for label in badges)
        ):
            links.setdefault(href, "detail")
        if not node.xpath("ancestor::nav | ancestor::*[@role='navigation']") and (
            exhibit or node.xpath("ancestor::li[ancestor::ul or ancestor::ol]")
        ):
            cards.add(node)
    for heading, label in headings.items():
        if _CURRENT_HEADING.fullmatch(label):
            for node in _heading_links(heading, cards, headings):
                links.setdefault(node.get("href"), "detail")
    for region in root.xpath(f"//*[@aria-label and {_EXHIBITION_VISIBLE}]"):
        if region.tag not in _LABELED_WRAPPERS and region.get("role") != "region":
            continue
        if _CURRENT_HEADING.fullmatch(_label(region.get("aria-label"))):
            matches, _ = _section_links(region.iter(*_HEADINGS, "a"), cards, headings)
            for node in matches:
                links.setdefault(node.get("href"), "detail")
    return links


@dataclass(frozen=True, slots=True)
class Link:
    href: str
    label: str
    api: bool = False
    exhibition_priority: Literal["landing", "detail"] | None = None

    @property
    def explicit(self):
        return topics(self.label) | ({"api"} if self.api else set())


class _Links(HTMLParser):
    def __init__(self, priorities=None):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.anchor = None
        self.hidden = None
        self.priorities = priorities or {}

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden = tag
        if tag not in {"a", "area", "link"} or self.hidden:
            return
        attributes = dict(attrs)
        href = attributes.get("href")
        if not href:
            return
        mime = (attributes.get("type") or "").lower().partition(";")[0].strip()
        api = mime.endswith(("/json", "+json")) or "iiif" in (attributes.get("rel") or "").lower().split()
        if tag == "link" and not api:
            return
        labels = [attributes.get("aria-label") or "", attributes.get("title") or ""]
        if tag == "a":
            self._end_anchor()
            self.anchor = href, labels, api
        else:
            self.links.append(Link(href, " ".join(labels), api))

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None
        elif tag == "a":
            self._end_anchor()

    def handle_data(self, data):
        if self.anchor is not None and not self.hidden:
            self.anchor[1].append(data)

    def _end_anchor(self):
        if self.anchor is not None:
            href, labels, api = self.anchor
            self.links.append(Link(href, " ".join(labels), api, self.priorities.get(href)))
            self.anchor = None

    def close(self):
        super().close()
        self._end_anchor()


def html_links(body, content_type, *, prioritize_current_exhibitions=False):
    header = Message()
    header["Content-Type"] = content_type
    try:
        text = body.decode(header.get_content_charset() or "utf-8-sig", errors="replace")
    except LookupError:
        text = body.decode("utf-8-sig", errors="replace")
    parser = _Links(_current_exhibition_links(text) if prioritize_current_exhibitions else None)
    parser.feed(text)
    parser.close()
    return parser.links


def json_links(body):
    try:
        document = json.loads(body)
    except (ValueError, RecursionError):
        return []
    links = []

    def add(value, label):
        if isinstance(value, str):
            links.append(Link(value, label, api=True))

    def records(value):
        return value if isinstance(value, list) else [value]

    for record, _ in iiif_documents(document, ""):
        if record["type"] == "Collection":
            for item in records(record.get("items")):
                if isinstance(item, dict) and item.get("type") in ("Collection", "Manifest"):
                    add(item.get("id"), item["type"])
        for resource in records(record.get("seeAlso")):
            if isinstance(resource, dict):
                mime = resource.get("format")
                if mime is None or isinstance(mime, str) and ("json" in mime.lower() or "xml" in mime.lower()):
                    add(resource.get("id"), "IIIF seeAlso")
    if is_omeka(document):
        for record, _ in unpack(document):
            if {"o:Item", "o:ItemSet"} & set(kinds(record)):
                add(record.get("@id"), "Omeka object")
                for member in records(record.get("o:items")) + records(record.get("o:item")):
                    add(member.get("@id") if isinstance(member, dict) else member, "Omeka object")
    return links


def sitemap_members(body):
    """Yield (is_document, location) for direct sitemap records only."""
    depth = 0
    root = None
    record = None
    record_tag = None
    is_document = False
    for event, element in iterparse(BytesIO(body), events=("start", "end"), forbid_dtd=True):
        name = element.tag.rsplit("}", 1)[-1]
        if event == "start":
            depth += 1
            if depth == 1:
                if name not in {"sitemapindex", "urlset"}:
                    raise ParseError("not a sitemap document")
                root = element
                is_document = name == "sitemapindex"
                record_tag = "sitemap" if is_document else "url"
            elif depth == 2:
                record = name == record_tag
            continue
        if depth == 3 and record and name == "loc" and element.text:
            if location := element.text.strip():
                yield is_document, location
        if depth == 2:
            root.remove(element)
        element.clear()
        depth -= 1


def _segment(value):
    if value.isascii() and value.isdecimal():
        return "{number}"
    if _UUID.fullmatch(value):
        return "{uuid}"
    return value


def family_key(url, *, sibling=False):
    pieces = urlsplit(url).path.split("/")
    if sibling:
        last = -1 if pieces[-1] else -2
        pieces[last] = "{slug}"
    path = "/".join(map(_segment, pieces))
    keys = query_keys(url)
    suffix = "?" + "&".join(quote(key, safe="") for key in keys) if keys else ""
    return origin(url) + path + suffix


def group_pages(candidates, listings):
    """Return provisional family keys and the observed listing behind any slug grouping."""
    groups = {url: (family_key(url), None) for url in sorted(candidates)}
    for listing, links in sorted(listings.items()):
        siblings = defaultdict(set)
        for url in links:
            if url not in groups:
                continue
            path = urlsplit(url).path.rstrip("/")
            slug = path.rpartition("/")[2]
            if slug and slug == _segment(slug):
                siblings[family_key(url, sibling=True)].add(url)
        for key, urls in siblings.items():
            if len({urlsplit(url).path.rstrip("/").rpartition("/")[2] for url in urls}) < 3:
                continue
            for url in urls:
                if groups[url][1] is None:
                    groups[url] = key, listing
    return groups


def select_samples(source_id, groups, recognized, family_limit, samples_per_family):
    """Choose families with exploration slots, then schedule them round-robin."""
    def rank(url):
        return hashlib.sha256((source_id + url).encode()).digest(), url

    members = defaultdict(list)
    for url, (family, _) in groups.items():
        members[family].append(url)
    for urls in members.values():
        urls.sort(key=rank)
    known = []
    other = []
    for key in sorted(members, key=lambda key: (rank(members[key][0]), key)):
        (known if any(url in recognized for url in members[key]) else other).append(key)
    reserve = family_limit // 4
    selected_known = known[: family_limit - reserve]
    selected_other = other[:reserve]
    remaining = family_limit - len(selected_known) - len(selected_other)
    if remaining and len(selected_known) < len(known):
        selected_known.extend(known[len(selected_known): len(selected_known) + remaining])
    remaining = family_limit - len(selected_known) - len(selected_other)
    selected_other.extend(other[len(selected_other): len(selected_other) + remaining])
    selected = selected_known + selected_other
    return [
        {"url": members[key][index], "family_key": key}
        for index in range(min(samples_per_family, max((len(members[key]) for key in selected), default=0)))
        for key in selected
        if index < len(members[key])
    ]

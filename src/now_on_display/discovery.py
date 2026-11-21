"""Extract observed links, stream sitemap members, and freeze family samples."""

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from email.message import Message
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import parse_qsl, quote, urlsplit

from defusedxml.ElementTree import iterparse
from xml.etree.ElementTree import ParseError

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


@dataclass(frozen=True, slots=True)
class Link:
    href: str
    label: str
    api: bool = False

    @property
    def explicit(self):
        return topics(self.label) | ({"api"} if self.api else set())


class _Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.anchor = None
        self.hidden = None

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
            self.links.append(Link(href, " ".join(labels), api))
            self.anchor = None

    def close(self):
        super().close()
        self._end_anchor()


def html_links(body, content_type):
    header = Message()
    header["Content-Type"] = content_type
    try:
        text = body.decode(header.get_content_charset() or "utf-8-sig", errors="replace")
    except LookupError:
        text = body.decode("utf-8-sig", errors="replace")
    parser = _Links()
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

"""Extract observed links, stream sitemap members, and freeze family samples."""

import hashlib
import json
import math
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from email.message import Message
from html.parser import HTMLParser
from io import BytesIO
from typing import Literal
from urllib.parse import parse_qsl, quote, urlsplit

from defusedxml.ElementTree import iterparse
from xml.etree.ElementTree import ParseError
from parsel import Selector

from .adapters import iiif_documents, is_omeka, kinds, unpack
from .urls import origin

_TOPICS = {
    "collection": {
        "collection", "collections", "catalogue", "catalog",
        "sammlung", "sammlungen", "collectie", "collecties",
        "coleccion", "colecciones", "collezione", "collezioni",
        "samling", "samlingar", "kokoelma", "kokoelmat",
        "zbiory", "kolekcja", "sbirky", "krajuma", "kolekcija",
    },
    "exhibition": {
        "exhibition", "exhibitions", "exhibit", "exhibits",
        "ausstellung", "ausstellungen", "exposition", "expositions",
        "tentoonstelling", "tentoonstellingen", "exposicion", "exposiciones",
        "mostra", "mostre", "utstallning", "utstallningar",
        "udstilling", "udstillinger", "nayttely", "nayttelyt",
        "wystawa", "wystawy", "vystava", "vystavy",
        "izstade", "izstades", "paroda", "parodos", "kiallitas", "expozitii",
    },
    "object": {
        "artwork", "artworks", "object", "objects", "works",
        "werk", "werke", "kunstwerk", "kunstwerke",
        "oeuvre", "oeuvres", "kunstwerken",
        "obra", "obras", "opera", "opere",
        "konstverk", "teos", "teokset", "dziela", "dielo", "darbi",
    },
    "api": {
        "api", "iiif", "omeka", "json", "jsonapi", "graphql",
        "opendata", "oai", "rss", "atom", "feed", "feeds",
    },
    "visit": {
        "visit", "visiting",
        "besuch", "besuchen", "visiter", "visite",
        "bezoek", "bezoeken", "visita", "visitar",
        "besok", "vierailu", "zwiedzanie", "apmeklejums",
    },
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


_FOLD_CHARS = str.maketrans({"œ": "oe", "æ": "ae", "ß": "ss", "ø": "o", "ł": "l"})


def _fold(text):
    lowered = text.lower().translate(_FOLD_CHARS)
    decomposed = unicodedata.normalize("NFKD", lowered)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def topics(text):
    words = set(_WORDS.findall(_fold(text)))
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
    in_nav: bool = False
    rel: str = ""
    hreflang: str | None = None
    feed: bool = False

    @property
    def explicit(self):
        return topics(self.label) | ({"api"} if self.api or self.feed else set())


_FEED_MIMES = {
    "application/rss+xml", "application/atom+xml", "application/feed+json", "application/rdf+xml",
}


class _Links(HTMLParser):
    def __init__(self, priorities=None):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.anchor = None
        self.hidden = None
        self.nav_depth = 0
        self.priorities = priorities or {}

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden = tag
        if tag in {"nav", "header"}:
            self.nav_depth += 1
        elif tag in {"main", "article", "footer"}:
            self.nav_depth = 0
        if tag not in {"a", "area", "link"} or self.hidden:
            return
        attributes = dict(attrs)
        href = attributes.get("href")
        if not href:
            return
        rel = (attributes.get("rel") or "").lower()
        rels = set(rel.split())
        mime = (attributes.get("type") or "").lower().partition(";")[0].strip()
        feed = mime in _FEED_MIMES
        api = (
            mime.endswith(("/json", "+json"))
            or "iiif" in rels
            or "https://api.w.org/" in rels
            or feed
        )
        hreflang = (attributes.get("hreflang") or "").strip().lower() or None
        if tag == "link" and not (api or (hreflang and "alternate" in rels) or "next" in rels):
            return
        labels = [attributes.get("aria-label") or "", attributes.get("title") or ""]
        if tag == "a":
            self._end_anchor()
            self.anchor = href, labels, api, self.nav_depth > 0, rel, hreflang, feed
        else:
            self.links.append(Link(
                href, " ".join(labels), api, in_nav=self.nav_depth > 0,
                rel=rel, hreflang=hreflang, feed=feed,
            ))

    def handle_endtag(self, tag):
        if tag == self.hidden:
            self.hidden = None
        elif tag in {"nav", "header"} and self.nav_depth > 0:
            self.nav_depth -= 1
        elif tag == "a":
            self._end_anchor()

    def handle_data(self, data):
        if self.anchor is not None and not self.hidden:
            self.anchor[1].append(data)

    def _end_anchor(self):
        if self.anchor is not None:
            href, labels, api, in_nav, rel, hreflang, feed = self.anchor
            self.links.append(Link(
                href, " ".join(labels), api, self.priorities.get(href),
                in_nav=in_nav, rel=rel, hreflang=hreflang, feed=feed,
            ))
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
        rtype = record.get("type") or record.get("@type")
        if rtype in ("Collection", "sc:Collection"):
            for key in ("items", "manifests", "collections"):
                for item in records(record.get(key)):
                    if isinstance(item, dict) and (item.get("type") or item.get("@type")) in (
                        "Collection", "Manifest", "sc:Collection", "sc:Manifest",
                    ):
                        add(item.get("id") or item.get("@id"), item.get("type") or item.get("@type"))
        for resource in records(record.get("seeAlso")):
            if isinstance(resource, dict):
                mime = resource.get("format")
                if mime is None or isinstance(mime, str) and ("json" in mime.lower() or "xml" in mime.lower()):
                    add(resource.get("id") or resource.get("@id"), "IIIF seeAlso")
    if is_omeka(document):
        for record, _ in unpack(document):
            if {"o:Item", "o:ItemSet"} & set(kinds(record)):
                add(record.get("@id"), "Omeka object")
                for member in records(record.get("o:items")) + records(record.get("o:item")):
                    add(member.get("@id") if isinstance(member, dict) else member, "Omeka object")
    return links


def sitemap_members(body, *, allow_truncated=False):
    """Yield (is_document, location) for sitemap XML, RSS, or Atom feeds."""
    depth = 0
    root = None
    root_name = None
    record = None
    record_tag = None
    is_document = False
    try:
        for event, element in iterparse(BytesIO(body), events=("start", "end"), forbid_dtd=True):
            name = element.tag.rsplit("}", 1)[-1]
            if event == "start":
                depth += 1
                if depth == 1:
                    if name not in {"sitemapindex", "urlset", "rss", "feed"}:
                        raise ParseError("not a sitemap document")
                    root = element
                    root_name = name
                    is_document = name == "sitemapindex"
                    record_tag = {
                        "sitemapindex": "sitemap", "urlset": "url",
                        "rss": "item", "feed": "entry",
                    }[name]
                elif root_name in {"sitemapindex", "urlset"} and depth == 2:
                    record = name == record_tag
                elif root_name == "rss" and depth == 3:
                    record = name == "item"
                elif root_name == "feed" and depth == 2:
                    record = name == "entry"
                elif root_name == "feed" and depth == 3 and record and name == "link":
                    rel = (element.attrib.get("rel") or "alternate").lower()
                    if rel in {"alternate", ""} and (href := (element.attrib.get("href") or "").strip()):
                        yield False, href
                continue
            if root_name in {"sitemapindex", "urlset"} and depth == 3 and record and name == "loc" and element.text:
                if location := element.text.strip():
                    yield is_document, location
            elif root_name == "rss" and depth == 4 and record and name == "link" and element.text:
                if location := element.text.strip():
                    yield False, location
            if (root_name == "rss" and depth == 3) or (root_name != "rss" and depth == 2):
                if root is not None and root_name != "rss":
                    root.remove(element)
            element.clear()
            depth -= 1
    except ParseError:
        if not (allow_truncated and root_name in {"sitemapindex", "urlset", "rss", "feed"}):
            raise


_HEX_ID = re.compile(r"^[0-9a-f]{8,}$", re.I)
_SLUG_HEX = re.compile(r"^(.+?)(--|[-_])([0-9a-f]{8,})$", re.I)
_YEAR = re.compile(r"^(?:19|20)\d{2}$")
_DATE = re.compile(r"^\d{4}-\d{2}(?:-\d{2})?$")
_ISO_LOCALES = frozenset({
    "en", "fr", "de", "nl", "es", "it", "sv", "da", "fi", "pl", "lv", "lt",
    "pt", "cs", "hu", "ro", "el", "et", "sk", "sl", "bg", "hr", "ga", "mt",
})
_SITEMAP_HIGH_SIGNAL = (
    "exhibition", "collection", "artwork", "object", "work", "show", "ausstellung",
    "sammlung", "exposition", "tentoonstelling", "mostra", "page", "main",
)
_SITEMAP_LOW_SIGNAL = (
    "post", "news", "blog", "press", "author", "tag", "category", "attachment",
    "product", "shop", "store", "media", "video", "audio", "user", "archive",
)


def sitemap_priority(url: str) -> tuple[int, str]:
    """Order child sitemaps structurally: exhibitions/collections before blog/tag noise."""
    folded = _fold(urlsplit(url).path)
    if any(tok in folded for tok in _SITEMAP_HIGH_SIGNAL):
        return (0, url)
    if any(tok in folded for tok in _SITEMAP_LOW_SIGNAL):
        return (2, url)
    return (1, url)


def _segment(value):
    if value.isascii() and value.isdecimal():
        return "{number}"
    if _UUID.fullmatch(value):
        return "{uuid}"
    return value


def _smart_segment(value):
    if value.isascii() and value.isdecimal():
        return "{number}"
    if _UUID.fullmatch(value):
        return "{uuid}"
    if _DATE.fullmatch(value):
        return "{date}"
    if _YEAR.fullmatch(value):
        return "{year}"
    if _HEX_ID.fullmatch(value):
        return "{hex_id}"
    if match := _SLUG_HEX.fullmatch(value):
        return "{slug}" + match.group(2) + "{hex_id}"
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


def cluster_families(candidates, listings, nav_urls=()):
    """Structural trie-based URL clustering across all discovered URLs (sitemap + HTML + API)."""
    nav_set = set(nav_urls)
    parsed = {}
    locale_groups = defaultdict(set)
    for url in sorted(candidates):
        parts = urlsplit(url)
        raw_segs = [seg for seg in parts.path.split("/") if seg]
        norm_segs = [_smart_segment(seg) for seg in raw_segs]
        trailing = "/" if len(raw_segs) > 0 and parts.path.endswith("/") else ""
        keys = query_keys(url)
        q_suffix = "?" + "&".join(quote(k, safe="") for k in keys) if keys else ""
        base_origin = origin(url)
        locale = norm_segs[0].lower() if norm_segs and norm_segs[0].lower() in _ISO_LOCALES else None
        if locale:
            locale_groups[(base_origin, tuple(norm_segs[1:]), q_suffix)].add(locale)
        parsed[url] = {
            "origin": base_origin,
            "segs": norm_segs,
            "trailing": trailing,
            "q_suffix": q_suffix,
            "keys": keys,
            "locale": locale,
            "is_nav": url in nav_set,
        }

    # Merge leading locale prefixes when >=2 distinct locales share either the exact
    # remaining path OR the immediate post-locale section (e.g. /en/exhibitions/* & /fr/exhibitions/*).
    section_locales = defaultdict(set)
    for info in parsed.values():
        if info["locale"] and len(info["segs"]) >= 2:
            section_locales[(info["origin"], info["segs"][1])].add(info["locale"])
    merged_locale_keys = {
        key for key, locs in locale_groups.items() if len(locs) >= 2
    }
    merged_sections = {
        key for key, locs in section_locales.items() if len(locs) >= 2
    }
    for info in parsed.values():
        if not info["locale"]:
            continue
        exact_hit = (info["origin"], tuple(info["segs"][1:]), info["q_suffix"]) in merged_locale_keys
        section_hit = len(info["segs"]) >= 2 and (info["origin"], info["segs"][1]) in merged_sections
        if exact_hit or section_hit:
            info["segs"] = ["{locale}", *info["segs"][1:]]

    nav_prefixes: set[tuple[str, tuple[str, ...]]] = {
        (info["origin"], tuple(info["segs"]))
        for info in parsed.values()
        if info["is_nav"] and info["segs"]
    }

    # Top-down prefix-tree fanout collapsing across all path depths.
    max_depth = max((len(info["segs"]) for info in parsed.values()), default=0)
    for depth_idx in range(max_depth):
        buckets = defaultdict(list)
        for url, info in parsed.items():
            if len(info["segs"]) > depth_idx:
                buckets[(info["origin"], tuple(info["segs"][:depth_idx]))].append((url, info))
        for _prefix, items in buckets.items():
            # Protect root sections, post-locale sections, topic words, and nav hubs;
            # apply a higher threshold to non-leaf directories so distinct site sections stay separate.
            eligible_leaves: list[dict] = []
            eligible_dirs: list[dict] = []
            leaf_segs: set[str] = set()
            dir_segs: set[str] = set()
            for _url, info in items:
                seg = info["segs"][depth_idx]
                if seg.startswith("{"):
                    continue
                is_leaf = len(info["segs"]) == depth_idx + 1
                prefix_key = (info["origin"], tuple(info["segs"][: depth_idx + 1]))
                if (
                    depth_idx == 0
                    or (depth_idx == 1 and info["locale"] is not None)
                    or bool(topics(seg))
                    or prefix_key in nav_prefixes
                    or (info["is_nav"] and is_leaf)
                ):
                    continue
                if is_leaf:
                    leaf_segs.add(seg)
                    eligible_leaves.append(info)
                else:
                    dir_segs.add(seg)
                    eligible_dirs.append(info)
            if len(leaf_segs) >= 3:
                for info in eligible_leaves:
                    info["segs"][depth_idx] = "{slug}"
            if len(dir_segs) >= 10:
                for info in eligible_dirs:
                    info["segs"][depth_idx] = "{slug}"

    # Re-evaluate leading locale merging after structural {slug} collapsing so
    # multilingual template families like /en/exhibitions/{slug} and /fr/exhibitions/{slug} unite.
    post_locale_groups = defaultdict(set)
    for info in parsed.values():
        if info["locale"]:
            post_locale_groups[(info["origin"], tuple(info["segs"][1:]), info["q_suffix"])].add(info["locale"])
    merged_post_locales = {
        key for key, locs in post_locale_groups.items() if len(locs) >= 2
    }
    for info in parsed.values():
        if info["locale"] and (info["origin"], tuple(info["segs"][1:]), info["q_suffix"]) in merged_post_locales:
            info["segs"] = ["{locale}", *info["segs"][1:]]

    # Provenance lookup: link each URL to a parent listing if one observed it, else trie fanout.
    parent_of = {}
    for listing, links in sorted(listings.items()):
        for url in links:
            parent_of.setdefault(url, listing)

    groups = {}
    family_meta = {}
    for url, info in parsed.items():
        path = "/" + "/".join(info["segs"]) + (info["trailing"] if info["segs"] else "")
        key = info["origin"] + path + info["q_suffix"]
        provenance = parent_of.get(url)
        if provenance is None and "{slug}" in info["segs"]:
            provenance = "trie_fanout"
        groups[url] = (key, provenance)
        meta = family_meta.setdefault(key, {
            "url_count": 0, "locales": set(), "depth": len(info["segs"]),
            "query_keys": list(info["keys"]), "sample_examples": [],
        })
        meta["url_count"] += 1
        if info["locale"]:
            meta["locales"].add(info["locale"])
        if len(meta["sample_examples"]) < 3:
            meta["sample_examples"].append(url)
    for meta in family_meta.values():
        meta["locales"] = sorted(meta["locales"])
    return groups, family_meta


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


def select_adaptive_samples(
    source_id, groups, family_meta, recognized, nav_urls, api_urls, family_limit, samples_per_family,
    *, contrastive_top_k: int = 3, contrastive_samples: int | None = None,
):
    """Rank families by structural signal & cardinality, reserve exploration, schedule round-robin."""
    def url_rank(url):
        return hashlib.sha256((source_id + url).encode()).digest(), url

    members = defaultdict(list)
    for url, (family, _) in groups.items():
        members[family].append(url)
    for urls in members.values():
        urls.sort(key=url_rank)

    nav_set = set(nav_urls)
    api_set = set(api_urls)

    def family_score(key):
        urls = members[key]
        meta = family_meta.get(key, {})
        has_api = any(u in api_set for u in urls)
        has_topic = any(u in recognized for u in urls)
        has_nav = any(u in nav_set for u in urls)
        cardinality = math.log1p(meta.get("url_count", len(urls)))
        # Higher priority tuple -> sorted ascending via negative scores.
        return (
            -int(has_api),
            -int(has_topic),
            -int(has_nav),
            -round(cardinality, 4),
            url_rank(urls[0]),
            key,
        )

    known = sorted(
        (k for k in members if any(u in recognized or u in api_set or u in nav_set for u in members[k])),
        key=family_score,
    )
    other = sorted(
        (k for k in members if k not in set(known)),
        key=lambda k: (-round(math.log1p(family_meta.get(k, {}).get("url_count", len(members[k]))), 4), url_rank(members[k][0]), k),
    )
    reserve = max(2, family_limit // 4) if family_limit >= 4 else family_limit // 4
    selected_known = known[: max(0, family_limit - reserve)]
    selected_other = other[:reserve]
    remaining = family_limit - len(selected_known) - len(selected_other)
    if remaining and len(selected_known) < len(known):
        selected_known.extend(known[len(selected_known): len(selected_known) + remaining])
    remaining = family_limit - len(selected_known) - len(selected_other)
    if remaining:
        selected_other.extend(other[len(selected_other): len(selected_other) + remaining])
    selected = selected_known + selected_other

    # Contrastive sampling: allocate extra samples on the top high-priority families only when
    # explicitly requested via contrastive_samples, otherwise respect samples_per_family ceiling.
    per_family_cap: dict[str, int] = {}
    if samples_per_family >= 3 and contrastive_samples is not None:
        top_contrastive = {
            k for k in selected_known if len(members[k]) >= 2
        }
        top_contrastive_list = [k for k in selected_known if k in top_contrastive][:contrastive_top_k]
        top_set = set(top_contrastive_list)
        high_cap = max(samples_per_family, contrastive_samples)
        low_cap = min(samples_per_family, 2)
        for key in selected:
            per_family_cap[key] = high_cap if key in top_set else low_cap
    elif samples_per_family >= 3:
        top_set = {
            k for k in [k for k in selected_known if len(members[k]) >= 2][:contrastive_top_k]
        }
        low_cap = min(samples_per_family, 2)
        for key in selected:
            per_family_cap[key] = samples_per_family if key in top_set else low_cap
    else:
        for key in selected:
            per_family_cap[key] = samples_per_family

    max_rounds = max(
        (min(per_family_cap[key], len(members[key])) for key in selected),
        default=0,
    )
    return [
        {"url": members[key][index], "family_key": key}
        for index in range(max_rounds)
        for key in selected
        if index < min(per_family_cap[key], len(members[key]))
    ]

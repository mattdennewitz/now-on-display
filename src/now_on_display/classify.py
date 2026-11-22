"""Classify the bytes of one captured response without executing or fetching anything."""

from collections import defaultdict
from datetime import date
from email.message import Message

from html5lib import HTMLParser, getTreeBuilder
from scrapy import Selector

from .adapters import (
    EXCLUDED,
    NAVIGATION,
    NON_CONTENT,
    Findings,
    html_documents,
    html_links,
    iiif_documents,
    is_omeka,
    json_value,
    parse_html,
    parse_iiif,
    parse_omeka,
    parse_schema,
)
from .models import Claim, Classification

CLASSIFIER_VERSION = "1.3.0"
ADAPTER_VERSION = "4"

_MAIN_LANDMARKS = '//main[not(@role) or @role="main"] | //*[@role="main" and not(self::main)]'


def _html_selector(text: str, mime: str) -> Selector:
    html = Selector(text=text, type="html")
    if mime != "text/html":
        return html
    landmarks = [node for node in html.xpath(_MAIN_LANDMARKS) if not node.xpath(NON_CONTENT)]
    if len(landmarks) != 1 or not landmarks[0].xpath(NAVIGATION):
        return html
    # A malformed end tag can leave a main landmark under nav in libxml's
    # recovery tree. Require the HTML5 tree to put that same landmark outside
    # chrome; it is not permission to inspect the contents of navigation.
    repaired = Selector(
        root=HTMLParser(tree=getTreeBuilder("lxml"), namespaceHTMLElements=False).parse(text, scripting=True).getroot(),
        type="html",
    )
    visible = [node for node in repaired.xpath(_MAIN_LANDMARKS) if not node.xpath(EXCLUDED)]
    if len(visible) == 1:
        old, new = landmarks[0], visible[0]
        title = "normalize-space(string((.//h1)[1]))"
        if (old.root.tag == new.root.tag and all(old.attrib.get(attr) == new.attrib.get(attr) for attr in ("id", "role"))
                and old.xpath(title).get() == new.xpath(title).get()):
            return repaired
    return html


def _overlap(left: Claim, right: Claim) -> bool:
    return max(left.start_date or date.min, right.start_date or date.min) <= min(
        left.end_date or date.max, right.end_date or date.max,
    )


def _opposed(left: Claim, right: Claim) -> bool:
    assertions = {left.assertion_type, right.assertion_type}
    if assertions == {"on_view", "not_on_view"}:
        return not left.venue or not right.venue or left.venue.casefold() == right.venue.casefold()
    if "online_only" in assertions and assertions & {"on_view", "exhibition"}:
        return any(claim.physical and claim.assertion_type != "online_only" for claim in (left, right))
    return False


def _preserve_conflicts(claims: list[Claim]) -> list[Claim]:
    unique: dict[tuple, Claim] = {}
    subjects: dict[tuple, list[tuple]] = defaultdict(list)
    for claim in claims:
        key = tuple(claim)
        if key not in unique:
            unique[key] = claim
            subjects[(claim.subject, claim.subject_type)].append(key)
    conflicted = set()
    for keys in subjects.values():
        for index, left in enumerate(keys):
            for right in keys[index + 1:]:
                if _opposed(unique[left], unique[right]) and _overlap(unique[left], unique[right]):
                    conflicted.update((left, right))
    return [claim.model_copy(update={"assertion_type": "contradictory", "conflicting_assertion": claim.assertion_type})
            if key in conflicted else claim for key, claim in unique.items()]


def classify(url: str, body: bytes, content_type: str) -> Classification:
    findings = Findings(url)
    message = Message()
    message["Content-Type"] = content_type or "application/octet-stream"
    mime = message.get_content_type()
    html = None
    discovered_omeka = False
    adapters: set[str] = set()
    documents = []
    if mime.endswith("/json") or mime.endswith("+json"):
        value = json_value(body)
        if value is not None:
            documents.append((value, ""))
    elif mime in {"text/html", "application/xhtml+xml"}:
        encoding = message.get_content_charset() or "utf-8-sig"
        try:
            text = body.decode(encoding, errors="replace")
        except LookupError:
            text = body.decode("utf-8-sig", errors="replace")
        html = _html_selector(text.replace("\x00", "\ufffd"), mime)
        discovered_omeka, objects, exhibitions = html_links(findings, html)
        documents.extend(html_documents(html))
        if discovered_omeka:
            adapters.add("omeka-s")
    for value, path in documents:
        iiif = list(iiif_documents(value, path))
        omeka = discovered_omeka or is_omeka(value)
        if iiif:
            adapters.add("iiif-3")
            for record, record_path in iiif:
                parse_iiif(findings, record, record_path)
        if omeka:
            adapters.add("omeka-s")
            parse_omeka(findings, value, path)
        if not iiif:
            parse_schema(findings, value, path)
    if html is not None:
        parse_html(findings, html, objects, exhibitions, documents)
    page_types = findings.page_types
    if page_types & {"object_detail", "exhibition_detail", "collection_index", "exhibition_index"}:
        page_types.discard("visit_location")
    if len(adapters) > 1:
        adapter = "mixed"
    elif adapters:
        adapter = next(iter(adapters))
    else:
        adapter = "generic-jsonld" if documents else "generic-html" if html is not None else "generic"
    return Classification(
        page_type=next(iter(page_types)) if len(page_types) == 1 else "unknown",
        method="adapter" if adapters else "heuristic",
        adapter=adapter,
        adapter_version=ADAPTER_VERSION,
        evidence=list(findings.evidence.values()),
        evidence_fields=sorted({item.field for item in findings.evidence.values()}),
        linked_candidate_urls=sorted(findings.links),
        claims=_preserve_conflicts(findings.claims),
    )

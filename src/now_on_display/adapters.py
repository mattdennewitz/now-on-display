"""Deterministic snapshot parsers; observed links are candidates, never requests."""

from __future__ import annotations

import json
import re
from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

from scrapy import Selector

from .models import AssertionType, Claim, Evidence, EvidenceField, PageType, SubjectType
from .urls import origin

OMEKA_CONTEXT = re.compile(r"^https?://(?:www\.)?omeka\.org/s/vocabs/o(?:[/#]|$)")
IIIF_CONTEXT = {"http://iiif.io/api/presentation/3/context.json", "https://iiif.io/api/presentation/3/context.json"}
SCHEMA = re.compile(r"^(?:https?://schema\.org[/#]|schema:)")
OMEKA_API = re.compile(r"(?:^|/)api/(?:items|item_sets)(?:/|$)", re.I)
CANDIDATE = re.compile(r"\b(?:collections?|artworks?|objects?|exhibitions?|exhibits?|visit|iiif|omeka|api|sitemap)\b", re.I)
OBJECT_LINK = re.compile(r"\b(?:objects?|artworks?|works|items)\b", re.I)
EXHIBITION_LINK = re.compile(r"\b(?:exhibitions?|exhibits?)\b", re.I)
PHYSICAL_VENUE = re.compile(r"\b(?:gallery|galleries|museum|room|hall|pavilion|building|floor|wing|lobby|courtyard|atrium)\b", re.I)
NONPHYSICAL = re.compile(r"\b(?:online|virtual|digit(?:al|ally|ized)|website|off[- ]?site)\b", re.I)
ONLINE_ONLY = re.compile(
    r"(?:online[- ]only(?: exhibition)?|only online|virtual[- ]only|exclusively online|digital[- ]only|"
    r"(?:available|on view) (?:only|exclusively) online|only available online|on view online only)[.!]?", re.I,
)
STATUS = re.compile(
    r"(?:(?:currently|now)\s+)?(?P<negative>not\s+(?:currently\s+)?|no longer\s+)?"
    r"(?:on\s+(?:public\s+)?(?:view|display)|off\s+(?:view|display))"
    r"(?:\s+(?:in|at)\s+(?P<venue>[^\n.!?;]+?))?(?:\s+at this time)?[.!]?", re.I,
)
NON_LOCATION = re.compile(
    r"\b(?:formerly|previously|until|through|today|tomorrow|from|between|during|next|closes?|closed|"
    r"opening|not|unless|except|may|might|instead|permitting|subject to|as of|but|on view|on display)\b|\b[0-9]{4}\b",
    re.I,
)
ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T.+)?\Z")
ARTWORK_TYPES = {"VisualArtwork", "Sculpture", "Painting", "Photograph", "Drawing"}
EXHIBITION_TYPES = {"ExhibitionEvent", "Exhibition"}
PLACE_TYPES = {"Place", "Museum", "ArtGallery", "CivicStructure", "TouristAttraction"}
ORGANIZATION_TYPES = {"Organization", "Museum", "ArtGallery", "LocalBusiness", "NGO", "EducationalOrganization"}
INSTITUTION_NAME = re.compile(
    r"\b(?:museum|gallery|galleries|archive|institute|institution|foundation|university|library|"
    r"centre|center|society|trust|association|collective|council|school)\b", re.I,
)
DISPLAY_KEYS = ("displayStatus", "onViewStatus", "onView", "display_status", "on_view_status")
WORK_KEYS = ("workFeatured", "workPresented", "featuredArtwork", "exhibitedArtwork", "exhibitedWorks")
IDENTIFIER_LABELS = {"accession", "accession no", "accession number", "catalogue number", "catalog number", "object id", "object number", "identifier"}
STATUS_LABELS = {"display status", "current display status", "on view status", "exhibition status", "on view", "on display"}
VENUE_LABELS = {"venue", "display location", "gallery location", "physical location"}


@dataclass(frozen=True, slots=True)
class Citation:
    text: str
    location: str


@dataclass(slots=True)
class Findings:
    url: str
    page_types: set[PageType] = field(default_factory=set)
    evidence: dict[tuple, Evidence] = field(default_factory=dict)
    links: set[str] = field(default_factory=set)
    claims: list[Claim] = field(default_factory=list)

    def cite(self, field: EvidenceField, citation: Citation | None, subject: str | None = None) -> None:
        if citation is None:
            return
        key = (field, citation.text, citation.location, subject)
        if key not in self.evidence:
            self.evidence[key] = Evidence(field=field, quote=citation.text, location=citation.location, subject=subject)

    def link(self, citation: Citation, *, evidence: bool = True) -> str | None:
        target = citation.text.strip()
        if not target or target.startswith("#"):
            return None
        try:
            absolute = urljoin(self.url, target)
            parts = urlsplit(absolute)
            if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
                return None
        except ValueError:
            return None
        if absolute == self.url:
            return None
        self.links.add(absolute)
        if evidence:
            self.cite("pagination_or_object_links", citation)
        return absolute

    def claim(
        self, subject: str, subject_type: SubjectType, assertion: AssertionType, cite: Citation,
        context: ClaimContext, *, physical: bool, venue: str | None = None,
    ) -> None:
        if context.invalid_dates:
            return
        self.claims.append(Claim(
            subject=subject, subject_type=subject_type, assertion_type=assertion,
            venue=venue, start_date=context.start, end_date=context.end, quote=cite.text,
            location=cite.location, institution=context.institution, physical=physical,
        ))


@dataclass(frozen=True, slots=True)
class ClaimContext:
    venue: Citation | None = None
    start: date | None = None
    end: date | None = None
    institution: str | None = None
    online: bool = False
    invalid_dates: bool = False


def clean(text: str) -> str:
    return " ".join(text.split())


def label_key(text: str) -> str:
    return clean(text).casefold().strip(" .:")


def text_date(citation: Citation) -> date | None:
    if not ISO_DATE.fullmatch(citation.text.strip()):
        return None
    text = citation.text.strip()
    try:
        return datetime.fromisoformat(text).date() if "T" in text else date.fromisoformat(text)
    except ValueError:
        return None


def claim_context(
    findings: Findings, subject: str, starts: Iterable[Citation], ends: Iterable[Citation],
    venue: Citation | None, institution: str | None = None, *, online: bool = False,
) -> ClaimContext:
    def bound(quotes: Iterable[Citation]) -> tuple[date | None, bool]:
        parsed = set()
        for quote in quotes:
            findings.cite("exhibition_dates", quote, subject)
            parsed.add(text_date(quote))
        if len(parsed) > 1 or None in parsed:
            return None, True
        return next(iter(parsed), None), False

    if not online:
        findings.cite("physical_location", venue, subject)
    first, bad_start = bound(starts)
    last, bad_end = bound(ends)
    invalid = bad_start or bad_end or (first is not None and last is not None and first > last)
    return ClaimContext(venue, first, last, institution, online, invalid)


def status_claim(
    findings: Findings, subject: str, subject_type: SubjectType, citation: Citation, context: ClaimContext,
    *, bound_statement: str | None = None, tense: str = "is",
) -> None:
    status = clean(citation.text) if bound_statement is None else bound_statement
    if (tense == "was" and context.end is None) or (tense == "will be" and context.start is None):
        return
    if ONLINE_ONLY.fullmatch(status):
        findings.cite("explicit_display_status", citation, subject)
        findings.claim(subject, subject_type, "online_only", citation, context, physical=False)
        return
    match = STATUS.fullmatch(status)
    if not match:
        return
    findings.cite("explicit_display_status", citation, subject)
    venue_text = match.group("venue")
    if venue_text and (NONPHYSICAL.search(venue_text) or NON_LOCATION.search(venue_text)):
        return
    venue = clean(context.venue.text) if context.venue else None
    if venue_text and PHYSICAL_VENUE.search(venue_text):
        venue = venue_text
        findings.cite("physical_location", citation, subject)
    elif venue_text or context.online:
        return
    negative = bool(match.group("negative")) or bool(re.search(r"\boff\s+(?:view|display)\b", status, re.I))
    findings.claim(subject, subject_type, "not_on_view" if negative else "on_view", citation, context,
                   physical=venue is not None, venue=venue)


def pointer(path: str, key: str | int) -> str:
    return path + "/" + str(key).replace("~", "~0").replace("/", "~1")


def values(value: Any, path: str):
    if isinstance(value, list):
        for index, member in enumerate(value):
            yield member, pointer(path, index)
    elif value is not None:
        yield value, path


def citation(value: Any, path: str) -> Citation | None:
    if isinstance(value, dict):
        return citation(value.get("@value"), pointer(path, "@value"))
    if isinstance(value, (str, int)) and not isinstance(value, bool) and str(value).strip():
        return Citation(str(value), path)
    return None


def prop(record: dict, path: str, *names: str) -> Citation | None:
    for name in names:
        for value, subpath in values(record.get(name), pointer(path, name)):
            result = citation(value, subpath)
            if result:
                return result
    return None


def prop_values(record: dict, path: str, names: tuple[str, ...]):
    for name in names:
        yield from values(record.get(name), pointer(path, name))


def prop_quotes(record: dict, path: str, names: tuple[str, ...]):
    for value, subpath in prop_values(record, path, names):
        quote = citation(value, subpath)
        if quote is not None:
            yield quote


def kinds(record: dict) -> set[str]:
    return {SCHEMA.sub("", item) for name in ("@type", "type") for item, _ in values(record.get(name), "")
            if isinstance(item, str)}


def is_exhibition(record: dict, name: Citation | None) -> bool:
    record_types = kinds(record)
    return bool(record_types & EXHIBITION_TYPES or (
        "Event" in record_types and name and EXHIBITION_LINK.search(name.text)
    ))


def unpack(value: Any, path: str = ""):
    """Top-level page records, including graph, explicit main entity and API arrays."""
    pending = deque(values(value, path))
    while pending:
        record, subpath = pending.popleft()
        if not isinstance(record, dict):
            continue
        yield record, subpath
        pending.extend(prop_values(record, subpath, ("@graph", "mainEntity")))


def contexts(value: Any):
    for record, _ in unpack(value):
        yield from (item for item, _ in values(record.get("@context"), ""))


def is_omeka(value: Any) -> bool:
    return any(
        isinstance(context, str) and bool(OMEKA_CONTEXT.match(context)) or
        isinstance(context, dict) and isinstance(context.get("o"), str) and bool(OMEKA_CONTEXT.match(context["o"]))
        for context in contexts(value)
    )


def iiif_documents(value: Any, path: str):
    for record, subpath in unpack(value, path):
        if any(isinstance(context, str) and context in IIIF_CONTEXT for context, _ in values(record.get("@context"), "")):
            if record.get("type") in ("Collection", "Manifest"):
                yield record, subpath


def language_value(value: Any, path: str) -> Citation | None:
    if not isinstance(value, dict):
        return None
    for key in sorted(value, key=lambda item: (item not in ("en", "none"), item != "en", item)):
        for text, subpath in values(value[key], pointer(path, key)):
            quote = citation(text, subpath)
            if quote:
                return quote
    return None


def parse_iiif(findings: Findings, record: dict, path: str) -> None:
    label = language_value(record.get("label"), pointer(path, "label"))
    if record["type"] == "Collection":
        findings.page_types.add("collection_index")
        for item, subpath in prop_values(record, path, ("items",)):
            if isinstance(item, dict) and item.get("type") in ("Collection", "Manifest"):
                item_label = language_value(item.get("label"), pointer(subpath, "label"))
                if item.get("type") == "Manifest" and item_label:
                    findings.cite("identified_artworks", item_label, clean(item_label.text))
                link = prop(item, subpath, "id")
                if link:
                    findings.link(link)
    else:
        findings.page_types.add("object_detail")
        if label:
            subject = clean(label.text)
            findings.cite("identified_artworks", label, subject)
            for metadata, subpath in prop_values(record, path, ("metadata",)):
                if not isinstance(metadata, dict):
                    continue
                key = language_value(metadata.get("label"), pointer(subpath, "label"))
                if key and label_key(key.text) in IDENTIFIER_LABELS:
                    value = language_value(metadata.get("value"), pointer(subpath, "value"))
                    findings.cite("stable_object_identifiers", value, subject)
    for resource, subpath in prop_values(record, path, ("seeAlso",)):
        if isinstance(resource, dict):
            link = prop(resource, subpath, "id")
            mime = prop(resource, subpath, "format")
            if link and (not mime or "json" in mime.text.lower() or "xml" in mime.text.lower()):
                findings.link(link)


def json_value(value: str | bytes):
    try:
        return json.loads(value)
    except (ValueError, UnicodeError, RecursionError):
        return None


def parse_omeka(findings: Findings, value: Any, path: str) -> None:
    records = list(unpack(value, path))
    items = [(record, subpath) for record, subpath in records if "o:Item" in kinds(record)]
    sets = [(record, subpath) for record, subpath in records if "o:ItemSet" in kinds(record)]
    if sets or (items and isinstance(value, list)):
        findings.page_types.add("collection_index")
    elif items:
        findings.page_types.add("object_detail")
    for record, subpath in sets + items:
        link = prop(record, subpath, "@id")
        if link and (sets or isinstance(value, list)):
            findings.link(link)
        for member, member_path in prop_values(record, subpath, ("o:items", "o:item")):
            observed = prop(member, member_path, "@id") if isinstance(member, dict) else citation(member, member_path)
            if observed:
                findings.link(observed)
    for record, subpath in items:
        title = prop(record, subpath, "o:title", "dcterms:title")
        if not title:
            continue
        subject = clean(title.text)
        findings.cite("identified_artworks", title, subject)
        for identifier, identifier_path in prop_values(record, subpath, ("o:id", "dcterms:identifier", "schema:identifier")):
            findings.cite("stable_object_identifiers", citation(identifier, identifier_path), subject)
        labeled: dict[str, list[Citation]] = defaultdict(list)
        for name, value in record.items():
            for prop_value, value_path in values(value, pointer(subpath, name)):
                if not isinstance(prop_value, dict):
                    continue
                label = prop(prop_value, value_path, "property_label")
                quote = citation(prop_value, value_path)
                if label and quote:
                    labeled[label_key(label.text)].append(quote)
        for field in sorted(IDENTIFIER_LABELS):
            for quote in labeled[field]:
                findings.cite("stable_object_identifiers", quote, subject)
        context = claim_context(
            findings, subject, labeled_quotes(labeled, {"start date", "display start"}),
            labeled_quotes(labeled, {"end date", "display end"}),
            venue_quote(one_labeled(labeled, VENUE_LABELS)),
            labeled_institution(labeled),
        )
        for field in sorted(STATUS_LABELS):
            for quote in labeled[field]:
                status_claim(findings, subject, "artwork", quote, context)


def as_text(quote: Citation | None) -> str | None:
    return clean(quote.text) if quote else None


def labeled_quotes(labeled: dict[str, list[Citation]], labels: set[str]):
    for label in sorted(labels):
        yield from labeled.get(label, ())


def one_labeled(labeled: dict[str, list[Citation]], labels: set[str]) -> Citation | None:
    choices = list(labeled_quotes(labeled, labels))
    return choices[0] if choices and len({clean(quote.text) for quote in choices}) == 1 else None


def labeled_institution(labeled: dict[str, list[Citation]]) -> str | None:
    explicit = one_labeled(labeled, {"institution"})
    if explicit:
        return clean(explicit.text)
    organizer = one_labeled(labeled, {"presented by", "organized by"})
    return as_text(organizer) if organizer and INSTITUTION_NAME.search(organizer.text) else None


def venue_quote(quote: Citation | None) -> Citation | None:
    return quote if quote and PHYSICAL_VENUE.search(quote.text) and not (
        NONPHYSICAL.search(quote.text) or NON_LOCATION.search(quote.text)
    ) else None


class SchemaRecords:
    def __init__(self, value: Any, path: str):
        self.records = list(unpack(value, path))
        self.ids: dict[str, list[tuple[dict, str]]] = defaultdict(list)
        for record, subpath in self.records:
            identifier = prop(record, subpath, "@id")
            if identifier and kinds(record):
                self.ids[identifier.text].append((record, subpath))

    def resolve(self, value: Any, path: str) -> tuple[Any, str]:
        if isinstance(value, dict) and set(value) == {"@id"} and isinstance(value["@id"], str):
            records = self.ids[value["@id"]]
            if len(records) == 1:
                return records[0]
        return value, path

    def venue(self, record: dict, path: str) -> tuple[Citation | None, Citation | None]:
        physical = virtual = None
        for value, subpath in prop_values(record, path, ("location", "physicalLocation", "venue")):
            value, subpath = self.resolve(value, subpath)
            if isinstance(value, dict):
                record_types = kinds(value)
                if "VirtualLocation" in record_types:
                    virtual = prop(value, subpath, "name", "url", "@type")
                elif record_types & PLACE_TYPES:
                    physical = prop(value, subpath, "name") or address_quote(value, subpath)
                    if physical and NONPHYSICAL.search(physical.text):
                        physical = None
            else:
                quote = citation(value, subpath)
                if quote and ONLINE_ONLY.fullmatch(clean(quote.text)):
                    virtual = quote
                elif venue_quote(quote):
                    physical = quote
        return physical, virtual

    def institution(self, record: dict, path: str) -> str | None:
        for key in ("organizer", "publisher", "institution"):
            names = set()
            for value, subpath in prop_values(record, path, (key,)):
                value, subpath = self.resolve(value, subpath)
                if isinstance(value, dict):
                    types = kinds(value)
                    name = prop(value, subpath, "name")
                    if name and (types & ORGANIZATION_TYPES or not types and INSTITUTION_NAME.search(name.text)):
                        names.add(clean(name.text))
                elif isinstance(value, str) and value.strip() and not re.match(r"(?:https?:|/|#)", value.strip()):
                    if key == "institution" or INSTITUTION_NAME.search(value):
                        names.add(clean(value))
            if names:
                return next(iter(names)) if len(names) == 1 else None
        return None


def address_quote(record: dict, path: str) -> Citation | None:
    address = record.get("address")
    subpath = pointer(path, "address")
    if isinstance(address, dict):
        return prop(address, subpath, "streetAddress", "addressLocality")
    return citation(address, subpath)


def work_title(value: Any, path: str) -> Citation | None:
    if isinstance(value, dict):
        record_types = kinds(value)
        if not record_types or record_types & ARTWORK_TYPES:
            return prop(value, path, "name", "title")
        return None
    title = citation(value, path)
    if title and not re.match(r"(?:https?:|/|#)", title.text.strip()):
        return title
    return None


def structured_identifier(findings: Findings, record: dict, path: str, subject: str) -> None:
    for value, subpath in prop_values(record, path, ("identifier", "accessionNumber", "catalogNumber", "inventoryNumber")):
        quote = prop(value, subpath, "value") if isinstance(value, dict) and "PropertyValue" in kinds(value) else citation(value, subpath)
        findings.cite("stable_object_identifiers", quote, subject)


def schema_work(findings: Findings, schema: SchemaRecords, record: dict, path: str, title: Citation) -> None:
    subject = clean(title.text)
    findings.cite("identified_artworks", title, subject)
    structured_identifier(findings, record, path, subject)
    venue, virtual = schema.venue(record, path)
    context = claim_context(
        findings, subject, prop_quotes(record, path, ("displayStartDate", "startDate")),
        prop_quotes(record, path, ("displayEndDate", "endDate")),
        venue, schema.institution(record, path), online=bool(virtual and not venue),
    )
    if context.online and virtual and ONLINE_ONLY.fullmatch(clean(virtual.text)):
        status_claim(findings, subject, "artwork", virtual, context)
    for value, subpath in prop_values(record, path, DISPLAY_KEYS):
        quote = citation(value, subpath)
        if quote:
            status_claim(findings, subject, "artwork", quote, context)
    for value, subpath in prop_values(record, path, ("additionalProperty",)):
        if isinstance(value, dict):
            key = prop(value, subpath, "name", "propertyID")
            quote = prop(value, subpath, "value")
            if key and quote and label_key(key.text) in STATUS_LABELS:
                status_claim(findings, subject, "artwork", quote, context)


def schema_event(findings: Findings, schema: SchemaRecords, record: dict, path: str, title: Citation) -> None:
    subject = clean(title.text)
    venue, virtual = schema.venue(record, path)
    mode = prop(record, path, "eventAttendanceMode")
    mode_name = SCHEMA.sub("", mode.text) if mode else ""
    online = mode_name == "OnlineEventAttendanceMode" or bool(virtual and not venue and mode_name != "OfflineEventAttendanceMode")
    event_status = prop(record, path, "eventStatus")
    uncertain_event = event_status and SCHEMA.sub("", event_status.text) not in {"EventScheduled", "EventRescheduled", "EventMovedOnline"}
    if event_status and SCHEMA.sub("", event_status.text) == "EventMovedOnline":
        online = True
    context = claim_context(
        findings, subject, prop_quotes(record, path, ("startDate",)), prop_quotes(record, path, ("endDate",)),
        venue, schema.institution(record, path), online=online,
    )
    if uncertain_event:
        return
    explicit_online = next((source for source in (mode if mode_name == "OnlineEventAttendanceMode" else None, virtual, event_status) if source), None)
    if online and explicit_online:
        findings.cite("explicit_display_status", explicit_online, subject)
        findings.claim(subject, "exhibition", "online_only", explicit_online, context, physical=False)
    elif not online and venue:
        findings.claim(subject, "exhibition", "exhibition", title, context, physical=True, venue=clean(venue.text))
    for work, work_path in prop_values(record, path, WORK_KEYS):
        work, work_path = schema.resolve(work, work_path)
        work_label = work_title(work, work_path)
        if not work_label:
            continue
        work_subject = clean(work_label.text)
        findings.cite("identified_artworks", work_label, work_subject)
        if isinstance(work, dict):
            structured_identifier(findings, work, work_path, work_subject)
        if online and explicit_online:
            findings.cite("explicit_display_status", explicit_online, work_subject)
            findings.claim(work_subject, "artwork", "online_only", work_label, context, physical=False)
        elif not online and venue:
            findings.cite("physical_location", venue, work_subject)
            findings.claim(work_subject, "artwork", "exhibition", work_label, context, physical=True, venue=clean(venue.text))
        else:
            findings.claim(work_subject, "artwork", "exhibition", work_label, context, physical=False)


def parse_schema(findings: Findings, value: Any, path: str) -> None:
    schema = SchemaRecords(value, path)
    standalone = []
    related = set()
    primary = {record["mainEntity"]["@id"] for record, _ in schema.records if isinstance(record.get("mainEntity"), dict)
               and isinstance(record["mainEntity"].get("@id"), str)}
    for record, subpath in schema.records:
        types = kinds(record)
        name = prop(record, subpath, "name", "headline", "title")
        if types & ARTWORK_TYPES and name:
            standalone.append((record, subpath, name, "object_detail"))
        elif is_exhibition(record, name) and name:
            standalone.append((record, subpath, name, "exhibition_detail"))
            for work, _ in prop_values(record, subpath, WORK_KEYS):
                if isinstance(work, dict) and isinstance(work.get("@id"), str):
                    related.add(work["@id"])
        elif types & {"CollectionPage", "Collection", "ItemList"}:
            parse_schema_list(findings, schema, record, subpath, name)
        elif types & (PLACE_TYPES | {"PostalAddress", "ContactPage"}):
            address = prop(record, subpath, "streetAddress") or address_quote(record, subpath)
            findings.cite("physical_location", address)
            if types & {"ContactPage"} or types & {"Place", "PostalAddress"} and address:
                findings.page_types.add("visit_location")
    for record, subpath, name, page_type in standalone:
        identifier = prop(record, subpath, "@id")
        is_related = identifier and identifier.text in related
        is_primary = subpath.endswith("/mainEntity") or identifier and identifier.text in primary
        if is_primary or (not primary and not is_related):
            findings.page_types.add(page_type)
        if page_type == "object_detail":
            schema_work(findings, schema, record, subpath, name)
        else:
            schema_event(findings, schema, record, subpath, name)
    for record, subpath in schema.records:
        for value, value_path in prop_values(record, subpath, ("nextPage", "potentialAction")):
            if isinstance(value, dict) and "ViewAction" not in kinds(value):
                continue
            quote = prop(value, value_path, "url", "target") if isinstance(value, dict) else citation(value, value_path)
            if quote:
                findings.link(quote)


def parse_schema_list(findings: Findings, schema: SchemaRecords, record: dict, path: str, name: Citation | None) -> None:
    members = list(prop_values(record, path, ("itemListElement", "hasPart")))
    found_exhibition = found_artwork = False
    for member, subpath in members:
        if isinstance(member, dict) and "ListItem" in kinds(member) and "item" in member:
            member, subpath = member["item"], pointer(subpath, "item")
        link = prop(member, subpath, "url", "@id") if isinstance(member, dict) else citation(member, subpath)
        member, subpath = schema.resolve(member, subpath)
        if isinstance(member, dict):
            title = prop(member, subpath, "name", "headline")
            if kinds(member) & ARTWORK_TYPES and title:
                found_artwork = True
                findings.cite("identified_artworks", title, clean(title.text))
            if is_exhibition(member, title):
                found_exhibition = True
        if link and (isinstance(member, dict) or re.match(r"(?:https?://|/)", link.text.strip())):
            findings.link(link)
    types = kinds(record)
    if found_exhibition or name and EXHIBITION_LINK.search(name.text):
        findings.page_types.add("exhibition_index")
    if found_artwork or types & {"CollectionPage", "Collection"} and not found_exhibition and not (name and EXHIBITION_LINK.search(name.text)):
        findings.page_types.add("collection_index")


EXCLUDED = (
    'ancestor-or-self::*[self::footer or self::nav or self::aside or self::script or self::style '
    'or self::template or self::noscript or @hidden or @aria-hidden="true" '
    'or @role="complementary" or @role="banner"]'
)
VOID_TEXT = (
    'not(ancestor::script or ancestor::style or ancestor::template or ancestor::noscript '
    'or ancestor::*[@hidden or @aria-hidden="true"])'
)
API_ROOT = re.compile(r"(?:^|/)api/?$", re.I)
EXHIBITIONS_HEADING = re.compile(r"^(?:(?:current|past|upcoming|all)\s+)?(?:exhibitions|exhibits)$", re.I)
COLLECTION_HEADING = re.compile(r"^(?:(?:our|the|permanent|online)\s+)?(?:collections?|artworks)$", re.I)
VISIT_HEADING = re.compile(r"^(?:visit(?: us)?|plan your visit|hours and location|contact(?: us)?)$", re.I)
ARTWORK_LIST_HEADING = re.compile(
    r"^(?:(?:featured|exhibited|selected)\s+(?:works|artworks)|works in (?:(?:the|this) )?exhibition)$", re.I,
)
DETAILS_HEADING = re.compile(r"^(?:(?:object|artwork|exhibition) )?details$|^(?:display status|on view|venue|dates)$", re.I)
HTML_LABELED = re.compile(r"\s*(?P<label>[^:\n]{1,48})\s*:\s*(?P<value>\S(?:.*?\S)?)\s*\Z", re.S)
_DATE_RANGE = re.compile(
    r"([A-Za-z]+ [0-9]{1,2})(?:,\s*([0-9]{4}))?\s*(?:–|—|-|to)\s*"
    r"([A-Za-z]+ [0-9]{1,2}),\s*([0-9]{4})", re.I,
)
_STREET_VENUE = re.compile(
    r"[0-9]+[A-Za-z]?\s+[^,]{1,90}\b(?:street|st\.?|avenue|ave\.?|road|rd\.?|lane|ln\.?|way|boulevard|blvd\.?)"
    r"(?:,\s*[^,]+){0,3}", re.I,
)


def _english_date_range(text: str) -> tuple[date, date] | None:
    match = _DATE_RANGE.fullmatch(text)
    if not match:
        return None
    left, first_year, right, last_year = match.groups()
    try:
        start, end = (datetime.strptime(f"{day} {year}", "%B %d %Y").date()
                      for day, year in ((left, first_year or last_year), (right, last_year)))
    except ValueError:
        return None
    return (start, end) if start <= end else None


def _gallery_checklist(findings: Findings, html: Selector, headings: list[Selector]) -> None:
    """Bind a marked work checklist to the date and venue in the single event header."""
    # Some exhibition templates use h1 for every section, including unrelated
    # installation views. A self-identifying exhibition page title anchors the
    # event header; section headings and site-wide address blocks cannot.
    parts = re.split(r"\s+[-–—]\s+", html.xpath("normalize-space(/html/head/title)").get())
    if len(parts) < 3 or not EXHIBITIONS_HEADING.fullmatch(parts[-2]) or not INSTITUTION_NAME.search(parts[-1]):
        return
    title_parts, publisher = parts[:-2], parts[-1]
    event = [node for node in headings if clean(as_text(dom_text(node)) or "") == title_parts[0]
             and node.xpath("ancestor::header[1]")]
    if len(event) != 1:
        return
    header = event[0].xpath("ancestor::header[1]")[0]
    header_titles = {clean(q.text) for node in header.xpath(".//h1 | .//h2") if (q := dom_text(node))}
    if not set(title_parts) <= header_titles:
        return
    scopes = {}
    for node in html.xpath("//section//*[self::h1 or self::h2 or self::h3]"):
        quote = dom_text(node)
        if quote and ARTWORK_LIST_HEADING.fullmatch(clean(quote.text)) and not node.xpath(EXCLUDED):
            scope = node.xpath("ancestor::section[1]")[0]
            scopes[dom_path(scope)] = scope
    if len(scopes) != 1:
        return
    owner, scope = next(iter(scopes.items()))
    common = next((node for node in reversed(header.xpath("ancestor::main | ancestor::article | ancestor::div"))
                   if owner.startswith(dom_path(node) + "/")), None)
    if common is None or len(common.xpath(".//header[.//h1]")) != 1:
        return
    metadata = [quote for node in header.xpath(".//h2 | .//h3 | .//p")
                if not node.xpath(EXCLUDED) and (quote := dom_text(node))]
    metadata_state = [as_text(dom_attr(node, "content") or dom_attr(node, "href") or dom_text(node)) or ""
                      for node in common.xpath(".//*[@itemprop='eventAttendanceMode' or @itemprop='eventStatus']")]
    if any(re.search(r"online|virtual|cancel|postpon", state, re.I) for state in metadata_state):
        return
    if any(re.search(r"\b(?:online|virtual|cancell?ed|postponed)\b", q.text, re.I) for q in metadata):
        return
    dates = [(q, dates) for q in metadata if (dates := _english_date_range(clean(q.text)))]
    venues = [q for q in metadata if clean(q.text) not in title_parts
              and (_STREET_VENUE.fullmatch(clean(q.text)) or venue_quote(q))]
    # Two locations or date sets imply this is not a single physical event.
    if len(dates) != 1 or len(venues) != 1:
        return
    date_quote, (start, end) = dates[0]
    venue = venues[0]
    findings.page_types.add("exhibition_detail")
    findings.cite("exhibition_dates", date_quote, " — ".join(title_parts))
    context = ClaimContext(venue, start, end, publisher)
    seen = set()
    for node in scope.xpath(".//p[strong and (em or i)]"):
        if not scoped(node, owner):
            continue
        title = node.xpath("./em | ./i")
        if len(title) != 1 or not (work := dom_text(title[0])) or not (caption := dom_text(node)):
            continue
        if not node.xpath("./br") or not re.search(r",\s*(?:c\.\s*)?[0-9]{4}\b", clean(caption.text)):
            continue
        key = clean(caption.text)
        if key in seen:
            continue
        seen.add(key)
        subject = clean(work.text)
        findings.cite("identified_artworks", work, subject)
        findings.cite("physical_location", venue, subject)
        findings.claim(subject, "artwork", "exhibition", caption, context, physical=True, venue=clean(venue.text))


def dom_path(element: Selector) -> str:
    return element.root.getroottree().getpath(element.root)


def dom_text(element: Selector) -> Citation | None:
    text = "".join(element.xpath(f".//text()[{VOID_TEXT}]").getall())
    return Citation(text, dom_path(element)) if text.strip() else None


def dom_attr(element: Selector, name: str) -> Citation | None:
    value = element.attrib.get(name)
    return Citation(value, f"{dom_path(element)}/@{name}") if value and value.strip() else None


def html_documents(html: Selector):
    for script in html.xpath('//script[@type="application/ld+json"][not(ancestor::template or ancestor::noscript)]'):
        value = json_value("".join(script.xpath("text()").getall()))
        if value is not None:
            # JSON pointer is relative to the JSON text of the selected script element.
            yield value, dom_path(script) + "::"


def html_links(findings: Findings, html: Selector) -> tuple[bool, set[str], set[str]]:
    generator = any(re.match(r"^omeka\s+s(?:\s|$)", clean(meta).casefold()) for meta in html.xpath(
        '//meta[translate(@name, "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")="generator"]/@content'
    ).getall())
    api = False
    objects, exhibitions = set(), set()
    for node in html.xpath('//link[@href] | //a[@href]'):
        link = dom_attr(node, "href")
        if not link:
            continue
        try:
            path = urlsplit(link.text.strip()).path
        except ValueError:
            continue
        label = dom_text(node)
        label_text = label.text if label else node.attrib.get("title", "")
        rel = set(node.attrib.get("rel", "").lower().split())
        mime = node.attrib.get("type", "").lower().split(";", 1)[0]
        api_link = bool(OMEKA_API.search(path) or API_ROOT.search(path) and re.search(r"\bapi\b", label_text, re.I))
        api |= api_link and bool(findings.link(link))
        if node.root.tag == "link":
            if "next" in rel or "alternate" in rel and (mime.endswith("/json") or mime.endswith("+json")):
                findings.link(link)
            continue
        if "next" in rel or CANDIDATE.search(label_text) or CANDIDATE.search(path) or api_link:
            target = findings.link(link)
            if target and not node.xpath(EXCLUDED):
                if OBJECT_LINK.search(path) and clean(label_text).casefold() not in {"", "objects", "artworks", "works", "items"}:
                    objects.add(target)
                if EXHIBITION_LINK.search(path) and clean(label_text).casefold() not in {"", "exhibitions", "exhibits"}:
                    exhibitions.add(target)
    return generator and api, objects, exhibitions


def scoped(element: Selector, owner_path: str, *, include_heading_sections: bool = False) -> bool:
    if element.xpath(EXCLUDED):
        return False
    for ancestor in reversed(element.xpath("ancestor::main | ancestor::article | ancestor::section | ancestor::*[@itemscope]")):
        location = dom_path(ancestor)
        if location == owner_path:
            return True
        if not location.startswith(owner_path + "/"):
            continue
        if ancestor.root.tag != "section" or "itemscope" in ancestor.attrib:
            return False
        for heading in ancestor.xpath("./h1 | ./h2 | ./header/h2"):
            text = as_text(dom_text(heading))
            if text and not (DETAILS_HEADING.fullmatch(text) or include_heading_sections and ARTWORK_LIST_HEADING.fullmatch(text)):
                return False
    return dom_path(element).startswith(owner_path + "/")


def html_fields(owner: Selector) -> dict[str, list[Citation]]:
    owner_path = dom_path(owner)
    labeled: dict[str, list[Citation]] = defaultdict(list)

    def capture(label: str, quote: Citation | None):
        if quote:
            labeled[label_key(label)].append(quote)

    for label in owner.xpath(".//dt | .//th"):
        if scoped(label, owner_path):
            key = dom_text(label)
            part = label.xpath("following-sibling::*[1][self::dd or self::td]")
            if key and part and scoped(part[0], owner_path):
                capture(key.text, dom_text(part[0]))
    itemprops = {
        "startDate": "start date", "endDate": "end date", "accessionNumber": "accession number",
        "identifier": "identifier", "displayStatus": "display status", "physicalLocation": "physical location",
        "eventAttendanceMode": "attendance mode", "eventStatus": "event status",
    }
    for element in owner.xpath(".//*[@itemprop]"):
        key = itemprops.get(element.attrib["itemprop"])
        if key and scoped(element, owner_path, include_heading_sections=True):
            capture(key, dom_attr(element, "datetime") or dom_attr(element, "content") or
                    dom_attr(element, "href") or dom_text(element))
    for element in owner.xpath(".//p"):
        if scoped(element, owner_path):
            whole = dom_text(element)
            match = HTML_LABELED.fullmatch(whole.text) if whole else None
            if match:
                capture(match.group("label"), Citation(match.group("value"), whole.location))
    return labeled


def html_exhibition(
    findings: Findings, owner: Selector, subject: str, title: Citation, context: ClaimContext,
    online: Citation | None,
) -> None:
    if online:
        findings.cite("explicit_display_status", online, subject)
        findings.claim(subject, "exhibition", "online_only", online, context, physical=False)
    elif context.venue:
        findings.claim(subject, "exhibition", "exhibition", title, context, physical=True, venue=clean(context.venue.text))
    owner_path = dom_path(owner)
    for node in owner.xpath(".//h2 | .//h3"):
        heading = dom_text(node)
        if not heading or not ARTWORK_LIST_HEADING.fullmatch(clean(heading.text)) or not scoped(node, owner_path, include_heading_sections=True):
            continue
        for item in node.xpath("following-sibling::*[1][self::ul or self::ol]/li"):
            work = dom_text(item)
            if not work or not scoped(item, owner_path, include_heading_sections=True):
                continue
            work_subject = clean(work.text)
            findings.cite("identified_artworks", work, work_subject)
            if online:
                findings.cite("explicit_display_status", online, work_subject)
                findings.claim(work_subject, "artwork", "online_only", work, context, physical=False)
            else:
                findings.cite("physical_location", context.venue, work_subject)
                findings.claim(work_subject, "artwork", "exhibition", work, context,
                               physical=context.venue is not None, venue=as_text(context.venue))


_CURRENT_WORKS = re.compile(
    r"(?:collection artworks|artworks collection|artworks|works)(?: (?:currently|now))? on (?:view|show|display)",
    re.I,
)
_PROSE_MEMBERS = re.compile(
    r"(?P<event>.+?) brings together (?P<count>two|three|four|five|six) "
    r"[^—]{0,180}\b(?:works|paintings|sculptures|drawings|photographs)\s*—\s*(?P<list>[^—]+)\s*—"
    r"(?:\s*for the first time)?\s*(?:[.!?]|$)", re.I,
)
_WORK_AND_YEAR = re.compile(
    r"(?P<title>[^()]{1,140}?)\s*\([0-9]{4}\)(?:\s+on loan from [^,()]+)?", re.I,
)
_PROSE_FLOOR = re.compile(
    r"(?P<event>.+?) is located on the (?P<floor>ground|first|second|third|fourth|fifth) floor "
    r"of (?:the )?(?P<venue>[^.!?]{1,130})[.!?]", re.I,
)
_NONDISPLAY = re.compile(
    r"\b(?:online|virtual|cancell?ed|postponed)\b|OnlineEventAttendanceMode|EventCancell?ed|EventPostponed", re.I,
)


def _page_publisher(html: Selector) -> Citation | None:
    names = html.xpath('/html/head/meta[@property="og:site_name"]')
    return dom_attr(names[0], "content") if len(names) == 1 else None


def _event_key(text: str) -> str:
    # Oxford commas and a final conjunction are presentation, not event IDs.
    return " ".join(token for token in re.findall(r"\w+", text.casefold()) if token != "and")


def _prose_exhibition(findings: Findings, html: Selector, publisher: Citation) -> None:
    site = clean(publisher.text)
    if not INSTITUTION_NAME.search(site):
        return
    sections = html.xpath("//main/article/section[1]")
    if len(sections) != 1 or sections[0].xpath(EXCLUDED):
        return
    section = sections[0]
    headings = [node for node in section.xpath(".//h1 | .//h2 | .//h3") if not node.xpath(EXCLUDED)]
    if len(headings) != 1 or not (heading := dom_text(headings[0])):
        return
    title = clean(heading.text)
    page_title = html.xpath("normalize-space(/html/head/title)").get()
    expected = re.split(r"\s+[—–-]\s+", page_title)
    if expected != [title, site] or _NONDISPLAY.search(title):
        return
    status = section.xpath(".//*[@itemprop='eventAttendanceMode' or @itemprop='eventStatus']")
    if any(_NONDISPLAY.search(as_text(dom_attr(n, "content") or dom_attr(n, "href") or dom_text(n)) or "")
           for n in status):
        return
    for document, path in html_documents(html):
        for record, record_path in unpack(document, path):
            if is_exhibition(record, prop(record, record_path, "name")) and any(
                _NONDISPLAY.search(q.text)
                for q in prop_quotes(record, record_path, ("eventAttendanceMode", "eventStatus"))
            ):
                return
    paragraphs = [q for n in section.xpath(".//p") if not n.xpath(EXCLUDED) and (q := dom_text(n))]
    active_dates = {d: q for q in paragraphs if (d := _english_date_range(clean(q.text)))}
    if len(active_dates) != 1:
        return
    event = _event_key(title)
    venue = None
    for paragraph in paragraphs:
        text = clean(paragraph.text)
        match = _PROSE_FLOOR.match(text)
        if not match or _event_key(match["event"]) != event:
            continue
        target = match["venue"]
        if target.casefold() != site.casefold() and not (
            target.casefold() == site.rsplit(" ", 1)[-1].casefold() and INSTITUTION_NAME.fullmatch(target)
        ):
            return
        if venue is not None:
            return
        venue = Citation(text[:match.end()], paragraph.location), f"{site}, {match['floor'].lower()} floor"
    if venue is None:
        return
    (start, end), dates = next(iter(active_dates.items()))
    venue_quote_, venue_name = venue
    context = ClaimContext(venue_quote_, start, end, site)
    for paragraph in paragraphs:
        text = clean(paragraph.text)
        match = _PROSE_MEMBERS.match(text)
        if not match or _event_key(match["event"]) != event or _NONDISPLAY.search(match[0]):
            continue
        parts = re.split(r",\s+(?:and\s+)?|\s+and\s+(?![^()]*\))", match["list"])
        works = [_WORK_AND_YEAR.fullmatch(p.strip()) for p in parts]
        count = ("two", "three", "four", "five", "six").index(match["count"].lower()) + 2
        if len(works) != count or not all(works):
            continue
        titles = [work["title"] for work in works if work]
        if len(set(titles)) != count:
            continue
        findings.page_types.add("exhibition_detail")
        for work in titles:
            findings.cite("identified_artworks", Citation(work, paragraph.location), work)
            findings.cite("physical_location", venue_quote_, work)
            findings.cite("exhibition_dates", dates, work)
            findings.claim(work, "artwork", "exhibition", paragraph, context, physical=True, venue=venue_name)


def _current_collection(findings: Findings, html: Selector, publisher: Citation, objects: set[str]) -> None:
    # An unqualified "here" can refer to the institution on its landing
    # page, not a subpage about an external show or a historical post.
    if not re.fullmatch(r"/(?:[a-z]{2}(?:-[a-z]{2})?/?)?", urlsplit(findings.url).path, re.I):
        return
    site = clean(publisher.text)
    title = html.xpath("normalize-space(/html/head/title)").get()
    if _NONDISPLAY.search(title):
        return
    if not venue_quote(publisher):
        # Require a physical museum identity in the head when the publisher is
        # only an initialism. Preserve the spelling from the institutional title.
        compact = re.sub(r"[^A-Za-z]", "", site)
        suffix = re.split(r"\s+[—–-]\s+", title)[-1]
        if (not compact.isascii() or not compact.isupper() or not 2 <= len(compact) <= 8
                or re.sub(r"[^A-Za-z]", "", suffix) != compact
                or not re.search(r"\bmuseum\b", title, re.I)):
            return
        site = suffix
        publisher = Citation(title, "/html/head/title")
    base = origin(findings.url)
    seen = set()
    for heading in html.xpath("//h1 | //h2 | //h3"):
        status = dom_text(heading)
        if not status or not _CURRENT_WORKS.fullmatch(clean(status.text)) or heading.xpath(EXCLUDED + " | ancestor::article"):
            continue
        # Section headers may have up to two presentational wrappers. Only
        # cross wrappers containing no other textual content besides the label.
        marker = heading
        for _ in range(2):
            parents = marker.xpath("parent::div")
            if not parents or clean(as_text(dom_text(parents[0])) or "") != clean(status.text):
                break
            marker = parents[0]
        containers = marker.xpath("following-sibling::*[1][self::ul or self::ol or self::div]")
        if not containers or containers[0].xpath(".//h1 | .//h2 | .//h3"):
            continue
        if any(_NONDISPLAY.search(q.text) for node in containers[0].xpath("./p | ./div/p")
               if (q := dom_text(node))):
            continue
        for link in containers[0].xpath(".//a[@href]"):
            if link.xpath(EXCLUDED):
                continue
            try:
                href = urljoin(findings.url, link.attrib["href"])
                if href not in objects or href in seen or origin(href) != base:
                    continue
            except ValueError:
                continue
            titles = link.xpath("./em | ./i | ./span[contains(concat(' ', normalize-space(@class), ' '), ' italic ')]")
            if len(titles) != 1 or not (work := dom_text(titles[0])) or not (record := dom_text(link)):
                continue
            subject = clean(work.text)
            if len(subject) > 140 or _NONDISPLAY.search(subject):
                continue
            seen.add(href)
            findings.page_types.add("collection_index")
            findings.cite("explicit_display_status", status, subject)
            findings.cite("identified_artworks", work, subject)
            findings.cite("physical_location", publisher, subject)
            cite = Citation(f"{status.text}\n{record.text}", f"{status.location} | {record.location}")
            findings.claim(subject, "artwork", "on_view", cite, ClaimContext(institution=site), physical=True, venue=site)


def parse_html(findings: Findings, html: Selector, objects: set[str], exhibitions: set[str]) -> None:
    headings = [node for node in html.xpath("//h1") if not node.xpath(EXCLUDED)]
    # An address identifies a visit surface, not the location of any displayed artwork.
    for node in html.xpath("//address[not(ancestor::script or ancestor::template or ancestor::aside)]"):
        findings.cite("physical_location", dom_text(node))
    _gallery_checklist(findings, html, headings)
    if publisher := _page_publisher(html):
        _prose_exhibition(findings, html, publisher)
        if objects:
            _current_collection(findings, html, publisher, objects)
    if len(headings) != 1:
        return
    heading = headings[0]
    quote = dom_text(heading)
    if quote is None:
        return
    subject = clean(quote.text)
    if EXHIBITIONS_HEADING.fullmatch(subject) or len(exhibitions) >= 3 and not objects:
        findings.page_types.add("exhibition_index")
    if COLLECTION_HEADING.fullmatch(subject) or len(objects) >= 3 and not exhibitions:
        findings.page_types.add("collection_index")
    if VISIT_HEADING.fullmatch(subject):
        findings.page_types.add("visit_location")
    owners = heading.xpath("ancestor::body | ancestor::main | ancestor::article | ancestor::section | ancestor::*[@itemscope]")
    if not owners:
        return
    owner = owners[-1]
    owner_path = dom_path(owner)
    labeled = html_fields(owner)
    identifier = one_labeled(labeled, IDENTIFIER_LABELS)
    itemtypes = {SCHEMA.sub("", value) for value in owner.attrib.get("itemtype", "").split()}
    known = any(item.field == "identified_artworks" and item.subject == subject for item in findings.evidence.values())
    starts = list(labeled_quotes(labeled, {"start date", "opens"}))
    ends = list(labeled_quotes(labeled, {"end date", "closes"}))
    explicit_event = bool(itemtypes & EXHIBITION_TYPES or (
        not EXHIBITIONS_HEADING.fullmatch(subject) and EXHIBITION_LINK.search(subject) and (starts or ends)
    ))
    if identifier or itemtypes & ARTWORK_TYPES or known and "object_detail" in findings.page_types:
        subject_type = "artwork"
        findings.page_types.add("object_detail")
        findings.cite("identified_artworks", quote, subject)
        for label in sorted(IDENTIFIER_LABELS):
            for identifier_quote in labeled[label]:
                findings.cite("stable_object_identifiers", identifier_quote, subject)
    elif explicit_event:
        subject_type = "exhibition"
        findings.page_types.add("exhibition_detail")
    else:
        return
    venue = venue_quote(one_labeled(labeled, VENUE_LABELS))
    attendance = one_labeled(labeled, {"attendance mode"})
    online = attendance if attendance and (
        ONLINE_ONLY.fullmatch(clean(attendance.text)) or SCHEMA.sub("", attendance.text) == "OnlineEventAttendanceMode"
    ) else None
    statements: list[tuple[Citation, str | None, str]] = [
        (item, None, "is") for key in sorted(STATUS_LABELS) for item in labeled[key]
    ]
    named = re.compile(rf"{re.escape(subject)}\s+(?P<tense>is|was|will be)\s+(?P<status>.+)", re.I)
    for element in owner.xpath(".//p"):
        if not scoped(element, owner_path):
            continue
        statement = dom_text(element)
        if statement:
            match = named.fullmatch(clean(statement.text))
            statements.append((statement, match.group("status") if match else None,
                               match.group("tense").lower() if match else "is"))
    for statement, status, tense in statements:
        if tense == "is" and ONLINE_ONLY.fullmatch(status or clean(statement.text)):
            online = statement
    # A generic Location field alone may describe storage or an address. Use
    # it as a display venue only when this artwork has a separate on-view flag.
    if subject_type == "artwork" and venue is None and online is None and any(
        tense == "is" and re.fullmatch(r"(?:currently\s+)?on (?:view|display)[.!]?", status or clean(q.text), re.I)
        for q, status, tense in statements
    ):
        venue = venue_quote(one_labeled(labeled, {"location"}))
    context = claim_context(
        findings, subject, starts, ends, venue, labeled_institution(labeled),
        online=online is not None,
    )
    if subject_type == "exhibition" and any(
        re.search(r"cancelled|canceled|postponed", item.text, re.I) for item in labeled["event status"]
    ):
        return
    if subject_type == "exhibition":
        html_exhibition(findings, owner, subject, quote, context, online)
    elif online and attendance == online:
        findings.cite("explicit_display_status", online, subject)
        findings.claim(subject, "artwork", "online_only", online, context, physical=False)
    for statement, status, tense in statements:
        status_claim(findings, subject, subject_type, statement, context, bound_statement=status, tense=tense)

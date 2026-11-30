"""Bounded, deterministically verified LLM probe & 1-shot wrapper induction (default: upstage/solar-mini-4-5)."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable
import copy
from datetime import date
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

import httpx

from .html_parse import parse_html_bytes
from .template_align import slim_for_model
from .urls import canonical_host_equivalent

DEFAULT_MODEL = "upstage/solar-mini-4-5"
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
PROMPT_VERSION = 2

_VALID_SUBJECT_TYPES = frozenset({"exhibition", "artwork"})
_VALID_ASSERTION_TYPES = frozenset({"on_view", "exhibition", "not_on_view", "online_only"})
_POSITIVE_ASSERTIONS = frozenset({"on_view", "exhibition"})
_STRONG_NEGATIVE_CUES = frozenset({
    "past exhibition",
    "past exhibitions",
    "archived exhibition",
    "archived exhibitions",
    "exhibition archive",
    "ended",
    "upcoming",
    "online viewing room",
    "online viewing rooms",
    "online only",
    "online-only",
    "virtual exhibition",
    "virtual exhibitions",
    "for sale",
    "price on request",
    "sold",
    "loaned to",
    "on loan to",
    "not on view",
    "not on display",
    "off view",
    "off display",
    "no longer",
    "in storage",
    "comparison",
})
_STRONG_NEGATIVE_PATTERNS = tuple((
    cue,
    re.compile(r"\bsold\b(?!\s+out)" if cue == "sold" else rf"\b{re.escape(cue)}\b", re.I),
) for cue in sorted(_STRONG_NEGATIVE_CUES))
_HARD_NONPHYSICAL_CUES = frozenset({
    "past exhibition",
    "past exhibitions",
    "archived exhibition",
    "archived exhibitions",
    "exhibition archive",
    "online viewing room",
    "online viewing rooms",
    "online only",
    "online-only",
    "virtual exhibition",
    "virtual exhibitions",
    "not on view",
    "not on display",
    "off view",
    "off display",
    "no longer",
    "in storage",
})
_ARTWORK_DISPLAY_EVIDENCE = re.compile(
    r"\b(?:"
    r"on\s+(?:public\s+)?(?:view|display)"
    r"|currently\s+(?:on\s+)?(?:view|display|shown|exhibited|installed)"
    r"|now\s+on\s+(?:view|display|show)"
    r"|on\s+show"
    r"|displayed"
    r"|installed"
    r"|shown\s+here"
    r"|on\s+loan\s+from"
    r"|permanent\s+(?:exhibition|display)"
    r"|(?:gallery|room)\s+(?:\d+[a-z0-9.-]*|[ivxlcdm]+(?=\b)|[a-z](?:\d+|(?:[.-][a-z0-9]+)+)(?=\b))"
    r"|\b(?:ground|first|second|third|fourth|fifth|[1-5](?:st|nd|rd|th))\s+floor\b"
    r"|\b(?:north|south|east|west|main|modern|contemporary)\s+wing\b"
    r")\b",
    re.I,
)
_PAST_DISPLAY_PROSE = re.compile(
    r"\b(?:first\s+exhibited|previously\s+(?:exhibited|shown)|exhibited\s+in\s+(?:1\d{3}|20[01]\d|202[0-4]))\b",
    re.I,
)
_PERMANENT_EXHIBITION_CUE = re.compile(
    r"\bpermanent\s+(?:exhibition|display|collection)\b",
    re.I,
)
_EXHIBITION_ACTIVE_EVIDENCE = re.compile(
    r"\b(?:on\s+(?:public\s+)?(?:view|display)|now\s+(?:on\s+)?(?:view|open|showing)"
    r"|currently(?:\s+on\s+(?:view|display))?|current\s+exhibition"
    r"|permanent\s+(?:exhibition|display|collection)|open\s+now|through|until|running)\b",
    re.I,
)
_EXHIBITION_MEMBERSHIP_PROSE = re.compile(
    r"\b(?:exhibition|display|featured|includes?|presents?|brings\s+together|highlights?|center(?:s|ing)\s+on|shown|loan|gallery|galleries|building|museum)\b",
    re.I,
)
_EDITORIAL_PATH = re.compile(r"/(?:news|blog|articles?|stories|journal|essays?|podcasts?)/", re.I)
_LISTING_PAGE_TYPE = re.compile(r"(?:listing|index|directory|calendar|collection|search|archive)", re.I)
_GENERIC_SECTION_SUBJECT = re.compile(
    r"^(?:current|upcoming|past|featured|recent|all)?\s*(?:exhibitions?|shows?|artworks?|works?|collection|on\s+view|on\s+display)$",
    re.I,
)
_SUBJECT_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "into", "onto", "that", "this", "not",
    "are", "was", "were", "has", "have", "her", "his", "its", "our", "out",
    "you", "all", "one", "two", "new", "art", "work", "works", "exhibition",
    "show", "display",
})
_WRAPPER_TARGET_FIELDS = frozenset({
    "title",
    "artist",
    "start_date",
    "end_date",
    "date_text",
    "location",
    "on_view_status",
    "record_container",
})
_MAX_JSON_SNIPPET_CHARS = 4000
_MIN_QUOTE_CHARS = 8
_JSON_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.DOTALL)
_JAN_REGEX = re.compile(r"(?:\bjan(?:uary|uar)?\b|\b0?1[./-]0?1\b|\b\d{4}-01-01\b)", re.I)
_DEC_REGEX = re.compile(r"(?:\bd[eé]c(?:ember|embre)?\b|\bdez(?:ember)?\b|\b12[./-]31\b|\b\d{4}-12-31\b)", re.I)


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


def _date_is_grounded(dt: date, corpus: str, detected_dates: list[str]) -> bool:
    year = str(dt.year)
    short_year = f"{dt.year % 100:02d}"
    return (
        year in corpus
        or any(year in str(item) for item in detected_dates)
        or bool(re.search(rf"(?:'|’|/|\.|-){short_year}\b", corpus))
    )


def _resolve_endpoint(model: str | None, base_url: str | None, api_key: str | None) -> tuple[str, str, str]:
    resolved_model = model or os.environ.get("NOD_LLM_MODEL") or DEFAULT_MODEL
    resolved_base = (base_url or os.environ.get("NOD_LLM_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    resolved_key = (
        api_key
        or os.environ.get("NOD_LLM_API_KEY")
        or os.environ.get("OPENROUTER_API_KEY")
        or os.environ.get("UPSTAGE_API_KEY")
        or ""
    )
    return resolved_model, resolved_base, resolved_key


def _parse_json_object(content: str) -> dict[str, Any]:
    cleaned = _JSON_FENCE.sub("", content.strip()).strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("LLM response must be a JSON object")
    return parsed


def _openai_chat_request(
    messages: list[dict[str, str]],
    model: str,
    *,
    base_url: str,
    api_key: str,
    max_tokens: int = 4096,
    timeout: float = 30.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not api_key:
        raise RuntimeError(
            "Missing LLM API key: set NOD_LLM_API_KEY, OPENROUTER_API_KEY, or UPSTAGE_API_KEY, "
            "or inject a custom requester."
        )
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "response_format": {"type": "json_object"},
    }
    if "openrouter.ai" in base_url.lower():
        payload["provider"] = {"require_parameters": True}
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()
    choice = data["choices"][0]
    if choice.get("finish_reason") != "stop":
        raise ValueError("LLM response truncated or incomplete")
    content = choice["message"]["content"]
    return _parse_json_object(content), data.get("usage") or {}


def build_probe_payload(
    url: str,
    body: bytes,
    content_type: str = "text/html",
    *,
    boilerplate_xpaths: Iterable[str] = (),
    embedded_json_snippets: list[str] | None = None,
    reference_date: date | None = None,
    selector=None,
) -> dict[str, Any]:
    """Build a compact context-safe prompt payload and exact substring corpus from an HTML page."""
    ref_date = reference_date or date.today()
    slim = slim_for_model(
        url, body, content_type, boilerplate_xpaths=boilerplate_xpaths, selector=selector,
    )
    envelope = slim.get("context_envelope") or {}
    blocks = slim.get("blocks") or []

    json_parts: list[str] = []
    remaining_json = _MAX_JSON_SNIPPET_CHARS
    for raw in embedded_json_snippets or ():
        if remaining_json <= 0:
            break
        cleaned = _norm_ws(str(raw))
        if not cleaned:
            continue
        piece = cleaned[:remaining_json]
        json_parts.append(piece)
        remaining_json -= len(piece)

    lines = [
        f"Reference Date: {ref_date.isoformat()}",
        f"URL: {url}",
        f"Title: {envelope.get('title') or ''}",
        f"Breadcrumbs: {' > '.join(envelope.get('breadcrumbs') or [])}",
        f"Headings: {' | '.join(envelope.get('headings') or [])}",
        f"Detected Dates: {', '.join(envelope.get('detected_dates') or [])}",
        f"Negative Control Cues: {', '.join(envelope.get('negative_control_cues') or [])}",
        "",
        "Content Blocks:",
    ]
    for blk in blocks:
        lines.append(f"[{blk.get('id', '?')} {blk.get('role', 'text')}] {blk.get('text', '')}")
    if json_parts:
        lines.append("")
        lines.append("Embedded JSON Snippets:")
        for idx, snippet in enumerate(json_parts, 1):
            lines.append(f"[JSON-{idx}] {snippet}")

    prompt_text = "\n".join(lines)
    corpus_parts = [
        envelope.get("title") or "",
        " ".join(envelope.get("breadcrumbs") or []),
        " ".join(envelope.get("headings") or []),
        *(blk.get("text") or "" for blk in blocks),
        *json_parts,
    ]
    verification_corpus = _norm_ws(" \n ".join(part for part in corpus_parts if part)).casefold()
    return {
        "url": url,
        "reference_date": ref_date.isoformat(),
        "content_shingle_hash": slim.get("content_shingle_hash") or "",
        "est_tokens": slim.get("est_tokens", 0) + sum(len(p) for p in json_parts) // 4,
        "slim": slim,
        "prompt_text": prompt_text,
        "verification_corpus": verification_corpus,
    }


def verify_llm_output(
    raw_json: dict[str, Any],
    *,
    url: str,
    slim: dict[str, Any],
    verification_corpus: str,
    reference_date: date,
) -> dict[str, Any]:
    """Deterministically verify LLM-proposed claims against quotes, domain, dates, and cues."""
    page_type = str(raw_json.get("page_type") or "unknown")
    is_editorial = bool(raw_json.get("is_editorial_or_essay", False))
    raw_claims = raw_json.get("claims")
    if not isinstance(raw_claims, list):
        raw_claims = []

    envelope = slim.get("context_envelope") or {}
    title_and_crumbs = " ".join([
        envelope.get("title") or "",
        " ".join(envelope.get("breadcrumbs") or []),
    ])
    blocks = slim.get("blocks") or []
    is_editorial_url = bool(_EDITORIAL_PATH.search(url))

    verified: list[dict[str, Any]] = []
    seen_claim_keys: dict[tuple[str, str, str], int] = {}
    rejected: list[dict[str, Any]] = []

    def reject(item: Any, reason: str) -> None:
        rejected.append({"claim": item, "rejection_reason": reason})

    for item in raw_claims:
        if not isinstance(item, dict):
            reject(item, "invalid_schema")
            continue
        subject = item.get("subject")
        subject_type = item.get("subject_type")
        assertion_type = item.get("assertion_type")
        if (
            not isinstance(subject, str)
            or not subject.strip()
            or subject_type not in _VALID_SUBJECT_TYPES
            or assertion_type not in _VALID_ASSERTION_TYPES
        ):
            reject(item, "invalid_schema")
            continue

        quote = item.get("evidence_quote")
        if not isinstance(quote, str) or len(_norm_ws(quote)) < _MIN_QUOTE_CHARS:
            reject(item, "quote_not_in_input")
            continue
        norm_quote = _norm_ws(quote).casefold()
        if norm_quote not in verification_corpus:
            reject(item, "quote_not_in_input")
            continue

        source_url = item.get("source_url") or url
        if not isinstance(source_url, str) or not canonical_host_equivalent(url, source_url):
            reject(item, "off_domain_url")
            continue

        start_raw = item.get("start_date")
        end_raw = item.get("end_date")
        start_dt: date | None = None
        end_dt: date | None = None
        try:
            if start_raw is not None:
                if not isinstance(start_raw, str):
                    raise ValueError("start_date must be string")
                start_dt = date.fromisoformat(start_raw.strip())
            if end_raw is not None:
                if not isinstance(end_raw, str):
                    raise ValueError("end_date must be string")
                end_dt = date.fromisoformat(end_raw.strip())
        except ValueError:
            reject(item, "invalid_date")
            continue
        if start_dt is not None and end_dt is not None and start_dt > end_dt:
            reject(item, "invalid_date")
            continue

        raw_phys = item.get("physical")
        physical = (assertion_type != "online_only") if raw_phys is None else bool(raw_phys)
        if assertion_type in _POSITIVE_ASSERTIONS and physical:
            # Check expired/upcoming BEFORE clearing ungrounded or placeholder dates.
            if end_dt is not None and end_dt < reference_date:
                reject(item, "expired_exhibition")
                continue
            if start_dt is not None and start_dt > reference_date:
                reject(item, "upcoming_exhibition")
                continue

        detected_dates = envelope.get("detected_dates") or []
        if start_dt is not None and not _date_is_grounded(start_dt, verification_corpus, detected_dates):
            start_dt = None
        if end_dt is not None and not _date_is_grounded(end_dt, verification_corpus, detected_dates):
            end_dt = None
        if (
            start_dt is not None
            and end_dt is not None
            and start_dt.year == end_dt.year
            and start_dt.month == 1
            and start_dt.day == 1
            and end_dt.month == 12
            and end_dt.day == 31
        ):
            has_jan = bool(_JAN_REGEX.search(verification_corpus))
            has_dec = bool(_DEC_REGEX.search(verification_corpus))
            if not (has_jan and has_dec):
                start_dt = None
                end_dt = None

        if assertion_type in _POSITIVE_ASSERTIONS and physical:
            norm_subject = _norm_ws(subject)
            if _GENERIC_SECTION_SUBJECT.fullmatch(norm_subject):
                reject(item, "subject_not_bound")
                continue

            has_verified_active_range = (
                start_dt is not None and end_dt is not None and start_dt <= reference_date <= end_dt
            )
            matching_indices = [
                idx for idx, blk in enumerate(blocks)
                if norm_quote in _norm_ws(blk.get("text") or "").casefold()
            ]
            matching_texts = [blocks[idx].get("text") or "" for idx in matching_indices]
            neighbor_headings = [
                blocks[idx - 1].get("text") or ""
                for idx in matching_indices
                if idx > 0 and blocks[idx - 1].get("role") == "heading"
            ]
            governing_headings = [
                blocks[idx].get("section_heading") or ""
                for idx in matching_indices
                if blocks[idx].get("section_heading")
            ]
            heading_scope = " ".join([*neighbor_headings, *governing_headings])
            quote_scope = " ".join([norm_quote, *matching_texts])
            bind_parts = [quote_scope, heading_scope]
            if not _LISTING_PAGE_TYPE.search(page_type) and len(raw_claims) <= 1:
                bind_parts.append(title_and_crumbs)
                bind_parts.append(" ".join((envelope.get("headings") or [])[:1]))
            bind_norm = _norm_ws(" ".join(bind_parts)).casefold()
            tokens = [
                tok for tok in re.findall(r"[a-z0-9]{3,}", norm_subject.casefold())
                if tok not in _SUBJECT_STOPWORDS
            ] or re.findall(r"[a-z0-9]{2,}", norm_subject.casefold())
            if not tokens:
                reject(item, "subject_not_bound")
                continue
            required_hits = len(tokens) if len(tokens) <= 2 else max(2, (len(tokens) * 2 + 2) // 3)
            if sum(1 for tok in tokens if tok in bind_norm) < required_hits:
                reject(item, "subject_not_bound")
                continue

            local_text = " ".join([quote_scope, heading_scope, title_and_crumbs])
            hard_block = any(
                pat.search(local_text) for cue, pat in _STRONG_NEGATIVE_PATTERNS if cue in _HARD_NONPHYSICAL_CUES
            )
            any_local_cue = any(pat.search(local_text) for _cue, pat in _STRONG_NEGATIVE_PATTERNS)
            if hard_block or (any_local_cue and not has_verified_active_range):
                reject(item, "negative_cue_blocked")
                continue

            if subject_type == "exhibition":
                if is_editorial or is_editorial_url:
                    reject(item, "editorial_exhibition_blocked")
                    continue
                if not (
                    start_dt is not None
                    or end_dt is not None
                    or _EXHIBITION_ACTIVE_EVIDENCE.search(local_text)
                ):
                    reject(item, "missing_exhibition_display_evidence")
                    continue

            if subject_type == "artwork":
                evidence_scope = " ".join([quote_scope, heading_scope])
                has_explicit_display = (
                    bool(_ARTWORK_DISPLAY_EVIDENCE.search(evidence_scope))
                    and not bool(_PAST_DISPLAY_PROSE.search(evidence_scope))
                )
                has_prose_exhibition_link = (
                    (
                        has_verified_active_range
                        or bool(_PERMANENT_EXHIBITION_CUE.search(evidence_scope + " " + title_and_crumbs))
                    )
                    and not is_editorial_url
                    and not is_editorial
                    and bool(_EXHIBITION_MEMBERSHIP_PROSE.search(evidence_scope))
                    and len(_norm_ws(quote_scope)) >= 45
                )
                if not (has_explicit_display or has_prose_exhibition_link):
                    reject(item, "missing_artwork_display_evidence")
                    continue

        norm_subject_out = _norm_ws(subject)
        venue_out = _norm_ws(item["venue"]) if isinstance(item.get("venue"), str) and item["venue"].strip() else None
        claim_record = {
            "subject": norm_subject_out,
            "subject_type": subject_type,
            "assertion_type": assertion_type,
            "physical": physical,
            "venue": venue_out,
            "start_date": start_dt.isoformat() if start_dt else None,
            "end_date": end_dt.isoformat() if end_dt else None,
            "evidence_quote": _norm_ws(quote),
            "source_url": source_url,
        }
        dedup_key = (subject_type, norm_subject_out.casefold(), (venue_out or "").casefold())
        existing_idx = seen_claim_keys.get(dedup_key)
        if existing_idx is None:
            seen_claim_keys[dedup_key] = len(verified)
            verified.append(claim_record)
        else:
            prev = verified[existing_idx]
            prev_score = int(prev["start_date"] is not None) + int(prev["end_date"] is not None) + len(prev["evidence_quote"])
            cur_score = int(claim_record["start_date"] is not None) + int(claim_record["end_date"] is not None) + len(claim_record["evidence_quote"])
            if cur_score > prev_score:
                verified[existing_idx] = claim_record

    return {
        "page_type": page_type,
        "is_editorial_or_essay": is_editorial,
        "verified_claims": verified,
        "rejected_claims": rejected,
    }


def probe_page(
    url: str,
    body: bytes,
    content_type: str = "text/html",
    *,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    boilerplate_xpaths: Iterable[str] = (),
    embedded_json_snippets: list[str] | None = None,
    reference_date: date | None = None,
    cache: dict[str, dict[str, Any]] | None = None,
    requester: Callable[[list[dict[str, str]], str], dict[str, Any] | tuple[dict[str, Any], dict[str, Any]]] | None = None,
    selector=None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Run bounded LLM extraction over slimmed page content with deterministic claim verification."""
    ref_date = reference_date or date.today()
    resolved_model, resolved_base, resolved_key = _resolve_endpoint(model, base_url, api_key)
    payload = build_probe_payload(
        url,
        body,
        content_type,
        boilerplate_xpaths=boilerplate_xpaths,
        embedded_json_snippets=embedded_json_snippets,
        reference_date=ref_date,
        selector=selector,
    )
    shingle = payload["content_shingle_hash"]
    env = (payload["slim"].get("context_envelope") or {})
    snippets_digest = hashlib.sha256(
        "\n".join(str(s) for s in (embedded_json_snippets or ())).encode("utf-8")
    ).hexdigest()
    cache_key = (
        hashlib.sha256(
            json.dumps(
                [
                    url,
                    shingle,
                    env,
                    snippets_digest,
                    ref_date.isoformat(),
                    resolved_model,
                    PROMPT_VERSION,
                ],
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        if shingle
        else ""
    )
    if cache is not None and cache_key and cache_key in cache:
        cached = copy.deepcopy(cache[cache_key])
        cached["cache_hit"] = True
        return cached

    system_msg = (
        "You extract physical art exhibition and artwork on-view claims from slimmed museum/gallery HTML.\n"
        "Return strict JSON with keys: page_type (string), is_editorial_or_essay (boolean), and claims (array).\n"
        "Extract BOTH exhibition-level claims and explicitly named physical artwork claims (including works named inside "
        "exhibition prose or related-work cards that explicitly state current physical display or gallery room location). "
        "Always choose the verbatim quote that states the display status or room/gallery location (e.g. 'On display in 2.23', "
        "'currently on display'), NOT bare image captions ('Artist, Title, Year, Medium') or generic 'in the collection' mentions.\n"
        "On exhibition listing pages, extract ONLY currently active physical exhibitions (at most 15 items). "
        "For editorial essays, archived past exhibitions, online/virtual-only shows, podcasts, or catalog records without explicit "
        "current display evidence, return \"claims\": []. Never invent start_date or end_date when not written (use null).\n"
        "Each claim requires: subject, subject_type (exhibition|artwork), "
        "assertion_type (on_view|exhibition|not_on_view|online_only), physical (bool), venue (string|null), "
        "start_date (YYYY-MM-DD|null), end_date (YYYY-MM-DD|null), evidence_quote (exact verbatim substring >= 8 chars), "
        "and source_url."
    )
    messages = [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": payload["prompt_text"]},
    ]
    usage: dict[str, Any] = {}
    if requester is not None:
        resp = requester(messages, resolved_model)
        raw_json, usage = resp if isinstance(resp, tuple) else (resp, {})
    else:
        raw_json, usage = _openai_chat_request(
            messages, resolved_model, base_url=resolved_base, api_key=resolved_key, timeout=timeout,
        )

    checked = verify_llm_output(
        raw_json,
        url=url,
        slim=payload["slim"],
        verification_corpus=payload["verification_corpus"],
        reference_date=ref_date,
    )
    result = {
        "url": url,
        "model": resolved_model,
        "content_shingle_hash": shingle,
        "cache_hit": False,
        "est_tokens": payload["est_tokens"],
        "usage": usage,
        **checked,
    }
    if cache is not None and cache_key:
        cache[cache_key] = copy.deepcopy(result)
    return result


def induce_cluster_wrapper(
    alignment: dict[str, Any],
    *,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    requester: Callable[[list[dict[str, str]], str], dict[str, Any] | tuple[dict[str, Any], dict[str, Any]]] | None = None,
    validation_pages: Iterable[tuple[bytes, str]] | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Ask the LLM once per DOM cluster to map discovered variable_slots into semantic fields."""
    resolved_model, resolved_base, resolved_key = _resolve_endpoint(model, base_url, api_key)
    slots = alignment.get("variable_slots") or []
    containers = alignment.get("repeated_record_containers") or []
    allowed_xpaths = {
        item["xpath"] for item in slots if isinstance(item, dict) and item.get("xpath")
    } | {
        item["container_xpath"] for item in containers if isinstance(item, dict) and item.get("container_xpath")
    }

    prompt = json.dumps({
        "template_regularity": alignment.get("template_regularity"),
        "variable_slots": slots,
        "repeated_record_containers": containers,
    }, ensure_ascii=False, indent=2)
    messages = [
        {
            "role": "system",
            "content": (
                "Map aligned HTML template slots to canonical exhibition/artwork fields.\n"
                "Return strict JSON mapping any applicable keys among "
                f"{sorted(_WRAPPER_TARGET_FIELDS)} to the exact matching xpath string from the input (or null). "
                "Do not invent XPaths outside the input."
            ),
        },
        {"role": "user", "content": prompt},
    ]
    usage: dict[str, Any] = {}
    if requester is not None:
        resp = requester(messages, resolved_model)
        raw_json, usage = resp if isinstance(resp, tuple) else (resp, {})
    else:
        raw_json, usage = _openai_chat_request(
            messages, resolved_model, base_url=resolved_base, api_key=resolved_key, timeout=timeout,
        )

    mapping: dict[str, str] = {}
    rejected_fields: dict[str, Any] = {}
    for field, xpath in raw_json.items():
        if field not in _WRAPPER_TARGET_FIELDS or xpath is None:
            continue
        if isinstance(xpath, str) and xpath in allowed_xpaths:
            mapping[field] = xpath
        else:
            rejected_fields[field] = xpath

    validation_summary: dict[str, Any] | None = None
    if validation_pages is not None and mapping:
        field_hits: dict[str, int] = {k: 0 for k in mapping}
        tested = 0
        non_empty_pages = 0
        for p_body, p_ctype in validation_pages:
            tested += 1
            run = run_compiled_wrapper(mapping, p_body, p_ctype)
            if not run["empty"]:
                non_empty_pages += 1
            for field, val in run["fields"].items():
                if val:
                    field_hits[field] = field_hits.get(field, 0) + 1
        validation_summary = {
            "pages_tested": tested,
            "non_empty_pages": non_empty_pages,
            "per_field_fill_rate": {
                k: round(field_hits[k] / tested, 3) if tested else 0.0
                for k in mapping
            },
        }

    out: dict[str, Any] = {
        "model": resolved_model,
        "field_map": mapping,
        "rejected_fields": rejected_fields,
        "usage": usage,
    }
    if validation_summary is not None:
        out["validation_summary"] = validation_summary
    return out


def _eval_xpath_nodes(sel: Any, xpath: str) -> list[Any]:
    rel = f".{xpath}" if (xpath == "/body" or xpath.startswith("/body/")) else xpath
    try:
        return list(sel.xpath(rel))
    except ValueError:
        return []


def run_compiled_wrapper(
    field_map: dict[str, str],
    body: bytes,
    content_type: str = "text/html",
    *,
    selector: Any = None,
) -> dict[str, Any]:
    """Execute a 1-shot induced field_map deterministically against one HTML page at $0."""
    if selector is None:
        _, _, sel = parse_html_bytes(body, content_type)
    else:
        sel = selector
    if sel is None:
        return {"fields": {}, "non_empty_count": 0, "total_fields": len(field_map), "empty": True}

    extracted: dict[str, Any] = {}
    non_empty = 0
    for field, xpath in field_map.items():
        if not isinstance(xpath, str) or not xpath.strip():
            continue
        nodes = _eval_xpath_nodes(sel, xpath)
        if field == "record_container":
            items = [
                txt for el in nodes
                if (txt := _norm_ws(" ".join(el.xpath(".//text()[not(ancestor::script or ancestor::style)]").getall())))
            ]
            extracted[field] = items
            if items:
                non_empty += 1
        else:
            val: str | None = None
            for el in nodes:
                txt = _norm_ws(" ".join(el.xpath(".//text()[not(ancestor::script or ancestor::style)]").getall()))
                if txt:
                    val = txt
                    break
            extracted[field] = val
            if val is not None:
                non_empty += 1

    return {
        "fields": extracted,
        "non_empty_count": non_empty,
        "total_fields": len(field_map),
        "empty": non_empty == 0,
    }


def evaluate_wrapper_drift(
    records: list[dict[str, Any]],
    *,
    baseline_count: int | None = None,
    baseline_fill_rate: float | None = None,
    fill_rate_drop_threshold: float = 0.50,
    critical_fields: Iterable[str] = (),
    consecutive_empty_limit: int = 3,
    drop_ratio_threshold: float = 0.80,
) -> dict[str, Any]:
    """Flag wrapper drift after consecutive empty runs, count drops, or fill-rate drops."""
    reasons: list[str] = []
    non_empty_records = sum(1 for r in records if not r.get("empty", True))
    total_records = len(records)
    observed_fill_rate = round(non_empty_records / total_records, 3) if total_records else 0.0
    if (
        consecutive_empty_limit > 0
        and len(records) >= consecutive_empty_limit
        and all(r.get("empty", True) for r in records[-consecutive_empty_limit:])
    ):
        reasons.append("consecutive_empty_runs")
    if (
        baseline_count is not None
        and baseline_count > 0
        and non_empty_records < baseline_count * (1.0 - drop_ratio_threshold)
    ):
        reasons.append("count_drop_exceeded")
    if (
        baseline_fill_rate is not None
        and baseline_fill_rate > 0
        and total_records > 0
        and observed_fill_rate < baseline_fill_rate * (1.0 - fill_rate_drop_threshold)
    ):
        reasons.append("fill_rate_drop_exceeded")

    critical_list = list(critical_fields)
    per_field_fill_rate: dict[str, float] = {}
    if records:
        all_fields = {
            k for r in records for k in (r.get("fields") or {}).keys()
        } | set(critical_list)
        for field in sorted(all_fields):
            hits = sum(1 for r in records if bool((r.get("fields") or {}).get(field)))
            per_field_fill_rate[field] = round(hits / total_records, 3)
        if any(per_field_fill_rate.get(cf, 0.0) == 0.0 for cf in critical_list):
            reasons.append("critical_field_empty")

    return {
        "quarantine": bool(reasons),
        "reasons": reasons,
        "non_empty_records": non_empty_records,
        "total_records": total_records,
        "fill_rate": observed_fill_rate,
        "per_field_fill_rate": per_field_fill_rate,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run verified slimmed LLM probe on a local HTML file")
    parser.add_argument("--url", required=True, help="Canonical URL of the captured page")
    parser.add_argument("--file", type=Path, required=True, help="Path to local HTML snapshot")
    parser.add_argument("--content-type", default="text/html; charset=utf-8")
    parser.add_argument("--model", default=None, help=f"Model name (default: {DEFAULT_MODEL})")
    parser.add_argument("--reference-date", default=None, help="ISO YYYY-MM-DD verification reference date")
    args = parser.parse_args(argv)
    try:
        ref_dt = date.fromisoformat(args.reference_date) if args.reference_date else None
        out = probe_page(
            args.url,
            args.file.read_bytes(),
            args.content_type,
            model=args.model,
            reference_date=ref_dt,
        )
    except (RuntimeError, ValueError, OSError, httpx.HTTPError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

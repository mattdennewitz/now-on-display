"""Bounded, deterministically verified LLM probe & 1-shot wrapper induction (default: upstage/solar-mini-4-5)."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable
from datetime import date
import json
import os
from pathlib import Path
import re
from typing import Any

import httpx

from .template_align import slim_for_model
from .urls import canonical_host_equivalent

DEFAULT_MODEL = "upstage/solar-mini-4-5"
DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"

_VALID_SUBJECT_TYPES = frozenset({"exhibition", "artwork"})
_VALID_ASSERTION_TYPES = frozenset({"on_view", "exhibition", "not_on_view", "online_only"})
_POSITIVE_ASSERTIONS = frozenset({"on_view", "exhibition"})
_STRONG_NEGATIVE_CUES = frozenset({
    "past exhibition",
    "archived exhibition",
    "exhibition archive",
    "ended",
    "upcoming",
    "online viewing room",
    "online only",
    "online-only",
    "virtual exhibition",
    "sold",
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


def _norm_ws(text: str) -> str:
    return " ".join(text.split())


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
    context_cues = set(envelope.get("negative_control_cues") or []) & _STRONG_NEGATIVE_CUES

    verified: list[dict[str, Any]] = []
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
            if end_dt is not None and end_dt < reference_date:
                reject(item, "expired_exhibition")
                continue
            if start_dt is not None and start_dt > reference_date:
                reject(item, "upcoming_exhibition")
                continue
            has_verified_active_range = (
                start_dt is not None and end_dt is not None and start_dt <= reference_date <= end_dt
            )
            quote_cues = {cue for cue in _STRONG_NEGATIVE_CUES if cue in norm_quote}
            if (quote_cues or context_cues) and not has_verified_active_range:
                reject(item, "negative_cue_blocked")
                continue

        verified.append({
            "subject": _norm_ws(subject),
            "subject_type": subject_type,
            "assertion_type": assertion_type,
            "physical": physical,
            "venue": _norm_ws(item["venue"]) if isinstance(item.get("venue"), str) and item["venue"].strip() else None,
            "start_date": start_dt.isoformat() if start_dt else None,
            "end_date": end_dt.isoformat() if end_dt else None,
            "evidence_quote": _norm_ws(quote),
            "source_url": source_url,
        })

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
    if cache is not None and shingle and shingle in cache:
        cached = dict(cache[shingle])
        cached["cache_hit"] = True
        return cached

    system_msg = (
        "You extract physical art exhibition and artwork on-view claims from slimmed museum/gallery HTML.\n"
        "Return strict JSON with keys: page_type (string), is_editorial_or_essay (boolean), and claims (array).\n"
        "On exhibition listing pages, extract ONLY currently active physical exhibitions (at most 15 items). "
        "For past/archived exhibition listings, editorial essays, or online-only rooms without active physical display, "
        "return \"claims\": [] rather than enumerating historical entries.\n"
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
    if cache is not None and shingle:
        cache[shingle] = dict(result)
    return result


def induce_cluster_wrapper(
    alignment: dict[str, Any],
    *,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    requester: Callable[[list[dict[str, str]], str], dict[str, Any] | tuple[dict[str, Any], dict[str, Any]]] | None = None,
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

    return {
        "model": resolved_model,
        "field_map": mapping,
        "rejected_fields": rejected_fields,
        "usage": usage,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run verified slimmed LLM probe on a local HTML file")
    parser.add_argument("--url", required=True, help="Canonical URL of the captured page")
    parser.add_argument("--file", type=Path, required=True, help="Path to local HTML snapshot")
    parser.add_argument("--content-type", default="text/html; charset=utf-8")
    parser.add_argument("--model", default=None, help=f"Model name (default: {DEFAULT_MODEL})")
    args = parser.parse_args(argv)
    out = probe_page(
        args.url,
        args.file.read_bytes(),
        args.content_type,
        model=args.model,
    )
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

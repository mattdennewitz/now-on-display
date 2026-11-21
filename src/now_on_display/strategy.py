"""Interpret crawl facts without access to experiment reference labels."""

from collections import Counter, defaultdict
from datetime import date
import re

from .urls import origin


def name_key(text):
    return " ".join(text.casefold().split())


def _institution_key(text):
    # Normalize only presentation variants; never match by hostname or a
    # shortened name. Multiple records sharing the result stay ambiguous.
    return name_key(re.sub(r"\s+&\s+", " and ", text))


def _applicability(claim, captured_at):
    if not captured_at:
        return "unknown"
    observed = date.fromisoformat(captured_at[:10])
    start = claim.get("start_date")
    end = claim.get("end_date")
    if end and date.fromisoformat(end) < observed:
        return "past"
    if start and date.fromisoformat(start) > observed:
        return "future"
    if start and end:
        return "active"
    return "unknown"


def _on_view_at_capture(claim):
    if not claim["observed_at"] or not claim["physical"] or claim.get("subject_type") != "artwork":
        return False
    if claim["assertion_type"] == "exhibition":
        return claim["applicability"] == "active"
    return claim["assertion_type"] == "on_view" and claim["applicability"] not in {"past", "future"}


def _mark_conflicts(claims):
    negatives = defaultdict(list)
    for claim in claims:
        if claim["assertion_type"] in {"not_on_view", "online_only"} and claim["applicability"] in {"active", "unknown"}:
            negatives[_observation_key(claim)].append(claim)
    for claim in claims:
        if not claim["positive_display_assertion"] or claim["institution_id"] is None:
            continue
        conflicts = [
            {"url": other["url"], "location": other["location"], "quote": other["quote"]}
            for other in negatives.get(_observation_key(claim), ())
            if not other.get("venue") or not claim.get("venue") or name_key(other["venue"]) == name_key(claim["venue"])
        ]
        if conflicts:
            claim["positive_display_assertion"] = False
            claim["conflicting_evidence"] = conflicts


def _observation_key(claim):
    return (claim["institution_id"], claim.get("subject_type"), name_key(claim["subject"]),
            (claim["observed_at"] or "")[:10])


def enrich(result):
    """Build append-only strategy facts for the observed snapshots."""
    claims, routes, unresolved = [], [], []
    names = {}
    for institution in result["institutions"]:
        names.setdefault(_institution_key(institution["name"]), []).append(institution["id"])
    snapshots = {}
    for url, page in sorted(result["pages"].items()):
        parsed = page.get("classification") or {}
        if not parsed or parsed.get("page_type") == "unknown":
            if page.get("selected") or page.get("fetched"):
                unresolved.append({"url": url, "reason": page.get("reason") or "interpretation_unknown"})
        if parsed:
            key = (page.get("final_url") or url, page.get("request_index"))
            if key not in snapshots:
                snapshots[key] = [parsed, page.get("captured_at"), bool(page.get("selected"))]
            elif page.get("selected"):
                snapshots[key][2] = True
    for (url, request_index), (parsed, captured_at, selected) in snapshots.items():
        for claim in parsed.get("claims", []):
            institutions = names.get(_institution_key(claim.get("institution") or ""), [])
            row = {
                **claim, "url": url, "observed_at": captured_at,
                "applicability": _applicability(claim, captured_at),
                "institution_id": institutions[0] if len(institutions) == 1 else None,
                "request_index": request_index,
            }
            row["positive_display_assertion"] = _on_view_at_capture(row)
            claims.append(row)
        category = {
            "collection_index": "collection_listing", "exhibition_index": "exhibition_listing",
            "exhibition_detail": "exhibition_detail", "object_detail": "object_detail",
            "visit_location": "venue_information",
        }.get(parsed.get("page_type"))
        if parsed.get("adapter", "").casefold().startswith(("omeka", "iiif")) and parsed.get("linked_candidate_urls"):
            category = "structured_feed"
        if category and parsed.get("evidence_fields"):
            routes.append({
                "url": url, "kind": category, "fields": parsed["evidence_fields"],
                "evidence": parsed.get("evidence", []), "sample_count": int(selected),
                "fetchability": "archived_response", "proposed_revisit_unit": url,
            })
    _mark_conflicts(claims)
    attempts = result.get("attempts", [])
    per_phase = {}
    for attempt in attempts:
        phase = per_phase.setdefault(attempt["phase"], {"requests": 0, "decoded_bytes": 0, "simulated_elapsed_ms": 0})
        phase["requests"] += 1
        phase["decoded_bytes"] += attempt.get("bytes") or 0
        phase["simulated_elapsed_ms"] += attempt.get("elapsed_ms") or 0
    return {
        **result, "claims": claims, "acquisition_routes": routes, "unresolved": unresolved,
        "origins": sorted({origin(result["entry_url"]), *(origin(row["url"]) for row in attempts)}),
        "as_of_capture": max((item[1] for item in snapshots.values() if item[1]), default=None),
        "observed_cost": {
            "basis": "archive replay; not network timings or invoice cost",
            "denominator": "one canonical source", "phases": per_phase,
            "requests": len(attempts), "decoded_bytes": sum(row["decoded_bytes"] for row in per_phase.values()),
            "attempt_errors": dict(Counter(row["error"] for row in attempts if row.get("error"))),
        },
    }

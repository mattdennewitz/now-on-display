"""Interpret crawl facts without access to experiment reference labels."""

from collections import Counter, defaultdict
from datetime import date
import re
import unicodedata
from urllib.parse import parse_qsl, urlsplit

from .discovery import url_topics
from .recon import is_inverted_facet_param
from .urls import origin

_FOLD_CHARS = str.maketrans({"œ": "oe", "æ": "ae", "ß": "ss", "ø": "o", "ł": "l"})
_GENERIC_INSTITUTION_WORDS = frozenset({
    "the", "of", "and", "for", "in", "at", "de", "la", "le", "les", "des", "du",
    "van", "het", "der", "die", "das", "und", "di", "del", "della",
    "art", "arts", "fine", "modern", "contemporary", "museum", "museums",
    "gallery", "galleries", "center", "centre", "foundation", "institute",
    "institution", "society", "collection", "collections", "national", "city",
    "state", "university", "public", "kunsthalle", "museo", "musee",
})


def name_key(text):
    return " ".join(text.casefold().split())


def _fold_words(text):
    lowered = text.lower().translate(_FOLD_CHARS)
    decomposed = unicodedata.normalize("NFKD", lowered)
    ascii_ish = "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")
    ascii_ish = re.sub(r"\s+&\s+", " and ", ascii_ish)
    return re.findall(r"[a-z0-9]+", ascii_ish)


def _institution_key(text):
    # Normalize presentation variants and diacritics; keep multi-institution
    # shared domains strict.
    words = _fold_words(text)
    if words and words[0] == "the":
        words = words[1:]
    return " ".join(words)


def _institution_match(publisher_text, institutions, names_map):
    if not publisher_text:
        return None, "source_only"
    key = _institution_key(publisher_text)
    matched = names_map.get(key, [])
    if len(matched) == 1:
        return matched[0], "exact_name_match"
    if len(matched) > 1:
        return None, "source_only"
    if len(institutions) == 1:
        pub_tokens = set(_fold_words(publisher_text)) - {"the"}
        inst_tokens = set(_fold_words(institutions[0]["name"])) - {"the"}
        distinctive = pub_tokens - _GENERIC_INSTITUTION_WORDS
        if pub_tokens and pub_tokens <= inst_tokens and len(distinctive) >= 1:
            return institutions[0]["id"], "unambiguous_single_source_alias"
    return None, "source_only"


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


def _route_readiness(render_mode, category, has_claims, access_state):
    if access_state in {"waf_or_bot_challenge", "login_or_consent_wall"}:
        return "blocked"
    if render_mode == "direct_structured_api" or category == "structured_feed":
        return "ready_for_strategy"
    if render_mode == "hydrated_json_in_html":
        return "ready_for_strategy" if has_claims else "needs_api_probe"
    if render_mode == "js_shell_requires_browser":
        return "needs_browser_probe"
    if has_claims:
        return "ready_for_strategy"
    if category in {"collection_listing", "exhibition_listing", "exhibition_detail", "object_detail"}:
        return "needs_llm_probe"
    return "no_display_signal"


def _build_recon_dossier(result, routes, claims):
    pages = result.get("pages", {})
    families = result.get("families", {})
    family_meta = result.get("family_meta", {})
    render_counts = Counter()
    barrier_counts = Counter()
    endpoints_seen = {}
    stack_hints = []
    fetched_urls = {url for url, p in pages.items() if p.get("fetched")}

    for url, page in sorted(pages.items()):
        recon = page.get("recon") or {}
        if not recon:
            continue
        rm = recon.get("render_mode")
        if rm and rm != "unknown":
            render_counts[rm] += 1
        acc = recon.get("access_state")
        if acc and acc not in {"ok", "non_html_structured"}:
            barrier_counts[acc] += 1
        for hint in recon.get("stack_hints", []):
            if hint not in stack_hints:
                stack_hints.append(hint)
        for ep in recon.get("discovered_endpoints", []):
            ep_url = ep.get("url")
            kind = ep.get("kind")
            if not ep_url or not kind:
                continue
            if kind == "inverted_facet":
                is_verified = any(
                    (u == ep_url or u.startswith(ep_url + "?"))
                    and (pages[u].get("recon") or {}).get("access_state") == "ok"
                    and any(is_inverted_facet_param(k, u) for k, _ in parse_qsl(urlsplit(u).query, keep_blank_values=True))
                    for u in fetched_urls
                )
            else:
                is_verified = (
                    ep_url in fetched_urls
                    and (pages[ep_url].get("recon") or {}).get("access_state") in {"ok", "non_html_structured"}
                )
            key = (ep_url, kind)
            if key not in endpoints_seen:
                endpoints_seen[key] = {
                    **ep,
                    "discovered_on": url,
                    "verified": is_verified,
                }
            elif is_verified:
                endpoints_seen[key]["verified"] = True

    dominant_render = render_counts.most_common(1)[0][0] if render_counts else "unknown"
    stop_reason = result.get("stop_reason")
    status = result.get("status")
    redirect_candidate = result.get("canonical_redirect_candidate")
    inverted_facets = [ep for ep in endpoints_seen.values() if ep.get("kind") == "inverted_facet"]
    verified_facets = [ep for ep in inverted_facets if ep.get("verified")]
    unverified_facets = [ep for ep in inverted_facets if not ep.get("verified")]
    has_meaningful_embedded_json = dominant_render == "hydrated_json_in_html" or any(
        e.get("source_kind") in {"__NEXT_DATA__", "__NUXT_DATA__", "inline_json"}
        and (
            bool(e.get("record_array_paths"))
            or (
                e.get("bytes", 0) >= 512
                and bool(set(e.get("signal_groups", ())) & {"temporal", "location", "status"})
            )
        )
        for p in pages.values()
        for e in (p.get("recon") or {}).get("embedded_data", [])
    )
    has_wrapper_inducible = any(
        (fam.get("template_alignment") or {}).get("template_regularity") in {"templated_slots", "repeated_records"}
        for fam in families.values()
    )
    fetched_html_recons = [
        p.get("recon") or {}
        for p in pages.values()
        if p.get("fetched") and (p.get("recon") or {}).get("dom_fingerprint")
    ]
    is_gallery = any(inst.get("kind") == "gallery" for inst in (result.get("institutions") or ()))
    has_exhibition_surface = any(
        bool(url_topics(u) & {"exhibition", "visit"})
        or ((p.get("recon") or {}).get("dom_geometry") or {}).get("date_density", 0) >= 1.0
        for u, p in pages.items()
        if p.get("fetched")
    ) or any(c.get("positive_display_assertion") for c in claims)
    all_editorial_only = (
        bool(fetched_html_recons)
        and not is_gallery
        and not has_exhibition_surface
        and all(r.get("structural_archetype") == "essay_or_editorial_candidate" for r in fetched_html_recons)
        and not any(
            (fam.get("template_alignment") or {}).get("template_regularity") in {"templated_slots", "repeated_records"}
            for fam in families.values()
        )
    )

    if status == "blocked" and stop_reason in {"robots_disallowed", "robots_unavailable"}:
        recommended_tier = "blocked"
        readiness_summary = "blocked_robots"
    elif status == "blocked" and redirect_candidate:
        recommended_tier = "manual_review"
        readiness_summary = "canonical_redirect_needed"
    elif (
        barrier_counts.get("waf_or_bot_challenge")
        and not render_counts.get("direct_ssr_html")
        and not render_counts.get("direct_structured_api")
        and not render_counts.get("hydrated_json_in_html")
    ):
        recommended_tier = "blocked"
        readiness_summary = "blocked_waf"
    elif dominant_render == "direct_structured_api" or any(r["kind"] == "structured_feed" for r in routes):
        recommended_tier = "direct_http"
        readiness_summary = "direct_api_available"
    elif verified_facets:
        recommended_tier = "direct_http"
        readiness_summary = "inverted_facet_available"
    elif dominant_render == "js_shell_requires_browser":
        recommended_tier = "needs_browser_probe"
        readiness_summary = "needs_browser_probe"
    elif any(c["positive_display_assertion"] for c in claims):
        recommended_tier = "direct_http"
        readiness_summary = "direct_ssr_ready"
    elif has_meaningful_embedded_json:
        recommended_tier = "direct_http"
        readiness_summary = "embedded_json_available"
    elif unverified_facets:
        recommended_tier = "direct_http"
        readiness_summary = "needs_facet_probe"
    elif has_wrapper_inducible:
        recommended_tier = "direct_http"
        readiness_summary = "wrapper_inducible_html"
    elif all_editorial_only and not endpoints_seen:
        recommended_tier = "skip"
        readiness_summary = "reject_editorial_only"
    elif routes or (fetched_html_recons and (is_gallery or has_exhibition_surface)):
        recommended_tier = "direct_http"
        readiness_summary = "needs_llm_template_probe"
    else:
        recommended_tier = "manual_review" if status in {"blocked", "failed"} else "direct_http"
        readiness_summary = "no_useful_surface_found"

    surface_map = []
    for fkey, fam in sorted(families.items()):
        meta = family_meta.get(fkey, {})
        sample_urls = fam.get("samples", [])
        f_renders = sorted({
            (pages.get(u, {}).get("recon") or {}).get("render_mode")
            for u in sample_urls
            if (pages.get(u, {}).get("recon") or {}).get("render_mode")
        })
        f_embedded = sorted({
            emb.get("source_kind")
            for u in sample_urls
            for emb in (pages.get(u, {}).get("recon") or {}).get("embedded_data", [])
            if emb.get("source_kind")
        })
        f_signals = sorted({
            sig
            for u in sample_urls
            for sig in (pages.get(u, {}).get("recon") or {}).get("enumeration_signals", [])
        })
        f_fields = sorted({
            field
            for u in sample_urls
            for field in (pages.get(u, {}).get("classification") or {}).get("evidence_fields", [])
        })
        f_dom_fps = sorted({
            (pages.get(u, {}).get("recon") or {}).get("dom_fingerprint")
            for u in sample_urls
            if (pages.get(u, {}).get("recon") or {}).get("dom_fingerprint")
        })
        f_archetypes = sorted({
            (pages.get(u, {}).get("recon") or {}).get("structural_archetype")
            for u in sample_urls
            if (pages.get(u, {}).get("recon") or {}).get("structural_archetype")
        })
        surface_map.append({
            "family_key": fkey,
            "url_count": meta.get("url_count", len(fam.get("urls", []))),
            "locales": meta.get("locales", []),
            "sample_count": len(sample_urls),
            "label": fam.get("label"),
            "mixed": fam.get("mixed", False),
            "render_modes": f_renders,
            "embedded_data_types": f_embedded,
            "enumeration_signals": f_signals,
            "evidence_fields": f_fields,
            "dom_fingerprints": f_dom_fps,
            "structural_archetypes": f_archetypes,
            "template_alignment": fam.get("template_alignment") or meta.get("template_alignment"),
        })

    return {
        "access_profile": {
            "entry_url": result.get("entry_url"),
            "canonical_entry_url": result.get("canonical_entry_url") or result.get("entry_url"),
            "canonical_redirect_candidate": redirect_candidate,
            "robots_statuses": result.get("robots_statuses", {}),
            "crawl_delay": result.get("crawl_delay", 0),
            "dominant_render_mode": dominant_render,
            "barriers": dict(barrier_counts),
            "inverted_facets": inverted_facets,
            "recommended_fetch_tier": recommended_tier,
        },
        "surface_map": surface_map,
        "dom_clusters": result.get("dom_clusters", []),
        "discovered_endpoints": list(endpoints_seen.values()),
        "stack_hints": stack_hints,
        "readiness_summary": readiness_summary,
    }


def enrich(result):
    """Build append-only strategy facts for the observed snapshots."""
    claims, routes, unresolved = [], [], []
    names = {}
    for institution in result["institutions"]:
        names.setdefault(_institution_key(institution["name"]), []).append(institution["id"])
    snapshots = {}
    page_by_snapshot = {}
    for url, page in sorted(result["pages"].items()):
        parsed = page.get("classification") or {}
        if not parsed or parsed.get("page_type") == "unknown":
            if page.get("selected") or page.get("fetched"):
                unresolved.append({"url": url, "reason": page.get("reason") or "interpretation_unknown"})
        if parsed:
            key = (page.get("final_url") or url, page.get("request_index"))
            if key not in snapshots:
                snapshots[key] = [parsed, page.get("captured_at"), bool(page.get("selected"))]
                page_by_snapshot[key] = page
            elif page.get("selected"):
                snapshots[key][2] = True
                if page.get("family_key"):
                    page_by_snapshot[key] = page
    family_meta = result.get("family_meta", {})
    for (url, request_index), (parsed, captured_at, selected) in snapshots.items():
        page = page_by_snapshot[(url, request_index)]
        recon = page.get("recon") or {}
        fkey = page.get("family_key")
        page_claims = []
        for claim in parsed.get("claims", []):
            inst_id, attr_basis = _institution_match(
                claim.get("institution") or "", result["institutions"], names,
            )
            row = {
                **claim, "url": url, "observed_at": captured_at,
                "applicability": _applicability(claim, captured_at),
                "institution_id": inst_id,
                "attribution_basis": attr_basis,
                "request_index": request_index,
            }
            row["positive_display_assertion"] = _on_view_at_capture(row)
            claims.append(row)
            page_claims.append(row)
        category = {
            "collection_index": "collection_listing", "exhibition_index": "exhibition_listing",
            "exhibition_detail": "exhibition_detail", "object_detail": "object_detail",
            "visit_location": "venue_information",
        }.get(parsed.get("page_type"))
        adapter_low = parsed.get("adapter", "").casefold()
        if adapter_low.startswith(("omeka", "iiif", "feed", "json-feed", "json-api")) and (
            parsed.get("linked_candidate_urls") or parsed.get("evidence_fields")
        ):
            category = "structured_feed"
        has_embedded_records = any(
            emb.get("record_array_paths") for emb in recon.get("embedded_data", [])
        )
        if not category and has_embedded_records:
            category = "embedded_json_page"
        if category and (parsed.get("evidence_fields") or category in {"structured_feed", "embedded_json_page"}):
            routes.append({
                "url": url, "kind": category, "fields": parsed.get("evidence_fields", []),
                "evidence": parsed.get("evidence", []), "sample_count": int(selected),
                "fetchability": "archived_response", "proposed_revisit_unit": fkey or url,
                "family_key": fkey,
                "url_count": family_meta.get(fkey, {}).get("url_count", 1) if fkey else 1,
                "render_mode": recon.get("render_mode", "unknown"),
                "enumeration_signals": recon.get("enumeration_signals", []),
                "readiness": _route_readiness(
                    recon.get("render_mode", "unknown"), category,
                    any(c["positive_display_assertion"] for c in page_claims),
                    recon.get("access_state", "ok"),
                ),
            })
    _mark_conflicts(claims)
    attempts = result.get("attempts", [])
    per_phase = {}
    for attempt in attempts:
        phase = per_phase.setdefault(attempt["phase"], {"requests": 0, "decoded_bytes": 0, "simulated_elapsed_ms": 0})
        phase["requests"] += 1
        phase["decoded_bytes"] += attempt.get("bytes") or 0
        phase["simulated_elapsed_ms"] += attempt.get("elapsed_ms") or 0
    enriched = {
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
    enriched["recon_dossier"] = _build_recon_dossier(enriched, routes, claims)
    existing_routes = {(r["url"], r["kind"]) for r in routes}
    for facet in enriched["recon_dossier"]["access_profile"].get("inverted_facets", []):
        f_url = facet.get("url")
        if f_url and (f_url, "inverted_facet") not in existing_routes:
            existing_routes.add((f_url, "inverted_facet"))
            routes.append({
                "url": f_url,
                "kind": "inverted_facet",
                "fields": ["explicit_display_status", "pagination_or_object_links"],
                "evidence": [],
                "sample_count": int(bool(facet.get("verified"))),
                "fetchability": "archived_response" if facet.get("verified") else "discovered_endpoint",
                "proposed_revisit_unit": f_url,
                "family_key": None,
                "url_count": 1,
                "render_mode": "direct_ssr_html",
                "enumeration_signals": ["inverted_facet"],
                "params": facet.get("params", []),
                "readiness": "ready_for_strategy",
            })
    return enriched

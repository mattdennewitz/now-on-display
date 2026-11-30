"""Read the frozen reference only after replay; never use it to select requests."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from .archive import Archive, Digest, Record
from .strategy import name_key
from .urls import canonical_url

POLICIES = ("link-first", "sitemap-families")
ALL_POLICIES = ("link-first", "sitemap-families", "adaptive-recon")
SPLITS = ("development", "holdout")
STAGES = ("discovery", "selection", "fetching", "interpretation")


class Reviewer(Record):
    id: str = Field(min_length=1)
    budget_minutes: int = Field(gt=0)


class ReferenceClaim(Record):
    subject: str = Field(min_length=1)
    institution_id: Digest | None
    assertion_type: Literal["on_view", "not_on_view", "exhibition", "online_only", "contradictory"]
    physical: bool
    venue: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    quote: str = Field(min_length=1)
    location: str = Field(min_length=1)
    ambiguous: bool = False


class ReferenceEvidence(Record):
    field: str = Field(min_length=1)
    quote: str = Field(min_length=1)
    location: str = Field(min_length=1)
    subject: str | None = None


class ReferencePage(Record):
    url: str
    fields: list[str]
    claims: list[ReferenceClaim]
    evidence: list[ReferenceEvidence] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_page(self):
        if canonical_url(self.url) != self.url or not (self.fields or self.claims or self.evidence):
            raise ValueError("reference pages must have a canonical URL and review labels")
        return self


class ReferenceSource(Record):
    source_id: Digest
    status: Literal["reviewed", "not_reviewable"]
    pages: list[ReferencePage]

    @model_validator(mode="after")
    def validate_pages(self):
        if self.status == "not_reviewable" and self.pages:
            raise ValueError("an unreviewable source cannot have reference pages")
        if len({page.url for page in self.pages}) != len(self.pages):
            raise ValueError("duplicate reference page")
        return self


class Adjudication(Record):
    candidate_id: Digest
    supported: bool
    evidence: str = Field(min_length=1)


class Reference(Record):
    schema_version: Literal[1]
    manifest_sha256: Digest
    frozen_at: str = Field(min_length=1)
    reviewers: list[Reviewer] = Field(min_length=2)
    sources: list[ReferenceSource]
    adjudications: list[Adjudication] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_review(self):
        for values in (
            [item.id for item in self.reviewers], [item.source_id for item in self.sources],
            [item.candidate_id for item in self.adjudications],
        ):
            if len(values) != len(set(values)):
                raise ValueError("duplicate reviewer, source or adjudication")
        return self


def load_reference(path: Path, archive: Archive) -> Reference:
    reference = Reference.model_validate_json(path.read_bytes())
    if reference.manifest_sha256 != archive.digest:
        raise ValueError("reference inventory was not frozen against this exact manifest")
    sources = {source["source_id"]: {row["id"] for row in source["institutions"]} for source in archive.sources}
    for source in reference.sources:
        if source.source_id not in sources:
            raise ValueError("reference includes a source outside the cohort")
        for page in source.pages:
            response = archive.get(page.url)
            if response is None or response.error or not response.status or not 200 <= response.status < 300:
                raise ValueError("reference page isn't backed by a successful archived response")
            for claim in page.claims:
                if claim.institution_id is not None and claim.institution_id not in sources[source.source_id]:
                    raise ValueError("reference claim credits an institution outside its source")
    return reference


def _claims_match(claim, label):
    if label.ambiguous or name_key(claim["subject"]) != name_key(label.subject):
        return False
    fields = ("institution_id", "assertion_type", "physical", "venue", "start_date", "end_date", "quote", "location")
    return all(claim.get(field) == getattr(label, field) for field in fields)


def _first_missed(expected, page, claims):
    for stage, flag in zip(STAGES, ("discovered", "selected", "fetched")):
        if not page.get(flag):
            return stage
    result = page.get("classification") or {}
    if not set(expected.fields).issubset(result.get("evidence_fields", [])):
        return "interpretation"
    if any(label.model_dump() not in result.get("evidence", []) for label in expected.evidence):
        return "interpretation"
    if any(not any(_claims_match(claim, label) for claim in claims) for label in expected.claims if not label.ambiguous):
        return "interpretation"
    return None


def _candidate(source_id, claim):
    data = {
        key: value for key, value in claim.items()
        if key not in {"request_index", "positive_display_assertion", "attribution_basis"}
    }
    data["source_id"] = source_id
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest(), data


def _summary(runs, references, resolutions, queue):
    stages, misses, stops, denials = Counter(), Counter(), Counter(), Counter()
    credited = set()
    observed = set()
    details, unsupported, pending = [], [], []
    requests = byte_count = reviewable = useful = supported = archive_misses = 0
    invalid_archive_bodies = 0
    first = None
    barrier_sources, endpoints_by_kind, readiness_counts = Counter(), Counter(), Counter()
    canonical_redirect_candidates = embedded_json_sources = endpoints_total = 0
    inverted_facets_found = wrapper_inducible_families = editorial_prose_families = dom_clusters_total = 0
    sources_with_any_barrier = 0
    for run in runs:
        source_id = run["source_id"]
        reference = references.get(source_id)
        if reference is not None and reference.status == "reviewed":
            reviewable += 1
        stops[run["status"]] += 1
        cost = run["observed_cost"]
        archive_misses += cost["attempt_errors"].get("archive_miss", 0)
        invalid_archive_bodies += cost["attempt_errors"].get("invalid_archive_body", 0)
        denials.update(row["reason"] for row in run.get("access", []))
        dossier = run.get("recon_dossier") or {}
        access_prof = dossier.get("access_profile") or {}
        if access_prof.get("canonical_redirect_candidate"):
            canonical_redirect_candidates += 1
        inverted_facets_found += len(access_prof.get("inverted_facets") or [])
        dom_clusters_total += len(dossier.get("dom_clusters") or [])
        for surf in dossier.get("surface_map") or []:
            reg = (surf.get("template_alignment") or {}).get("template_regularity")
            if reg in {"templated_slots", "repeated_records"}:
                wrapper_inducible_families += 1
            elif reg == "freeform_prose":
                editorial_prose_families += 1
        has_barrier = False
        for barrier_name, b_count in (access_prof.get("barriers") or {}).items():
            if b_count:
                barrier_sources[barrier_name] += 1
                has_barrier = True
        if has_barrier:
            sources_with_any_barrier += 1
        eps = dossier.get("discovered_endpoints") or []
        endpoints_total += len(eps)
        for ep in eps:
            if ep_kind := ep.get("kind"):
                endpoints_by_kind[ep_kind] += 1
        if any((p.get("recon") or {}).get("embedded_data") for p in run.get("pages", {}).values()):
            embedded_json_sources += 1
        if r_summary := dossier.get("readiness_summary"):
            readiness_counts[r_summary] += 1
        expected = {page.url: page for page in reference.pages} if reference else {}
        expected_claims = {}
        for url, label in expected.items():
            final_url = run["pages"].get(url, {}).get("final_url") or url
            expected_claims.setdefault(final_url, []).extend(label.claims)
        claims_by_url = {}
        positives = []
        for claim in run["claims"]:
            claims_by_url.setdefault(claim["url"], []).append(claim)
            if not claim["positive_display_assertion"]:
                continue
            candidate_id, candidate = _candidate(source_id, claim)
            resolution = resolutions.get(candidate_id)
            if any(_claims_match(claim, label) for label in expected_claims.get(claim["url"], ())):
                verdict = "supported"
            elif resolution is not None:
                verdict = "supported" if resolution.supported else "unsupported"
            else:
                verdict = "needs_blind_review"
                queue[candidate_id] = {"candidate_id": candidate_id, **candidate}
            positives.append({"candidate_id": candidate_id, "verdict": verdict, **claim})
            if verdict == "supported" and candidate_id not in observed:
                supported += 1
                observed.add(candidate_id)
                if claim["institution_id"] is not None:
                    credited.add(claim["institution_id"])
                if claim["request_index"] is not None:
                    position = requests + claim["request_index"]
                    first = position if first is None else min(first, position)
            elif verdict == "unsupported":
                unsupported.append(candidate_id)
            elif verdict == "needs_blind_review":
                pending.append(candidate_id)
        labels = []
        for url, item in sorted(expected.items()):
            useful += 1
            page = run["pages"].get(url, {})
            missed = _first_missed(item, page, claims_by_url.get(page.get("final_url") or url, []))
            for stage in STAGES[:STAGES.index(missed) if missed else len(STAGES)]:
                stages[stage] += 1
            if missed:
                misses[missed] += 1
            labels.append({"url": url, "first_missed_stage": missed, "page_outcome": page.get("reason")})
        details.append({"source_id": source_id, "reviewed_useful_pages": labels, "display_assertions": positives})
        requests += cost["requests"]
        byte_count += cost["decoded_bytes"]
    return {
        "reviewed_sources": reviewable, "reviewed_useful_pages": useful,
        "stages_reached": {stage: stages[stage] for stage in STAGES},
        "first_missed_stages": {stage: misses[stage] for stage in STAGES},
        "useful_pages_discovered_rate": round(stages["discovery"] / useful, 4) if useful else None,
        "useful_pages_fetched_rate": round(stages["fetching"] / useful, 4) if useful else None,
        "recon_summary": {
            "sources_with_barriers": dict(barrier_sources),
            "sources_with_any_barrier": sources_with_any_barrier,
            "canonical_redirect_candidates": canonical_redirect_candidates,
            "discovered_endpoints_total": endpoints_total,
            "endpoints_by_kind": dict(endpoints_by_kind),
            "inverted_facets_found": inverted_facets_found,
            "wrapper_inducible_families": wrapper_inducible_families,
            "editorial_prose_families": editorial_prose_families,
            "dom_clusters_total": dom_clusters_total,
            "sources_with_embedded_json": embedded_json_sources,
            "readiness_counts": dict(readiness_counts),
        },
        "source_statuses": dict(stops), "access_or_budget_denials": dict(denials),
        "archive_misses": archive_misses, "invalid_archive_bodies": invalid_archive_bodies,
        "supported_positive_assertions": supported,
        "credited_institutions": sorted(credited), "unsupported_candidate_ids": sorted(set(unsupported)),
        "unadjudicated_candidate_ids": sorted(set(pending)), "requests": requests, "decoded_bytes": byte_count,
        "requests_per_credited_institution": requests / len(credited) if credited else None,
        "bytes_per_credited_institution": byte_count / len(credited) if credited else None,
        "first_supported_claim_request": first, "sources": details,
    }


def _cohort(archive, reference, run_sets):
    rows = []
    for split in SPLITS:
        for kind in ("museum", "gallery"):
            matches = [(source, institution) for source in archive.sources for institution in source["institutions"]
                       if (institution["split"], institution["kind"]) == (split, kind)]
            source_ids = {source["source_id"] for source, _ in matches}
            institution_ids = {institution["id"] for _, institution in matches}
            reviewed_ids = {source_id for source_id in source_ids
                            if source_id in reference and reference[source_id].status == "reviewed"}
            reviewed_institutions = {institution["id"] for source, institution in matches if source["source_id"] in reviewed_ids}
            rows.append({
                "split": split, "kind": kind, "institutions": len(institution_ids), "sources": len(source_ids),
                "hosts": len({urlsplit(source["entry_url"]).hostname for source, _ in matches}),
                "unreviewable_institutions": len(institution_ids - reviewed_institutions),
                "unreviewable_sources": len(source_ids - reviewed_ids),
                "arms": {policy: {
                    "blocked_sources": sum(run["status"] == "blocked" for run in runs if run["source_id"] in source_ids),
                    "unresolved_sources": sum(bool(run["unresolved"]) or run["status"] != "completed"
                                              for run in runs if run["source_id"] in source_ids),
                } for policy, runs in run_sets.items()},
            })
    return rows


def evaluate(archive: Archive, config, runs=None, reference: Reference | None = None, *, policies=POLICIES):
    runs = runs or {}
    expected_policies = tuple(policies)
    if not expected_policies or any(p not in ALL_POLICIES for p in expected_policies):
        raise ValueError("unknown policy in evaluation set")
    expected = {row.source_id: row for row in reference.sources} if reference else {}
    resolutions = {row.candidate_id: row for row in reference.adjudications} if reference else {}
    queue = {}
    output = {
        "schema_version": 1, "kind": "matched_archive_replay", "manifest_sha256": archive.digest,
        "archive_response_count": archive.response_count, "study": archive.study,
        "matched_caps": {"requests": config.source_request_limit, "decoded_bytes": config.source_byte_limit},
        "cohort": _cohort(archive, expected, runs),
        "review": {"available": reference is not None, "frozen_at": reference.frozen_at if reference else None,
                   "reviewers": [row.model_dump() for row in reference.reviewers] if reference else []},
        "arms": {},
        "limit": "Paired source results against this reviewed inventory, not a population estimate.",
    }
    for policy, records in runs.items():
        output["arms"][policy] = {
            "strategies": records,
            "by_split": {split: _summary([run for run in records if run["institutions"][0]["split"] == split],
                                         expected, resolutions, queue) for split in SPLITS},
        }
    held_out = {source["source_id"] for source in archive.sources if source["institutions"][0]["split"] == "holdout"}
    blocking_gaps = [gap for gap in archive.study.get("gaps", []) if not isinstance(gap, dict) or (
        gap.get("decision_relevant", True) and (not gap.get("source_id") or gap["source_id"] in held_out)
    )]
    reasons = []
    if not archive.study["adequate"]:
        reasons.append("the archived capture gate did not pass")
    if not held_out or any(source not in expected or expected[source].status != "reviewed" for source in held_out):
        reasons.append("a frozen adjudicated inventory is missing for some or all held-out sources")
    if blocking_gaps:
        reasons.append("recorded archive gaps can affect the holdout decision")
    if set(runs) != set(expected_policies):
        reasons.append("neither matched holdout result is available" if not runs else "a matched arm is missing")
    elif "link-first" not in expected_policies:
        reasons.append("baseline arm 'link-first' was not run in this comparison")
    if queue:
        reasons.append("new positive assertions await independent blind adjudication")
    eligible, losses, gains, challenger_comparisons = {}, [], [], {}
    if set(runs) == set(expected_policies):
        for policy, arm in output["arms"].items():
            eligible[policy] = not any(result["unsupported_candidate_ids"] for result in arm["by_split"].values())
        baseline = (
            set(output["arms"]["link-first"]["by_split"]["holdout"]["credited_institutions"])
            if "link-first" in output["arms"] else set()
        )
        challengers = [p for p in expected_policies if p != "link-first"]
        for ch in challengers:
            ch_set = set(output["arms"][ch]["by_split"]["holdout"]["credited_institutions"])
            challenger_comparisons[ch] = {
                "gains": sorted(ch_set - baseline),
                "losses": sorted(baseline - ch_set),
            }
        primary = "adaptive-recon" if "adaptive-recon" in challenger_comparisons else (
            challengers[0] if challengers else None
        )
        if primary is not None:
            gains = challenger_comparisons[primary]["gains"]
            losses = challenger_comparisons[primary]["losses"]
        if any(arm["by_split"]["holdout"]["archive_misses"] for arm in output["arms"].values()):
            reasons.append("a held-out request missed the archive")
        if any(arm["by_split"]["holdout"]["invalid_archive_bodies"] for arm in output["arms"].values()):
            reasons.append("a held-out capture did not match its recorded body")
        if any(run["status"] == "failed" for records in runs.values() for run in records
               if run["source_id"] in held_out):
            reasons.append("a held-out replay run failed internally")
    if reasons:
        outcome = "inconclusive"
    else:
        winning = [
            ch for ch in ("adaptive-recon", "sitemap-families")
            if ch in challenger_comparisons
            and eligible.get(ch)
            and len(challenger_comparisons[ch]["gains"]) >= 2
            and not challenger_comparisons[ch]["losses"]
        ]
        if winning:
            outcome = max(
                winning,
                key=lambda ch: (len(challenger_comparisons[ch]["gains"]), ch == "adaptive-recon"),
            )
        elif eligible.get("link-first"):
            outcome = "link-first"
        else:
            outcome = "adopt_neither"
    decision = {
        "outcome": outcome, "reasons": reasons, "eligible_on_adjudicated_assertions": eligible,
        "heldout_gains": gains, "heldout_losses": losses,
        "rule": "Zero unsupported positive display claims; adopt a challenger only for at least two net-new "
                "held-out institution credits and no baseline losses; otherwise eligible link-first or neither.",
    }
    if len(challenger_comparisons) > 1 or "adaptive-recon" in challenger_comparisons:
        decision["challenger_comparisons"] = challenger_comparisons
    output["decision"] = decision
    output["blind_review_queue"] = [queue[key] for key in sorted(queue)]
    priority = Counter()
    for arm in output["arms"].values():
        priority.update(arm["by_split"]["holdout"]["first_missed_stages"])
    largest = max(priority.values(), default=0)
    first_loss = next((stage for stage in STAGES if largest and priority[stage] == largest), None)
    output["priority"] = (
        "archive_and_reference_review" if not archive.study["adequate"] or blocking_gaps or not reference else
        {"discovery": "improve_discovery", "selection": "improve_family_sampling", "fetching": "manual_access_review",
         "interpretation": "improve_interpretation", None: "no_stage_priority_established"}[first_loss]
    )
    return output

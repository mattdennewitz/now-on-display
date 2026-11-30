"""Collect the bounded union of target responses needed by the offline study."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .archive import START, Archive
from .capture_http import fetch
from .capture_ledger import CaptureLedger
from .cli import _freeze, _policies, _write_json
from .config import Config
from .crawl import run_arms
from .evaluation import ALL_POLICIES, POLICIES
from .store import Store, WriterLockedError, writer_lock
from .urls import origin

_TRANSIENT_GAPS = {"archive_miss", "capture_interrupted", "invalid_archive_body"}


@dataclass(slots=True)
class _SourceView:
    sources: list


def _entered(source, runs, index):
    entry = source["entry_url"]
    capture = index.get(entry)
    robots = index.get(origin(entry) + "/robots.txt")
    pages = {url: page for run in runs for url, page in run["pages"].items() if page["fetched"]}
    observables = sorted({page.get("final_url") or url for url, page in pages.items()})
    stops = sorted({run["stop_reason"] for run in runs if run["stop_reason"]})
    access = sorted({note["reason"] for run in runs for note in run["access"]})
    return {
        **source, "review_status": "awaiting_review" if observables else "not_reviewable",
        "entry_status": capture["status"] if capture else None, "entry_error": capture["error"] if capture else None,
        "robots_status": robots["status"] if robots else None, "robots_error": robots["error"] if robots else None,
        "entry_final_url": pages[entry].get("final_url") or entry if entry in pages else None,
        "captured_page_urls": observables, "access_reasons": access, "stop_reasons": stops,
    }


def _capture_report(archive, ledger, records, *, complete, campaign_limit, policies=POLICIES):
    responses = ledger.responses()
    by_url = {row["url"]: row for row in responses}
    gaps = ledger.gaps()
    observations = []
    for source in archive.sources:
        source_id = source["source_id"]
        recorded = records.get(source_id, [])
        if not recorded:
            continue
        view = _entered(source, recorded, by_url)
        observations.append(view)
        if view["review_status"] == "not_reviewable":
            why = sorted(set(view["access_reasons"] + view["stop_reasons"] + [
                str(status) for status in (view["entry_status"], view["robots_status"]) if status is not None
            ]))
            gaps.append({"source_id": source_id, "url": view["entry_url"], "kind": "unreviewable_source",
                         "reason": "No usable page for independent review" + (": " + ", ".join(why) if why else "")})
        for run in recorded:
            if run["status"] == "failed":
                gaps.append({"source_id": source_id, "url": view["entry_url"], "kind": "failed_walk",
                             "reason": f"Capture walk failed: {run.get('diagnostic', 'internal_error')}"})
            for item in (*run["attempts"], *run["skips"], *run["access"]):
                reason = item.get("error") or item.get("reason")
                if reason in _TRANSIENT_GAPS:
                    gaps.append({"source_id": source_id, "url": item["url"], "kind": "missing_capture", "reason": reason})
                elif reason == "budget_deferred" and item.get("detail") == "campaign_request_limit":
                    gaps.append({"source_id": source_id, "url": item["url"], "kind": "collection_cap", "reason": reason})
                elif reason == "host_cooldown" and item["url"] not in by_url:
                    gaps.append({"source_id": source_id, "url": item["url"], "kind": "uncaptured_during_cooldown",
                                 "reason": "Host cooldown prevented direct capture"})
    gaps = list({json.dumps(gap, sort_keys=True): gap for gap in gaps}.values())
    holdout = sum(view["review_status"] == "awaiting_review" and view["institutions"][0]["split"] == "holdout"
                  for view in observations)
    complete = complete and len(records) == len(archive.sources) and all(len(rows) == len(policies) for rows in records.values())
    status_totals = Counter(str(row["status"]) for row in responses if row["status"] is not None)
    errors = Counter(row["error"] for row in responses if row["error"])
    verified_bodies = sum(row["sha256"] is not None and not row["error"] for row in responses)
    counts = []
    for split in ("development", "holdout"):
        for kind in ("museum", "gallery"):
            matching = [row for row in observations if any((i["split"], i["kind"]) == (split, kind) for i in row["institutions"])]
            counts.append({
                "split": split, "kind": kind,
                "institutions": len({i["id"] for row in matching for i in row["institutions"] if i["kind"] == kind}),
                "sources": len(matching), "hosts": len({urlsplit(row["entry_url"]).hostname for row in matching}),
                "reviewable_sources": sum(row["review_status"] == "awaiting_review" for row in matching),
                "sources_without_usable_pages": sum(row["review_status"] == "not_reviewable" for row in matching),
            })
    manifest = {
        "schema_version": 1, "sources": archive.sources, "responses": responses,
        "study": {
            "adequate": bool(complete and holdout and not any(gap.get("kind") in {"failed_walk", "collection_cap"} for gap in gaps)),
            "gaps": gaps, "parent_manifest_sha256": archive.digest, "collection_complete": complete,
            "description": "Direct public capture for the frozen cohort; an independent reference is still required.",
            "direct_limit": campaign_limit, "recorded_responses": len(responses), "bodies_without_capture_errors": verified_bodies,
            "status_counts": dict(status_totals), "capture_errors": dict(errors), "counts_by_split_and_kind": counts,
        },
    }
    review = {"schema_version": 1, "reference_status": "not_started", "review_budget_minutes_per_institution": 30,
              "sources": observations}
    return manifest, review


def collect(archive, config, output: Path, *, source_limit: int, policies=POLICIES, direct_fetch=None):
    if direct_fetch is None:
        direct_fetch = fetch
    selected_policies = tuple(policies)
    if not selected_policies or any(p not in ALL_POLICIES for p in selected_policies):
        raise ValueError(f"unknown or empty policies: {selected_policies!r}")
    if not 0 < source_limit == len(archive.sources):
        raise ValueError(f"--source-limit must explicitly match the frozen {len(archive.sources)} sources")
    if config.campaign_request_limit < source_limit * config.source_request_limit:
        raise ValueError("campaign_request_limit would cut off a matched arm before all sources can run")
    if output.resolve() == archive.path.parent or (output / "manifest.json").resolve() == archive.path:
        raise ValueError("capture output cannot overwrite the frozen cohort or existing research archive")
    direct_limit = min(config.campaign_request_limit, source_limit * len(selected_policies) * config.source_request_limit)
    out = output.resolve()
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    with writer_lock(out), ExitStack() as stack:
        frozen_inputs = {
            "cohort_sha256": archive.digest,
            "config": config.model_dump(mode="json"),
            "source_limit": source_limit,
            "direct_limit": direct_limit,
        }
        if selected_policies != POLICIES:
            frozen_inputs["policies"] = list(selected_policies)
        _freeze(out / "capture-inputs.json", frozen_inputs)
        path = out / "manifest.json"
        if path.is_file():
            prior = Archive(path)
            if prior.study.get("collection_complete"):
                return prior.study
        ledger = stack.enter_context(CaptureLedger(out, archive.sources, user_agent=config.user_agent,
                                                  fetch=direct_fetch, campaign_limit=direct_limit))
        arms = []
        for policy in selected_policies:
            store = stack.enter_context(Store(out / "operations" / policy))
            campaign = store.campaign("capture", {"cohort_sha256": archive.digest, "policy": policy,
                                                  "config": config.model_dump(mode="json")}, START)
            arms.append((store, policy, campaign))
        jobs = [(store, _SourceView([source]), config, policy, campaign, ledger)
                for source in archive.sources for store, policy, campaign in arms]
        records = defaultdict(list)

        def save(complete):
            manifest, review = _capture_report(
                archive, ledger, records, complete=complete, campaign_limit=direct_limit, policies=selected_policies,
            )
            _write_json(out / "review-index.json", review)
            _write_json(path, manifest)
            return manifest["study"]

        def checkpoint(job, result):
            [run] = result
            source_id = run["source_id"]
            records[source_id].append(run)
            if len(records[source_id]) == len(selected_policies):
                state = save(False)
                print(f"CAPTURE_CHECKPOINT {len(records)}/{source_limit} sources; {state['recorded_responses']} response records",
                      file=sys.stderr, flush=True)

        try:
            run_arms(jobs, on_result=checkpoint)
        except BaseException:
            save(False)
            raise
        return save(True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Authorized direct GET capture for the frozen probe cohort")
    parser.add_argument("--cohort", type=Path, required=True, help="frozen cohort replay manifest or its directory")
    parser.add_argument("--config", type=Path, required=True, help="capture and replay settings including public contact")
    parser.add_argument("--output", type=Path, required=True, help="private capture and operation state directory")
    parser.add_argument("--source-limit", type=int, required=True, help="explicit number of frozen sources to collect")
    parser.add_argument(
        "--policies", type=_policies, default=POLICIES,
        help="comma-separated policies (link-first,sitemap-families,adaptive-recon) or 'all'",
    )
    args = parser.parse_args(argv)
    try:
        report = collect(
            Archive(args.cohort), Config.load(args.config), args.output,
            source_limit=args.source_limit, policies=args.policies,
        )
    except WriterLockedError as error:
        print(f"capture: {error}", file=sys.stderr)
        return 3
    except (ValueError, OSError) as error:
        print(f"capture: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"collection_complete": report["collection_complete"], "responses": report["recorded_responses"],
                      "manifest": str(args.output / "manifest.json"), "review_index": str(args.output / "review-index.json")}),
          flush=True)
    return 0 if report["collection_complete"] else 3


if __name__ == "__main__":
    raise SystemExit(main())

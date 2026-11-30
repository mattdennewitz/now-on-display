"""Bounded-concurrency async Phase-2 reconnaissance census runner."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sys
from typing import Any
from urllib.parse import urlsplit

import httpx

from .archive import START, Archive
from .capture_http import AsyncCaptureClient, Result
from .capture_ledger import CaptureLedger
from .cli import _write_json
from .config import Config
from .crawl import run_arm
from .evaluation import ALL_POLICIES
from .store import Store, WriterLockedError, writer_lock
from .template_align import cluster_by_dom
from .urls import canonical_url


@dataclass(slots=True)
class _SourceView:
    sources: list[dict]


def load_census_sources(
    *,
    state: Path | None = None,
    cohort: Path | None = None,
    source_limit: int | None = None,
) -> list[dict]:
    """Load canonical census sources from a Store SQLite directory or frozen Archive manifest."""
    if (state is None) == (cohort is None):
        raise ValueError("specify exactly one of state or cohort")
    if source_limit is not None and source_limit <= 0:
        raise ValueError("source_limit must be positive")
    if state is not None:
        with Store(state) as store:
            sources = store.sources()
    else:
        sources = list(Archive(cohort).sources)
    if source_limit is not None:
        return sources[:source_limit]
    return sources


def _failed_result(source: dict, exc: BaseException) -> dict[str, Any]:
    entry = source["entry_url"]
    return {
        "schema_version": 1,
        "source_id": source["source_id"],
        "entry_url": entry,
        "canonical_entry_url": entry,
        "canonical_redirect_candidate": None,
        "robots_statuses": {},
        "crawl_delay": 0,
        "institutions": source.get("institutions", []),
        "status": "failed",
        "stop_reason": "internal_error",
        "diagnostic": type(exc).__name__,
        "pages": {},
        "attempts": [],
        "samples": [],
        "families": {},
        "family_meta": {},
        "dom_clusters": [],
        "access": [],
        "skips": [],
        "observed_cost": {"requests": 0, "decoded_bytes": 0, "attempt_errors": {}},
        "recon_dossier": {
            "access_profile": {
                "entry_url": entry,
                "canonical_entry_url": entry,
                "dominant_render_mode": "unknown",
                "barriers": {},
                "inverted_facets": [],
                "recommended_fetch_tier": "manual_review",
            },
            "surface_map": [],
            "dom_clusters": [],
            "discovered_endpoints": [],
            "stack_hints": [],
            "readiness_summary": "failed",
        },
    }


def _normalize_ledger_source(source: dict) -> dict:
    """Ensure a source record satisfies Archive/CaptureLedger Source schema (adding split if loaded from Store)."""
    entry_url = canonical_url(source["entry_url"])
    source_id = hashlib.sha256(entry_url.encode("utf-8")).hexdigest()
    insts = source.get("institutions") or []
    if insts:
        norm_insts = [{**inst, "split": inst.get("split") or "development"} for inst in insts]
    else:
        norm_insts = [{
            "id": source_id,
            "kind": "museum",
            "name": urlsplit(entry_url).hostname or entry_url,
            "split": "development",
        }]
    return {"source_id": source_id, "entry_url": entry_url, "institutions": norm_insts}


def _run_source_sync(
    source: dict,
    config: Config,
    site_dir: Path,
    *,
    policy: str,
    run_template_alignment: bool,
    bridge_fetch,
) -> dict[str, Any]:
    """Run one source inside an isolated CaptureLedger + Store and return its enriched strategy."""
    ledger_dir = site_dir / "ledger"
    ledger_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    campaign_limit = max(config.source_request_limit, config.campaign_request_limit)
    cfg_payload = config.model_dump(mode="json")
    ledger_source = _normalize_ledger_source(source)
    with ExitStack() as stack:
        ledger = stack.enter_context(
            CaptureLedger(
                ledger_dir,
                [ledger_source],
                user_agent=config.user_agent,
                fetch=bridge_fetch,
                campaign_limit=campaign_limit,
            )
        )
        store = stack.enter_context(Store(site_dir / "state"))
        campaign_id = store.campaign(
            "census",
            {"source_id": source["source_id"], "policy": policy, "config": cfg_payload},
            START,
        )
        [result] = run_arm(
            store,
            _SourceView([source]),
            config,
            policy,
            campaign_id,
            collector=ledger,
            run_recon=True,
            run_template_alignment=run_template_alignment,
        )
    return result


def _summarize_census(
    sources: list[dict],
    results: list[dict[str, Any]],
    *,
    policy: str,
    resumed_count: int,
) -> dict[str, Any]:
    readiness_counts: Counter[str] = Counter()
    render_mode_counts: Counter[str] = Counter()
    barrier_counts: Counter[str] = Counter()
    stack_hint_counts: Counter[str] = Counter()
    endpoints_by_kind: Counter[str] = Counter()
    completed_sources = 0
    failed_sources = 0
    inverted_facets_total = 0
    verified_inverted_facets = 0
    total_requests = 0
    total_decoded_bytes = 0
    all_dom_pages: dict[str, tuple[str, list[int]]] = {}

    for res in results:
        status = res.get("status")
        if status == "failed":
            failed_sources += 1
        else:
            completed_sources += 1

        cost = res.get("observed_cost") or {}
        total_requests += int(cost.get("requests", 0) or 0)
        total_decoded_bytes += int(cost.get("decoded_bytes", 0) or 0)

        dossier = res.get("recon_dossier") or {}
        readiness = dossier.get("readiness_summary") or "unknown"
        readiness_counts[readiness] += 1

        access_prof = dossier.get("access_profile") or {}
        if mode := access_prof.get("dominant_render_mode"):
            render_mode_counts[mode] += 1
        for barrier_name, count in (access_prof.get("barriers") or {}).items():
            if count:
                barrier_counts[barrier_name] += 1
        for hint in dossier.get("stack_hints") or ():
            stack_hint_counts[hint] += 1
        for ep in dossier.get("discovered_endpoints") or ():
            kind = ep.get("kind")
            if kind:
                endpoints_by_kind[kind] += 1
            if kind == "inverted_facet":
                inverted_facets_total += 1
                if ep.get("verified"):
                    verified_inverted_facets += 1

        for page_url, page in (res.get("pages") or {}).items():
            recon = page.get("recon") or {}
            if page.get("fetched") and recon.get("dom_shingles"):
                all_dom_pages[page_url] = (recon.get("dom_fingerprint", ""), recon["dom_shingles"])

    raw_clusters = cluster_by_dom(all_dom_pages)
    cross_domain_clusters = []
    for cluster in raw_clusters:
        domains = sorted({host for u in cluster["urls"] if (host := urlsplit(u).hostname)})
        cross_domain_clusters.append({
            **cluster,
            "domains": domains,
            "domain_count": len(domains),
        })
    cross_domain_clusters.sort(key=lambda c: (-c["domain_count"], -c["size"], c["cluster_id"]))

    return {
        "schema_version": 1,
        "policy": policy,
        "total_sources": len(sources),
        "completed_sources": completed_sources,
        "failed_sources": failed_sources,
        "resumed_sources": resumed_count,
        "readiness_counts": dict(readiness_counts),
        "render_mode_counts": dict(render_mode_counts),
        "barrier_counts": dict(barrier_counts),
        "stack_hint_counts": dict(stack_hint_counts),
        "endpoints_by_kind": dict(endpoints_by_kind),
        "inverted_facets_total": inverted_facets_total,
        "verified_inverted_facets": verified_inverted_facets,
        "total_requests": total_requests,
        "total_decoded_bytes": total_decoded_bytes,
        "cross_domain_dom_clusters": cross_domain_clusters,
    }


async def run_census(
    sources: list[dict],
    config: Config,
    output: Path,
    *,
    policy: str = "adaptive-recon",
    concurrency: int = 16,
    run_template_alignment: bool = True,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Run a resumable, bounded-concurrency async reconnaissance census across candidate sources."""
    if policy not in ALL_POLICIES:
        raise ValueError(f"unknown census policy {policy!r}; expected one of {', '.join(ALL_POLICIES)}")
    if concurrency < 1:
        raise ValueError("concurrency must be >= 1")

    out = output.resolve()
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    sites_dir = out / "sites"
    sites_dir.mkdir(mode=0o700, exist_ok=True)

    with writer_lock(out):
        if not sources:
            summary = _summarize_census(sources, [], policy=policy, resumed_count=0)
            _write_json(out / "census-summary.json", summary)
            return summary

        queue: asyncio.Queue[dict] = asyncio.Queue()
        for src in sources:
            queue.put_nowait(src)

        loop = asyncio.get_running_loop()
        host_locks: dict[str, asyncio.Lock] = {}
        results_by_id: dict[str, dict[str, Any]] = {}
        resumed_count = 0

        async with AsyncCaptureClient(
            max_connections=max(100, concurrency * 4),
            transport=transport,
        ) as client:
            def _bridge_fetch(
                url: str,
                *,
                user_agent: str,
                max_bytes: int,
                timeout: float,
                sitemap: bool = False,
                truncate_sitemap: bool = False,
            ) -> Result:
                fut = asyncio.run_coroutine_threadsafe(
                    client.fetch(
                        url,
                        user_agent=user_agent,
                        max_bytes=max_bytes,
                        timeout=timeout,
                        sitemap=sitemap,
                        truncate_sitemap=truncate_sitemap,
                    ),
                    loop,
                )
                return fut.result()

            async def _worker() -> None:
                nonlocal resumed_count
                while True:
                    try:
                        source = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    source_id = source["source_id"]
                    site_dir = sites_dir / source_id
                    result_path = site_dir / "result.json"
                    host = urlsplit(source["entry_url"]).hostname or source_id
                    host_lock = host_locks.setdefault(host, asyncio.Lock())
                    async with host_lock:
                        if result_path.is_file():
                            results_by_id[source_id] = json.loads(result_path.read_bytes())
                            resumed_count += 1
                            continue
                        site_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                        try:
                            res = await asyncio.to_thread(
                                _run_source_sync,
                                source,
                                config,
                                site_dir,
                                policy=policy,
                                run_template_alignment=run_template_alignment,
                                bridge_fetch=_bridge_fetch,
                            )
                        except Exception as exc:
                            res = _failed_result(source, exc)
                        _write_json(result_path, res)
                        results_by_id[source_id] = res

            worker_count = min(concurrency, queue.qsize())
            await asyncio.gather(*(_worker() for _ in range(worker_count)))

        ordered_results = [results_by_id[s["source_id"]] for s in sources]
        summary = _summarize_census(
            sources,
            ordered_results,
            policy=policy,
            resumed_count=resumed_count,
        )
        _write_json(out / "census-summary.json", summary)
        return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bounded-concurrency async Phase-2 adaptive-recon census runner")
    origin_group = parser.add_mutually_exclusive_group(required=True)
    origin_group.add_argument("--state", type=Path, help="local SQLite seed Store directory")
    origin_group.add_argument("--cohort", type=Path, help="frozen cohort replay manifest or directory")
    parser.add_argument("--config", type=Path, required=True, help="capture and probe settings TOML")
    parser.add_argument("--output", type=Path, required=True, help="private census state & summary directory")
    parser.add_argument("--policy", choices=ALL_POLICIES, default="adaptive-recon")
    parser.add_argument("--concurrency", type=int, default=16)
    parser.add_argument("--source-limit", type=int, default=None, help="optional cap on number of sources")
    parser.add_argument("--no-template-alignment", action="store_true", help="skip DOM cluster/alignment inside census")
    args = parser.parse_args(argv)
    try:
        sources = load_census_sources(state=args.state, cohort=args.cohort, source_limit=args.source_limit)
        cfg = Config.load(args.config)
        summary = asyncio.run(
            run_census(
                sources,
                cfg,
                args.output,
                policy=args.policy,
                concurrency=args.concurrency,
                run_template_alignment=not args.no_template_alignment,
            )
        )
    except WriterLockedError as exc:
        print(f"census: {exc}", file=sys.stderr)
        return 3
    except (ValueError, OSError) as exc:
        print(f"census: {exc}", file=sys.stderr)
        return 2
    print(json.dumps({
        "total_sources": summary["total_sources"],
        "completed_sources": summary["completed_sources"],
        "failed_sources": summary["failed_sources"],
        "resumed_sources": summary["resumed_sources"],
        "summary_path": str((args.output.resolve() / "census-summary.json")),
    }, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Generate the frozen pilot and audit the existing research archive, offline.

Run from the checkout root: python -m now_on_display.cohort
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
from collections import Counter, defaultdict
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from .store import parse_seeds
from .urls import canonical_url

SEED = "nod-probe-pilot-v1"
TARGETS = {"development": 4, "holdout": 8}
KINDS = ("museum", "gallery")
INPUTS = ("art-museums.csv", "us-art-galleries.csv")
LEDGERS = {"art-museums-sources.csv": "Source URL", "us-art-galleries-sources.csv": "Evidence URL"}
ARTLOGIC_MARKER = "Artlogic CMS - https://artlogic.net"


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _rank(*parts: str) -> str:
    return _digest(json.dumps([SEED, *parts], separators=(",", ":")).encode())


def _host(url: str) -> str:
    return urlsplit(url).hostname or ""


def _url(value: object) -> str | None:
    if not isinstance(value, str) or not value.lower().startswith(("http://", "https://")):
        return None
    try:
        return canonical_url(value)
    except ValueError:
        return None


def _records(path: Path):
    if path.suffix in {".ndjson", ".gz"}:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8") as file:
            for line in file:
                if line.strip():
                    yield json.loads(line)
    else:
        yield json.loads(path.read_text(encoding="utf-8"))


def _objects(value):
    """Unwrap tool text without treating a prose excerpt as an HTTP body."""
    if isinstance(value, list):
        for entry in value:
            yield from _objects(entry)
    elif isinstance(value, dict):
        yield value
        for key, entry in value.items():
            if key == "text" and isinstance(entry, str) and entry.lstrip().startswith(("[", "{")):
                try:
                    entry = json.loads(entry)
                except ValueError:
                    continue
            yield from _objects(entry)


def _scrape(record: dict) -> bool:
    return all(key in record for key in ("url", "request_id", "html", "markdown", "bytes"))


def _template_sites(root: Path, paths: list[Path]) -> dict[str, str]:
    sites = {}
    for path in paths:
        # Raw batch copies carry the same metadata. Scan the curated Context envelopes.
        if path.suffix != ".json":
            continue
        for document in _records(path):
            for record in _objects(document):
                if not _scrape(record):
                    continue
                metadata = record.get("metadata") or {}
                generators = (metadata.get("additionalMeta") or {}).get("generator")
                if ARTLOGIC_MARKER not in (generators if isinstance(generators, list) else [generators]):
                    continue
                if url := _url(record["url"]):
                    sites.setdefault(_host(url), path.relative_to(root).as_posix())
    return sites


def _cohort(seeds: list[dict], template_sites: dict[str, str]) -> list[dict]:
    candidates = []
    for seed in seeds:
        hostname = _host(seed["entry_url"])
        template = "artlogic" if hostname.endswith(".artlogic.net") or hostname in template_sites else None
        strata = seed["seed_json"]
        if seed["kind"] == "museum":
            country = strata["Country Code"].strip() or strata["Country"].strip() or "unknown"
            region = strata["State / Region"].strip() or "unknown"
            bucket = country if country in {"US", "GB", "unknown"} else "EU"
            stratum = {"country": country, "region": region}
        else:
            bucket = strata["Size Tier"].strip() or "unknown"
            stratum = {"size_tier": bucket}
        candidates.append({
            **{key: seed[key] for key in ("id", "kind", "name", "source_id", "entry_url")},
            "hostname": hostname,
            "template_family": template,
            "group": "template:artlogic" if template else f"host:{hostname}",
            "stratum": stratum,
            "bucket": bucket,
        })

    # Keep one host group with two museums as an explicit attribution case.
    # This choice only uses seed identities and hostnames, not archive coverage.
    host_members = defaultdict(list)
    for row in candidates:
        host_members[row["hostname"]].append(row)
    pairs = [host for host, members in host_members.items()
             if len(members) == 2 and all(row["kind"] == "museum" for row in members)]
    host_pair = host_members[min(pairs, key=lambda host: _rank("shared-host", host))] if pairs else []
    template_galleries = sorted(
        (row for row in candidates if row["kind"] == "gallery" and row["template_family"] == "artlogic"),
        key=lambda row: _rank("shared-template", row["id"]),
    )
    template_pair = template_galleries[:1]
    if template_pair:
        first = template_pair[0]
        for row in template_galleries[1:]:
            if row["hostname"] != first["hostname"] and row["bucket"] != first["bucket"]:
                template_pair.append(row)
                break
    holdout_groups = {"museum": host_pair, "gallery": template_pair}

    selected = []
    group_splits = {}
    picked = set()
    for split in ("holdout", "development"):
        for kind in KINDS:
            buckets = Counter()
            countries = Counter()
            strata = Counter()

            def stratum_key(row: dict) -> tuple:
                return tuple(row["stratum"].values())

            def choose(row: dict) -> None:
                selected.append({**row, "split": split})
                group_splits[row["group"]] = split
                picked.add(row["id"])
                buckets[row["bucket"]] += 1
                countries[row["stratum"].get("country")] += 1
                strata[stratum_key(row)] += 1

            initial = holdout_groups[kind] if split == "holdout" else []
            for row in initial:
                choose(row)
            for _ in range(TARGETS[split] - len(initial)):
                eligible = [row for row in candidates if row["kind"] == kind and row["id"] not in picked
                            and group_splits.get(row["group"], split) == split]
                if not eligible:
                    raise ValueError(f"not enough isolated seed groups for {split} {kind}")
                choose(min(eligible, key=lambda row: (
                    buckets[row["bucket"]], countries[row["stratum"].get("country")],
                    strata[stratum_key(row)], _rank(split, row["id"]), row["id"],
                )))
    return sorted(selected, key=lambda row: (row["split"], row["kind"], row["id"]))


class _Markup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.canonical = None
        self.hrefs = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and attrs.get("href"):
            self.hrefs.add(attrs["href"])
        if tag == "link" and "canonical" in (attrs.get("rel") or "").split():
            self.canonical = _url(attrs.get("href"))


def _artifact_paths(root: Path) -> list[Path]:
    return sorted(path for dirname in ("gallery-research", "museum-research")
                  for path in (root / dirname).rglob("*") if path.is_file() and not path.name.startswith("."))


def _audit(root: Path, paths: list[Path], cohort: list[dict]) -> tuple[dict, dict]:
    selected_hosts = {row["hostname"] for row in cohort}
    references = defaultdict(lambda: defaultdict(lambda: defaultdict(set)))
    shapes = Counter()
    examples = {}
    html_candidates = []
    native_failures = []

    def observe(kind: str, path: str, value: object) -> None:
        shapes[kind] += 1
        examples.setdefault(kind, path)
        if url := _url(value):
            if (host := _host(url)) in selected_hosts:
                references[host][kind][url].add(path)

    for path in paths:
        relative = path.relative_to(root).as_posix()
        if path.suffix == ".html":
            body = path.read_bytes()
            markup = _Markup()
            markup.feed(body.decode("utf-8", errors="replace"))
            links = sorted({resolved for target in markup.hrefs
                            if markup.canonical and (resolved := _url(urljoin(markup.canonical, target)))
                            and _host(resolved) == _host(markup.canonical) and resolved != markup.canonical})
            html_candidates.append({
                "artifact": relative, "local_bytes": len(body), "local_sha256": _digest(body),
                "markup_canonical": markup.canonical, "distinct_anchor_hrefs": len(markup.hrefs),
                "same_host_link_examples": links[:3],
                "missing": ["request record", "observed status", "response headers", "capture time"],
            })
            observe("standalone_html", relative, markup.canonical)
            continue
        if path.suffix not in {".json", ".ndjson", ".gz", ".txt"}:
            continue
        for document in _records(path):
            for record in _objects(document):
                fields = {key.lower().replace("_", "") for key in record}
                if fields & {"responseheaders", "httpresponseheaders", "statuscode", "httpstatuscode", "capturedat"}:
                    raise ValueError(f"unreviewed HTTP capture fields in {relative}; update the archive audit")
                if _scrape(record):
                    observe("context_scrape_result", relative, record["url"])
                    for field in ("markdown", "html", "bytes"):
                        payload = record[field]
                        if isinstance(payload, dict) and payload.get("data"):
                            observe(f"context_{field}_payload", relative, record["url"])
                elif {"itemId", "status", "result", "url"} <= record.keys():
                    role = "context_batch_item" if record["status"] == "ok" else "context_batch_error"
                    observe(role, relative, record["url"])
                elif {"method", "contentType", "finalUrl", "url", "truncated"} <= record.keys():
                    observe("native_reader_excerpt", relative, record["url"])
                elif {"error", "url"} <= record.keys() and "native-" in path.name:
                    observe("native_failure_note", relative, record["url"])
                    native_failures.append({"artifact": relative, "url": record["url"], "reported_error": record["error"]})
                if "query" in record and isinstance(record.get("results"), list):
                    for result in record["results"]:
                        if isinstance(result, dict) and "url" in result:
                            observe("search_result", relative, result["url"])

    for ledger, url_field in LEDGERS.items():
        with (root / ledger).open(newline="", encoding="utf-8") as file:
            for record in csv.DictReader(file):
                observe("curated_ledger_reference", ledger, record[url_field])

    grouped = defaultdict(list)
    for member in cohort:
        grouped[member["source_id"]].append(member)
    sources, source_audit, gaps = [], [], []
    for source_id, members in sorted(grouped.items()):
        entry = members[0]["entry_url"]
        hostname = members[0]["hostname"]
        parts = urlsplit(entry)
        robots = f"{parts.scheme}://{parts.netloc}/robots.txt"
        institutions = [{key: member[key] for key in ("id", "kind", "name", "split")} for member in members]
        sources.append({"source_id": source_id, "entry_url": entry, "institutions": institutions})
        findings = {}
        for role, urls in sorted(references[hostname].items()):
            example = entry if entry in urls else min(urls)
            findings[role] = {
                "distinct_host_urls": len(urls), "matching_entry_url": entry in urls,
                "example": {"url": example, "artifact": min(urls[example])},
            }
        source_audit.append({
            "source_id": source_id, "entry_url": entry, "hostname": hostname, "institutions": institutions,
            "unqualified_references": findings, "verified_responses": 0, "verified_entry": False,
            "robots_url": robots, "verified_robots": False, "verified_linked_responses": 0,
            "review_status": "unreviewable", "decision_status": "unresolved", "verified_access_block": False,
        })
        for url, reason in (
            (entry, "No replayable entry or linked page/redirect chain with observed capture time, HTTP status and headers, and decoded body."),
            (robots, "No verified robots response; search metadata and HTML robots tags are not robots.txt."),
        ):
            gaps.append({"source_id": source_id, "url": url, "reason": reason, "decision_relevant": True})

    counts = _split_counts(cohort)
    for row in counts:
        for subject in ("institutions", "sources", "hosts"):
            row[f"unreviewable_{subject}"] = row[subject]
            row[f"unresolved_{subject}"] = row[subject]
            row[f"verified_blocked_{subject}"] = 0
    gaps.extend({"reason": reason, "decision_relevant": True} for reason in (
        "No verified declared or fallback sitemap responses.",
        "No independently reviewed and adjudicated holdout inventory; no selected source has a reviewable linked archive.",
    ))
    study = {
        "adequate": False, "gaps": gaps, "counts_by_split_and_kind": counts,
        "cohort_path": "cohort.json", "audit_path": "archive-audit.json", "reference_inventory": None,
        "reference_status": "not_reviewable", "comparative_conclusion": None,
    }
    audit = {
        "schema_version": 1,
        "scope": "Local repository research only; no external or paid requests, no cohort replacements.",
        "artifact_counts_by_extension": dict(sorted(Counter(path.suffix for path in paths).items())),
        "record_occurrences_including_duplicate_exports": dict(sorted(shapes.items())),
        "record_shape_example_paths": dict(sorted(examples.items())),
        "standalone_html_candidates": html_candidates,
        "native_failure_notes": native_failures,
        "exclusions": {
            "context": "Batch ok/error are tool outcomes, not target statuses. Search excerpts and extracted Markdown/HTML/bytes are not accompanied by target status, HTTP response headers and observed capture time. Result URLs, cache age and job timing do not establish redirect chains or capture time.",
            "native_reader": "Reader output includes a URL, content type and excerpts, not an observed HTTP envelope with original decoded bytes, status, headers and time. Native failure notes are not complete response records.",
            "research_metadata": "Ledgers supply curated evidence and checked dates, not fetch metadata. Standalone documents, scripts, member-directory extracts and crawl submission/status files do not supply request-to-response provenance for replay.",
            "linked_review": "Standalone HTML has navigational links, but neither a verified originating response nor a verified linked response graph. No qualifying robots or sitemap responses were identified. Zero verified access blocks does not imply the sites are accessible.",
        },
        "verified_response_count": 0,
        "reference_inventory": None,
        "reference_status": "not_reviewable",
        "independent_reviewers": 0,
        "counts_by_split_and_kind": counts,
        "sources": source_audit,
    }
    return audit, {"schema_version": 1, "sources": sources, "responses": [], "study": study}


def _split_counts(cohort: list[dict]) -> list[dict]:
    counts = []
    for split, target in TARGETS.items():
        for kind in KINDS:
            rows = [row for row in cohort if row["kind"] == kind and row["split"] == split]
            counts.append({
                "split": split, "kind": kind, "target_institutions": target, "institutions": len(rows),
                "institution_imbalance": len(rows) - target,
                "sources": len({row["source_id"] for row in rows}),
                "hosts": len({row["hostname"] for row in rows}),
                "strata": dict(sorted(Counter(" / ".join(row["stratum"].values()) for row in rows).items())),
            })
    return counts


def study_artifacts(root: Path) -> dict[str, dict]:
    """Build the three study documents from the unchanged local research files."""
    seeds = parse_seeds(*(root / name for name in INPUTS))
    paths = _artifact_paths(root)
    template_sites = _template_sites(root, paths)
    members = _cohort(seeds, template_sites)
    cohort = {
        "schema_version": 1,
        "seed": SEED,
        "seed_inputs": {name: _digest((root / name).read_bytes()) for name in INPUTS},
        "population_counts": dict(Counter(row["kind"] for row in seeds)),
        "method": "Freeze holdout first, with seed-ranked pairs for a shared museum host and a known gallery template across size tiers. Within split/kind choose the least-filled broad bucket (US/GB/EU/unknown or gallery size tier), then the least-filled museum country and region, then SHA-256 of the recorded seed, split and institution ID. First selected member locks a hostname or known template group to its split. Capture availability was not used for selection or replacement.",
        "template_group_rule": "Group explicit Artlogic-hosted sites and official hosts whose retained Context page metadata declares the Artlogic CMS (conservative template family). Generic CMS or unknown branding alone does not establish a common template. No inferred group for unknown templates.",
        "template_evidence": {row["hostname"]: template_sites[row["hostname"]] for row in members
                              if row["hostname"] in template_sites},
        "counts_by_split_and_kind": _split_counts(members),
        "institutions": members,
    }
    audit, manifest = _audit(root, paths, members)
    return {"cohort": cohort, "archive-audit": audit, "manifest": manifest}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    root = parser.parse_args().root
    for name, data in study_artifacts(root).items():
        (root / "probe-study" / f"{name}.json").write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )


if __name__ == "__main__":
    main()

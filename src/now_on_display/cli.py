"""The public CLI admits only offline replay and local state operations."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

from .archive import START, Archive
from .config import Config
from .evaluation import ALL_POLICIES, POLICIES, evaluate, load_reference
from .render import markdown
from .store import Store, WriterLockedError, parse_seeds, writer_lock


def _policies(value):
    if value is None:
        return POLICIES
    if value.strip().lower() == "all":
        return ALL_POLICIES
    chosen = []
    for item in value.split(","):
        name = item.strip()
        if not name:
            continue
        if name not in ALL_POLICIES:
            raise argparse.ArgumentTypeError(f"unknown policy {name!r}; expected one of {', '.join(ALL_POLICIES)} or 'all'")
        if name not in chosen:
            chosen.append(name)
    if not chosen:
        raise argparse.ArgumentTypeError("expected at least one policy")
    return tuple(chosen)


def _campaign(name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", name):
        raise argparse.ArgumentTypeError("campaign name must be a safe filename of up to 80 characters")
    return name


def _parser():
    parser = argparse.ArgumentParser(prog="nod-probe", description="Bounded offline crawl probe")
    parser.add_argument("--state", type=Path, default=Path(".probe-state"), help="local SQLite and snapshot directory")
    commands = parser.add_subparsers(dest="command", required=True)
    seeds = commands.add_parser("import-seeds", help="atomically import local museum and gallery CSVs")
    seeds.add_argument("--museums", type=Path, required=True)
    seeds.add_argument("--galleries", type=Path, required=True)
    commands.add_parser("sources", help="list canonical sources and their institutions")
    replay = commands.add_parser("replay", help="check the corpus gate and run paired archive-only policies")
    replay.add_argument("--corpus", type=Path, required=True, help="manifest.json or the directory containing it")
    replay.add_argument("--config", type=Path, required=True)
    replay.add_argument("--campaign", type=_campaign, default="replay", help="resume this run or choose a name for a new run")
    replay.add_argument(
        "--policies", type=_policies, default=POLICIES,
        help="comma-separated policies (link-first,sitemap-families,adaptive-recon) or 'all'",
    )
    report = commands.add_parser("report", help="read a persisted experiment without opening any target")
    report.add_argument("--campaign", type=_campaign, required=True)
    for command in (replay, report):
        command.add_argument("--format", choices=("json", "markdown"), default="json")
    return parser


def _serialize(value):
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def _write_json(path, result):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(_serialize(result))
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _freeze(path, value):
    if path.is_file():
        if json.loads(path.read_bytes()) != value:
            raise ValueError(f"{path.stem} changed for this campaign; select a new --campaign")
    else:
        _write_json(path, value)


def _replay(args):
    archive = Archive(args.corpus)
    config = Config.load(args.config)
    reference_path = archive.path.with_name("reference.json")
    root = args.state / "replays" / args.campaign
    runs, inventory = {}, None
    frozen = {"manifest_sha256": archive.digest, "limits": config.model_dump(mode="json")}
    if tuple(args.policies) != POLICIES:
        frozen["policies"] = list(args.policies)
    runnable = archive.study["adequate"] and archive.response_count and reference_path.is_file()
    if runnable and config.campaign_request_limit < len(archive.sources) * config.source_request_limit:
        raise ValueError("campaign_request_limit would allow a cohort-wide cutoff in the matched replay")
    with writer_lock(args.state):
        root.mkdir(parents=True, exist_ok=True)
        _freeze(root / "inputs.json", frozen)
        if runnable:
            from .crawl import run_arms

            with ExitStack() as stack:
                jobs = []
                for policy in args.policies:
                    store = stack.enter_context(Store(root / policy))
                    campaign = store.campaign(args.campaign, {**frozen, "policy": policy}, START)
                    jobs.append((store, archive, config, policy, campaign))
                arms = run_arms(jobs)
                for (store, _, _, policy, campaign), records in zip(jobs, arms, strict=True):
                    runs[policy] = records
                    status = "completed" if all(run["status"] == "completed" for run in records) else "partial"
                    store.finish_campaign(campaign, status, store.campaign_time(campaign))
            inventory = load_reference(reference_path, archive)
            payload = inventory.model_dump(mode="json", exclude={"adjudications"})
            inventory_sha256 = hashlib.sha256(_serialize(payload).encode()).hexdigest()
            _freeze(root / "reference-inventory.json", {"sha256": inventory_sha256})
        result = evaluate(archive, config, runs, inventory, policies=args.policies)
        _write_json(root / "report.json", result)
    incomplete = any(run["status"] != "completed" for records in runs.values() for run in records)
    return result, 3 if result["decision"]["outcome"] == "inconclusive" or incomplete else 0


def main(argv=None):
    args = _parser().parse_args(argv)
    result = None
    code = 0
    try:
        if args.command == "import-seeds":
            rows = parse_seeds(args.museums, args.galleries)
            with writer_lock(args.state), Store(args.state) as store:
                result = store.import_seeds(rows)
        elif args.command == "sources":
            with Store(args.state) as store:
                result = store.sources()
        elif args.command == "replay":
            result, code = _replay(args)
        elif args.command == "report":
            path = args.state / "replays" / args.campaign / "report.json"
            if not path.is_file():
                raise ValueError(f"no completed experiment report for campaign {args.campaign!r}")
            result = json.loads(path.read_bytes())
    except WriterLockedError as error:
        print(f"nod-probe: {error}", file=sys.stderr)
        return 3
    except (ValueError, OSError, sqlite3.Error) as error:
        if args.command == "import-seeds":
            print(_serialize({"imported": 0, "unchanged": 0, "errors": 1}), end="")
        print(f"nod-probe: {error}", file=sys.stderr)
        return 2
    print(markdown(result) if getattr(args, "format", None) == "markdown" else _serialize(result), end="")
    return code


if __name__ == "__main__":
    raise SystemExit(main())

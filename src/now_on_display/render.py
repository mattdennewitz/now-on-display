"""Markdown view of the same persisted facts as the JSON report."""

from .evaluation import POLICIES, SPLITS, STAGES


def _cell(text):
    if text is None:
        return "—"
    return str(text).replace("\n", " ").replace("|", "\\|").replace("<", "&lt;")


def _table(headers, rows):
    render = lambda values: "| " + " | ".join(map(_cell, values)) + " |"
    return [render(headers), render(["---"] * len(headers)), *(render(values) for values in rows), ""]


def markdown(report):
    decision = report["decision"]
    lines = ["# Matched crawl probe replay", "", f"Decision: **{decision['outcome']}**.", ""]
    if decision["reasons"]:
        lines.extend(f"- {reason}." for reason in decision["reasons"])
        lines.append("")
    lines.extend([
        f"{report['archive_response_count']} verified archived responses; matched limits: "
        f"{report['matched_caps']['requests']} requests and {report['matched_caps']['decoded_bytes']:,} decoded bytes per source.",
        "", report["limit"], "", "## Frozen cohort", "",
    ])
    lines.extend(_table(("Split", "Kind", "Institutions", "Sources", "Hosts", "Not reviewable"), (
        [row[key] for key in ("split", "kind", "institutions", "sources", "hosts", "unreviewable_institutions")]
        for row in report["cohort"]
    )))
    gaps = report["study"].get("gaps", [])
    if gaps:
        lines.extend(["## Capture gaps", ""])
        summary = report["study"].get("summary")
        if isinstance(summary, str):
            lines.extend([summary, ""])
        lines.extend(_table(("Request", "Missing or unsuitable evidence"), (
            (gap.get("url"), gap.get("reason")) if isinstance(gap, dict) else (None, gap) for gap in gaps
        )))
    if not report["arms"]:
        lines.extend(["No arm was executed. Missing capture coverage is not evidence that no useful pages exist.", ""])
    else:
        lines.extend(["## Matched arms", ""])
        for split in SPLITS:
            lines.extend([f"### {split.title()}", ""])
            arms = [(policy, report["arms"][policy]["by_split"][split]) for policy in POLICIES if policy in report["arms"]]
            metrics = (
                ("Reviewed useful pages", lambda row: row["reviewed_useful_pages"]),
                *((f"Reached {stage}", lambda row, stage=stage: row["stages_reached"][stage]) for stage in STAGES),
                *((f"First missed at {stage}", lambda row, stage=stage: row["first_missed_stages"][stage]) for stage in STAGES),
                ("Archive misses", lambda row: row["archive_misses"]),
                ("Access/budget denials", lambda row: sum(row["access_or_budget_denials"].values())),
                ("Supported positive display assertions", lambda row: row["supported_positive_assertions"]),
                ("Credited institutions", lambda row: len(row["credited_institutions"])),
                ("Unsupported positive display assertions", lambda row: len(row["unsupported_candidate_ids"])),
                ("Assertions awaiting blind review", lambda row: len(row["unadjudicated_candidate_ids"])),
                ("Requests", lambda row: row["requests"]),
                ("Decoded bytes", lambda row: row["decoded_bytes"]),
                ("Requests per credited institution", lambda row: row["requests_per_credited_institution"]),
                ("Bytes per credited institution", lambda row: row["bytes_per_credited_institution"]),
                ("First supported claim request index", lambda row: row["first_supported_claim_request"]),
            )
            lines.extend(_table(("Metric", *(policy for policy, _ in arms)), (
                (label, *(getter(row) for _, row in arms)) for label, getter in metrics
            )))
        lines.extend(["### Source strategies", ""])
        lines.extend(_table(("Arm", "Entry URL", "Status", "Stop reason", "Requests", "Bytes", "Claims", "Routes", "Unresolved"), (
            (policy, run["entry_url"], run["status"], run["stop_reason"], run["observed_cost"]["requests"],
             run["observed_cost"]["decoded_bytes"], len(run["claims"]), len(run["acquisition_routes"]),
             len(run["unresolved"])) for policy, arm in report["arms"].items() for run in arm["strategies"]
        )))
        lines.extend(["JSON retains page outcomes, quotes, locators, attribution, and routes. "
                      "Requests and bytes are replay measurements, not network timings or provider costs.", ""])
    priority = report["priority"].replace("_", " ")
    lines.extend([f"Next priority: {priority}.", "", f"Decision rule: {decision['rule']}", ""])
    return "\n".join(lines)

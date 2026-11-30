import json
from collections import Counter, defaultdict
from pathlib import Path

from now_on_display.cohort import study_artifacts


def test_frozen_study_is_reproducible_and_not_a_holdout_result():
    root = Path(__file__).resolve().parents[2]
    artifacts = study_artifacts(root)
    for name, artifact in artifacts.items():
        assert artifact == json.loads((root / "probe-study" / f"{name}.json").read_bytes())

    rows = artifacts["cohort"]["institutions"]
    assert len({row["id"] for row in rows}) == 24
    assert Counter((row["split"], row["kind"]) for row in rows) == {
        ("development", "museum"): 4, ("holdout", "museum"): 8,
        ("development", "gallery"): 4, ("holdout", "gallery"): 8,
    }
    hosts, templates = defaultdict(set), defaultdict(set)
    for row in rows:
        hosts[row["hostname"]].add(row["split"])
        if row["template_family"]:
            templates[row["template_family"]].add(row["split"])
    assert len(hosts) < 24
    assert sum(row["template_family"] == "artlogic" for row in rows) >= 2
    assert all(len(splits) == 1 for splits in (*hosts.values(), *templates.values()))

    manifest = artifacts["manifest"]
    assert {item["id"] for source in manifest["sources"] for item in source["institutions"]} == {
        row["id"] for row in rows
    }
    assert manifest["responses"] == []
    assert manifest["study"]["adequate"] is False
    assert manifest["study"]["reference_status"] == "not_reviewable"
    assert manifest["study"]["comparative_conclusion"] is None
    assert all(not item["verified_robots"] for item in artifacts["archive-audit"]["sources"])

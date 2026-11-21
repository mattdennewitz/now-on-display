"""Offline, hand-labeled classifier regression set, not an institutional holdout.

Render counts from repository root:
    .venv/bin/python -m pytest tests/probe/test_classification.py -q -s -k fixture_gate
"""

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import get_args

import pytest
from scrapy import Selector

from now_on_display.classify import CLASSIFIER_VERSION, classify
from now_on_display.models import Classification, EvidenceField

CASES = json.loads(Path(__file__).with_name("evidence_cases.json").read_text(encoding="utf-8"))
FIELDS = sorted(get_args(EvidenceField))
SUBJECT_FIELDS = {"explicit_display_status", "physical_location"}
COUNT_KEYS = ("correct_positives", "false_positives", "misses", "abstentions")
CLAIM_DEFAULTS = {
    "subject_type": "artwork", "venue": None, "start_date": None, "end_date": None,
    "institution": None, "conflicting_assertion": None,
}


def run_case(case):
    body = case["body"]
    encoded = (body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)).encode("utf-8")
    return classify(case["url"], encoded, case["mime"])


def fixture_counts(results):
    summary = defaultdict(lambda: {"cases_evaluated": 0, "fields": {key: Counter() for key in FIELDS}})
    ungrounded = []
    for case, output in zip(CASES, results, strict=True):
        method = summary[output.method]
        method["cases_evaluated"] += 1
        seen = defaultdict(set)
        for item in output.evidence:
            seen[item.field].add((item.subject, item.quote, item.location))
        for field in FIELDS:
            expected = {tuple(item) for item in case["fields"].get(field, [])}
            actual = seen[field]
            false_positives = actual - expected
            counts = method["fields"][field]
            counts["correct_positives"] += len(actual & expected)
            counts["false_positives"] += len(false_positives)
            counts["misses"] += len(expected - actual)
            counts["abstentions"] += int(not actual)
            counts["labeled_ambiguous"] += int(field in case.get("ambiguous", []))
            counts["labeled_negative"] += int(not expected and field not in case.get("ambiguous", []))
            if field in SUBJECT_FIELDS:
                ungrounded.extend((case["id"], field, evidence) for evidence in sorted(false_positives, key=repr) if evidence[0])
    return {"cases_evaluated": len(CASES), "by_method": dict(summary)}, ungrounded


def assert_gate(summary, ungrounded):
    assert not ungrounded, f"Unsupported subject-bound display/location evidence: {ungrounded}"
    for field in SUBJECT_FIELDS:
        assert sum(method["fields"][field]["correct_positives"] for method in summary["by_method"].values()), (
            f"No correctly evidenced positive for {field}"
        )


def quote_at(case, location):
    body = case["body"]
    if isinstance(body, str):
        html = Selector(text=body, type="html")
        if "::" not in location:
            node, = html.xpath(location)
            return node.get() if "/@" in location else "".join(node.xpath(".//text()").getall())
        script, location = location.split("::", 1)
        body = json.loads(html.xpath(script + "/text()").get())
    for segment in location.removeprefix("/").split("/"):
        key = segment.replace("~1", "/").replace("~0", "~")
        body = body[int(key)] if isinstance(body, list) else body[key]
    return str(body)


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_independent_classification_cases(case):
    result = run_case(case).model_dump(mode="json")
    assert result["schema_version"] == 1
    assert CLASSIFIER_VERSION and result["adapter_version"]
    assert (result["page_type"], result["method"], result["adapter"]) == (
        case["page_type"], case["method"], case["adapter"],
    )
    assert result["linked_candidate_urls"] == case.get("links", [])
    assert result["evidence_fields"] == sorted(case["fields"])
    assert result["claims"] == [CLAIM_DEFAULTS | claim for claim in case["claims"]]
    for item in result["evidence"] + result["claims"]:
        assert item["quote"] in quote_at(case, item["location"])


def test_fixture_gate():
    summary, ungrounded = fixture_counts([run_case(case) for case in CASES])
    print(json.dumps(summary, indent=2, sort_keys=True))
    assert set(summary["by_method"]) == {"adapter", "heuristic"}
    assert_gate(summary, ungrounded)
    totals = {field: Counter() for field in FIELDS}
    for method in summary["by_method"].values():
        for field, counts in method["fields"].items():
            assert all(key in counts for key in COUNT_KEYS)
            assert not counts["false_positives"] and not counts["misses"], (field, counts)
            totals[field].update(counts)
    for counts in totals.values():
        assert counts["correct_positives"] and counts["labeled_negative"] and counts["labeled_ambiguous"]


def test_gate_rejects_always_unknown():
    summary, ungrounded = fixture_counts([Classification(adapter="generic", adapter_version="test")] * len(CASES))
    for row in summary["by_method"]["heuristic"]["fields"].values():
        assert row["misses"] > 0
        assert row["abstentions"] == len(CASES)
    with pytest.raises(AssertionError, match="No correctly evidenced positive"):
        assert_gate(summary, ungrounded)


@pytest.mark.parametrize("body, mime", [(b"{", "application/json"), (b"", "text/html"), (b"GIF89a", "image/gif")])
def test_invalid_and_unsupported_samples_are_unresolved(body, mime):
    result = classify("https://empty.example/exhibition/object/5", body, mime)
    assert result.page_type == "unknown"
    assert not result.evidence and not result.claims

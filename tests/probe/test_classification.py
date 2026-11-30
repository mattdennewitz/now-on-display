"""Offline, hand-labeled classifier regression set, not an institutional holdout.

Render counts from repository root:
    .venv/bin/python -m pytest tests/probe/test_classification.py -q -s -k fixture_gate
"""

import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import get_args

import pytest
from parsel import Selector

from now_on_display.classify import CLASSIFIER_VERSION, classify
from now_on_display.models import Classification, EvidenceField
from now_on_display.strategy import enrich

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


def test_iiif_v2_rss_atom_and_json_api_adapters_extract_routes_without_false_claims():
    iiif_v2_manifest = json.dumps({
        "@context": "http://iiif.io/api/presentation/2/context.json",
        "@id": "https://museum.example/iiif/1/manifest.json",
        "@type": "sc:Manifest",
        "label": "Blue Study",
        "metadata": [{"label": "Accession Number", "value": "ACC-42"}],
    }).encode()
    res_iiif = classify("https://museum.example/iiif/1/manifest.json", iiif_v2_manifest, "application/ld+json")
    assert (res_iiif.page_type, res_iiif.method, res_iiif.adapter) == ("object_detail", "adapter", "iiif-2")
    assert "identified_artworks" in res_iiif.evidence_fields
    assert "stable_object_identifiers" in res_iiif.evidence_fields
    assert res_iiif.claims == []

    rss = (
        b'<rss version="2.0"><channel><title>Museum Exhibitions</title>'
        b'<item><title>Autumn Exhibition</title><link>https://museum.example/exhibitions/autumn</link></item>'
        b'</channel></rss>'
    )
    res_rss = classify("https://museum.example/feed.xml", rss, "application/rss+xml")
    assert (res_rss.page_type, res_rss.method, res_rss.adapter) == ("exhibition_index", "adapter", "feed")
    assert res_rss.linked_candidate_urls == ["https://museum.example/exhibitions/autumn"]
    assert res_rss.claims == []

    wp = json.dumps({"namespaces": ["wp/v2"], "routes": {"/wp/v2/artworks": {}}}).encode()
    res_wp = classify("https://museum.example/wp-json/", wp, "application/json")
    assert (res_wp.page_type, res_wp.method, res_wp.adapter) == ("collection_index", "adapter", "json-api")
    assert res_wp.linked_candidate_urls == ["https://museum.example/wp-json/wp/v2/artworks"]


def test_single_institution_alias_attribution_and_shared_domain_strictness():
    html = (
        b"<main><h1>Cabinet</h1><p>Accession Number: BK-1</p>"
        b"<button>On display in 2.23</button><p>Institution: Rijksmuseum</p></main>"
    )
    parsed = classify("https://www.rijksmuseum.nl/en/collection/object/cabinet", html, "text/html").model_dump(mode="json")

    single = enrich({
        "entry_url": "https://www.rijksmuseum.nl/",
        "institutions": [{"id": "rijks", "kind": "museum", "name": "Rijksmuseum Amsterdam", "split": "holdout"}],
        "pages": {"https://www.rijksmuseum.nl/en/collection/object/cabinet": {
            "classification": parsed, "captured_at": "2026-11-21T00:00:00+00:00", "selected": True, "fetched": True,
        }},
    })
    assert single["claims"][0]["institution_id"] == "rijks"
    assert single["claims"][0]["attribution_basis"] == "unambiguous_single_source_alias"
    assert single["claims"][0]["positive_display_assertion"] is True

    shared = enrich({
        "entry_url": "https://network.example/",
        "institutions": [
            {"id": "a", "kind": "museum", "name": "Rijksmuseum Amsterdam", "split": "holdout"},
            {"id": "b", "kind": "museum", "name": "National Annex", "split": "holdout"},
        ],
        "pages": {"https://network.example/obj": {
            "classification": parsed, "captured_at": "2026-11-21T00:00:00+00:00", "selected": True, "fetched": True,
        }},
    })
    assert shared["claims"][0]["institution_id"] is None
    assert shared["claims"][0]["attribution_basis"] == "source_only"
    assert shared["claims"][0]["positive_display_assertion"] is True

    generic_only_html = (
        b"<main><h1>Cabinet</h1><p>Accession Number: BK-1</p>"
        b"<button>On display in 2.23</button><p>Institution: Museum</p></main>"
    )
    generic_parsed = classify("https://www.rijksmuseum.nl/en/obj", generic_only_html, "text/html").model_dump(mode="json")
    generic = enrich({
        "entry_url": "https://www.rijksmuseum.nl/",
        "institutions": [{"id": "rijks", "kind": "museum", "name": "Rijksmuseum Amsterdam", "split": "holdout"}],
        "pages": {"https://www.rijksmuseum.nl/en/obj": {
            "classification": generic_parsed, "captured_at": "2026-11-21T00:00:00+00:00", "selected": True, "fetched": True,
        }},
    })
    assert generic["claims"][0]["institution_id"] is None
    assert generic["claims"][0]["attribution_basis"] == "source_only"

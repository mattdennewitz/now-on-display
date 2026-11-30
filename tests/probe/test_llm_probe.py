"""Verify bounded LLM probe payload construction, verification rules, caching, and 1-shot wrappers."""

from datetime import date

from now_on_display import llm_probe


def _sample_gallery_html() -> bytes:
    return (
        b"<html><head><title>Solstice Light | Pace Gallery</title></head><body>"
        b"<nav><a href='/'>Home</a></nav>"
        b"<main><h1>Solstice Light</h1>"
        b"<p>The exhibition Solstice Light is currently on view in our Chelsea gallery through 2026-12-20.</p>"
        b"</main><footer>540 W 25th St</footer></body></html>"
    )


def test_default_model_and_verified_claim_passes():
    assert llm_probe.DEFAULT_MODEL == "upstage/solar-mini-4-5"
    seen_models = []

    def fake_requester(messages, model):
        seen_models.append(model)
        return {
            "page_type": "exhibition_detail",
            "is_editorial_or_essay": False,
            "claims": [{
                "subject": "Solstice Light",
                "subject_type": "exhibition",
                "assertion_type": "on_view",
                "physical": True,
                "venue": "Chelsea gallery",
                "start_date": "2026-10-01",
                "end_date": "2026-12-20",
                "evidence_quote": "Solstice Light is currently on view in our Chelsea gallery through 2026-12-20",
                "source_url": "https://www.pacegallery.example/exhibitions/solstice-light",
            }],
        }

    out = llm_probe.probe_page(
        "https://pacegallery.example/exhibitions/solstice-light",
        _sample_gallery_html(),
        reference_date=date(2026, 11, 29),
        requester=fake_requester,
    )
    assert seen_models == ["upstage/solar-mini-4-5"]
    assert len(out["verified_claims"]) == 1
    assert out["rejected_claims"] == []
    assert out["verified_claims"][0]["subject"] == "Solstice Light"


def test_verify_rejects_hallucinated_quote_expired_date_off_domain_and_negative_cues():
    past_html = (
        b"<html><head><title>Past Show</title></head><body><main>"
        b"<h1>Winter Survey</h1>"
        b"<p>This past exhibition ran from 2024-01-10 to 2024-03-01 in our main hall.</p>"
        b"</main></body></html>"
    )

    def bad_requester(_messages, _model):
        return {
            "page_type": "exhibition_detail",
            "is_editorial_or_essay": False,
            "claims": [
                # 1. Hallucinated quote not present in slimmed text
                {
                    "subject": "Winter Survey",
                    "subject_type": "exhibition",
                    "assertion_type": "on_view",
                    "evidence_quote": "Currently installed in Gallery 9 forever",
                    "source_url": "https://m.example/show",
                },
                # 2. Expired end date
                {
                    "subject": "Winter Survey",
                    "subject_type": "exhibition",
                    "assertion_type": "on_view",
                    "start_date": "2024-01-10",
                    "end_date": "2024-03-01",
                    "evidence_quote": "ran from 2024-01-10 to 2024-03-01 in our main hall",
                    "source_url": "https://m.example/show",
                },
                # 3. Off-domain source_url
                {
                    "subject": "Winter Survey",
                    "subject_type": "exhibition",
                    "assertion_type": "on_view",
                    "evidence_quote": "ran from 2024-01-10 to 2024-03-01 in our main hall",
                    "source_url": "https://attacker.invalid/show",
                },
                # 4. Negative control cue ('past exhibition') without active verified dates
                {
                    "subject": "Winter Survey",
                    "subject_type": "exhibition",
                    "assertion_type": "on_view",
                    "evidence_quote": "This past exhibition ran from 2024-01-10 to 2024-03-01",
                    "source_url": "https://m.example/show",
                },
            ],
        }

    out = llm_probe.probe_page(
        "https://m.example/show",
        past_html,
        reference_date=date(2026, 11, 29),
        requester=bad_requester,
    )
    assert out["verified_claims"] == []
    reasons = [r["rejection_reason"] for r in out["rejected_claims"]]
    assert reasons == [
        "quote_not_in_input",
        "expired_exhibition",
        "off_domain_url",
        "negative_cue_blocked",
    ]


def test_shingle_cache_skips_unchanged_pages():
    calls = 0
    cache = {}

    def requester(_messages, _model):
        nonlocal calls
        calls += 1
        return {
            "page_type": "exhibition_detail",
            "is_editorial_or_essay": False,
            "claims": [{
                "subject": "Solstice Light",
                "subject_type": "exhibition",
                "assertion_type": "on_view",
                "start_date": "2026-10-01",
                "end_date": "2026-12-20",
                "evidence_quote": "Solstice Light is currently on view in our Chelsea gallery through 2026-12-20",
                "source_url": "https://pacegallery.example/exhibitions/solstice-light",
            }],
        }

    html_a = _sample_gallery_html()
    html_b = html_a.replace(b"540 W 25th St", b"540 W 25th St - updated footer")
    r1 = llm_probe.probe_page(
        "https://pacegallery.example/exhibitions/solstice-light",
        html_a,
        boilerplate_xpaths=["/body/footer"],
        reference_date=date(2026, 11, 29),
        cache=cache,
        requester=requester,
    )
    r2 = llm_probe.probe_page(
        "https://pacegallery.example/exhibitions/solstice-light",
        html_b,
        boilerplate_xpaths=["/body/footer"],
        reference_date=date(2026, 11, 29),
        cache=cache,
        requester=requester,
    )
    assert calls == 1
    assert r1["cache_hit"] is False
    assert r2["cache_hit"] is True
    assert len(r2["verified_claims"]) == 1


def test_induce_cluster_wrapper_validates_xpaths_against_aligned_slots():
    alignment = {
        "template_regularity": "templated_slots",
        "variable_slots": [
            {"xpath": "/body/main/article/h1", "label": None, "samples": ["Cabinet"]},
            {"xpath": "/body/main/article/button[@role='status']", "label": None, "samples": ["On view in 2.2"]},
        ],
        "repeated_record_containers": [],
    }

    def wrapper_requester(_messages, _model):
        return {
            "title": "/body/main/article/h1",
            "on_view_status": "/body/main/article/button[@role='status']",
            "location": "//div[@class='hallucinated-selector']",
        }

    res = llm_probe.induce_cluster_wrapper(alignment, requester=wrapper_requester)
    assert res["model"] == "upstage/solar-mini-4-5"
    assert res["field_map"] == {
        "title": "/body/main/article/h1",
        "on_view_status": "/body/main/article/button[@role='status']",
    }
    assert res["rejected_fields"] == {"location": "//div[@class='hallucinated-selector']"}


def test_openai_request_uses_4096_max_tokens_and_active_listing_prompt(monkeypatch):
    import httpx

    captured = {}

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "choices": [{"finish_reason": "stop", "message": {"content": '{"page_type":"visit","is_editorial_or_essay":false,"claims":[]}'}}],
                "usage": {"total_tokens": 10},
            }

    def fake_post(self, url, headers=None, json=None):
        captured["url"] = url
        captured["payload"] = json
        return FakeResp()

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    out = llm_probe.probe_page(
        "https://m.example/visit",
        b"<html><body><main><h1>Visit</h1></main></body></html>",
        api_key="test-key",
    )
    assert captured["payload"]["max_tokens"] == 4096
    assert captured["payload"]["provider"] == {"require_parameters": True}
    assert "at most 15 items" in captured["payload"]["messages"][0]["content"]
    assert out["verified_claims"] == []


def test_date_grounding_strips_placeholder_and_ungrounded_dates():
    # 1. Undated negative-cue page where LLM guesses 2026-01-01..2026-12-31 must clear dates and fail negative cue guard.
    html_archive = (
        b"<html><body><main><h1>Venice Overview</h1>"
        b"<p>Online viewing room highlights from the past exhibition series.</p>"
        b"</main></body></html>"
    )
    out = llm_probe.probe_page(
        "https://m.example/overview",
        html_archive,
        reference_date=date(2026, 11, 29),
        requester=lambda _m, _model: {
            "page_type": "exhibition_listing",
            "is_editorial_or_essay": False,
            "claims": [{
                "subject": "Venice Overview",
                "subject_type": "exhibition",
                "assertion_type": "on_view",
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
                "evidence_quote": "Online viewing room highlights from the past exhibition",
                "source_url": "https://m.example/overview",
            }],
        },
    )
    assert out["verified_claims"] == []
    assert out["rejected_claims"][0]["rejection_reason"] == "negative_cue_blocked"

    # 2. Active exhibition where LLM hallucinated ungrounded 2029 year -> clears end_date to None, preserves claim.
    html_no_year = (
        b"<html><body><main><h1>Currently On View</h1>"
        b"<p>The Blue Study is on display in Gallery 4.</p></main></body></html>"
    )
    out2 = llm_probe.probe_page(
        "https://m.example/work",
        html_no_year,
        reference_date=date(2026, 11, 29),
        requester=lambda _m, _model: {
            "page_type": "object_detail",
            "is_editorial_or_essay": False,
            "claims": [{
                "subject": "The Blue Study",
                "subject_type": "artwork",
                "assertion_type": "on_view",
                "venue": "Gallery 4",
                "start_date": "2026-01-01",
                "end_date": "2029-12-31",
                "evidence_quote": "The Blue Study is on display in Gallery 4",
                "source_url": "https://m.example/work",
            }],
        },
    )
    assert len(out2["verified_claims"]) == 1
    assert out2["verified_claims"][0]["start_date"] is None
    assert out2["verified_claims"][0]["end_date"] is None

    # 3. Genuine January 1 .. December 31 text in corpus IS preserved.
    html_real_full_year = (
        b"<html><body><main><h1>Annual Survey</h1>"
        b"<p>Open January 1 to December 31, 2026 in the East Wing.</p></main></body></html>"
    )
    out3 = llm_probe.probe_page(
        "https://m.example/annual",
        html_real_full_year,
        reference_date=date(2026, 11, 29),
        requester=lambda _m, _model: {
            "page_type": "exhibition_detail",
            "is_editorial_or_essay": False,
            "claims": [{
                "subject": "Annual Survey",
                "subject_type": "exhibition",
                "assertion_type": "on_view",
                "venue": "East Wing",
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
                "evidence_quote": "Open January 1 to December 31, 2026 in the East Wing",
                "source_url": "https://m.example/annual",
            }],
        },
    )
    assert out3["verified_claims"][0]["start_date"] == "2026-01-01"
    assert out3["verified_claims"][0]["end_date"] == "2026-12-31"


def test_run_compiled_wrapper_and_evaluate_wrapper_drift():
    field_map = {
        "title": "/body/main/article/h1",
        "on_view_status": "/body/main/article/button[@role='status']",
    }
    sibling_good = (
        b"<html><body><main><article>"
        b"<h1>The Milkmaid</h1><button role='status'>On display in Room 2.2</button>"
        b"</article></main></body></html>"
    )
    sibling_malformed = (
        b"<html><body><nav><div><a href='/'>Home</a><div></nav>"
        b"<main><article><h1>Night Watch</h1><button role='status'>Gallery 2.22</button></article></main>"
        b"</div></body></html>"
    )
    sibling_empty = b"<html><body><div>Redesigned layout</div></body></html>"

    r1 = llm_probe.run_compiled_wrapper(field_map, sibling_good)
    r2 = llm_probe.run_compiled_wrapper(field_map, sibling_malformed)
    assert r1["empty"] is False and r1["fields"]["title"] == "The Milkmaid"
    assert r1["fields"]["on_view_status"] == "On display in Room 2.2"
    assert r2["empty"] is False and r2["fields"]["title"] == "Night Watch"

    healthy = llm_probe.evaluate_wrapper_drift([r1, r2], baseline_count=2)
    assert healthy["quarantine"] is False

    e = llm_probe.run_compiled_wrapper(field_map, sibling_empty)
    drifted = llm_probe.evaluate_wrapper_drift([r1, e, e, e], baseline_count=10)
    assert drifted["quarantine"] is True
    assert set(drifted["reasons"]) == {"consecutive_empty_runs", "count_drop_exceeded"}


def test_scoped_negative_cues_and_artwork_display_evidence_gate():
    # Unrelated past-exhibition block on the same page must not block a clearly on-display card,
    # while generic catalog/collection copy without display evidence is rejected.
    html = (
        b"<html><head><title>Bombardment Map - Museum</title></head><body><main>"
        b"<p>This map was borrowed for a past exhibition called Remember Scarborough.</p>"
        b"<h2>Powder Horn</h2>"
        b"<p>This remarkable 18th century powder horn is currently on display at Scarborough Art Gallery.</p>"
        b"<h2>Unrelated Archive Work</h2>"
        b"<p>Large Dish with Bamboo and Vine Design Hizen ware in the City's collection.</p>"
        b"</main></body></html>"
    )
    out = llm_probe.probe_page(
        "https://m.example/object/bombardment-map",
        html,
        reference_date=date(2026, 11, 22),
        requester=lambda _m, _model: {
            "page_type": "object_detail",
            "is_editorial_or_essay": False,
            "claims": [
                {
                    "subject": "Powder Horn",
                    "subject_type": "artwork",
                    "assertion_type": "on_view",
                    "venue": "Scarborough Art Gallery",
                    "evidence_quote": "This remarkable 18th century powder horn is currently on display at Scarborough Art Gallery",
                    "source_url": "https://m.example/object/bombardment-map",
                },
                {
                    "subject": "Large Dish",
                    "subject_type": "artwork",
                    "assertion_type": "on_view",
                    "venue": "City Collection",
                    "evidence_quote": "Large Dish with Bamboo and Vine Design Hizen ware in the City's collection",
                    "source_url": "https://m.example/object/bombardment-map",
                },
            ],
        },
    )
    assert [c["subject"] for c in out["verified_claims"]] == ["Powder Horn"]
    assert [r["rejection_reason"] for r in out["rejected_claims"]] == ["missing_artwork_display_evidence"]


def test_llm_probe_subject_binding_date_order_editorial_gate_and_drift():
    html = (
        b"<html><head><title>Current Exhibitions | Museum</title></head><body><main>"
        b"<h1>Current Exhibitions</h1>"
        b"<p>Architecture of Light is currently on view in West Wing ('26) through 12/31.</p>"
        b"</main></body></html>"
    )
    cache: dict = {}
    res = llm_probe.probe_page(
        "https://m.example/exhibitions",
        html,
        reference_date=date(2026, 11, 29),
        cache=cache,
        requester=lambda _m, _model: {
            "page_type": "exhibition_listing",
            "is_editorial_or_essay": False,
            "claims": [
                {
                    "subject": "Current Exhibitions",
                    "subject_type": "exhibition",
                    "assertion_type": "on_view",
                    "evidence_quote": "Current Exhibitions",
                    "source_url": "https://m.example/exhibitions",
                },
                {
                    "subject": "Hallucinated Painting",
                    "subject_type": "artwork",
                    "assertion_type": "on_view",
                    "evidence_quote": "Architecture of Light is currently on view in West Wing ('26)",
                    "source_url": "https://m.example/exhibitions",
                },
                {
                    "subject": "Expired Show",
                    "subject_type": "exhibition",
                    "assertion_type": "on_view",
                    "start_date": "1999-01-01",
                    "end_date": "1999-05-01",
                    "evidence_quote": "Architecture of Light is currently on view in West Wing ('26)",
                    "source_url": "https://m.example/exhibitions",
                },
                {
                    "subject": "Architecture of Light",
                    "subject_type": "exhibition",
                    "assertion_type": "on_view",
                    "venue": "West Wing",
                    "start_date": "2026-01-01",
                    "end_date": "2026-12-31",
                    "evidence_quote": "Architecture of Light is currently on view in West Wing ('26)",
                    "source_url": "https://m.example/exhibitions",
                },
                {
                    "subject": "Architecture of Light",
                    "subject_type": "exhibition",
                    "assertion_type": "on_view",
                    "venue": "West Wing",
                    "evidence_quote": "Architecture of Light is currently on view in West Wing",
                    "source_url": "https://m.example/exhibitions",
                },
            ],
        },
    )
    # Deduplicated single verified exhibition claim; cache hit is deep-copied & key-isolated by ref_date/model.
    assert len(res["verified_claims"]) == 1
    assert res["verified_claims"][0]["subject"] == "Architecture of Light"
    reasons = [r["rejection_reason"] for r in res["rejected_claims"]]
    assert "subject_not_bound" in reasons

    res2 = llm_probe.probe_page(
        "https://m.example/exhibitions", html, reference_date=date(2026, 11, 29),
        cache=cache, requester=lambda _m, _model: (_ for _ in ()).throw(AssertionError("should hit cache")),
    )
    assert res2["cache_hit"] is True
    res2["verified_claims"][0]["subject"] = "mutated"
    assert res["verified_claims"][0]["subject"] == "Architecture of Light"

    # Different reference_date must NOT reuse previous date's cache entry.
    calls = {"n": 0}

    def _next_req(_m, _model):
        calls["n"] += 1
        return {"page_type": "exhibition_listing", "is_editorial_or_essay": False, "claims": []}

    llm_probe.probe_page(
        "https://m.example/exhibitions", html, reference_date=date(2027, 1, 5),
        cache=cache, requester=_next_req,
    )
    assert calls["n"] == 1

    # Editorial URL blocks exhibition claims.
    ed = llm_probe.probe_page(
        "https://m.example/news/review-of-light",
        b"<html><body><main><p>Architecture of Light review from 2026-01-01 to 2026-12-31.</p></main></body></html>",
        reference_date=date(2026, 11, 29),
        requester=lambda _m, _model: {
            "page_type": "article",
            "is_editorial_or_essay": False,
            "claims": [{
                "subject": "Architecture of Light",
                "subject_type": "exhibition",
                "assertion_type": "exhibition",
                "start_date": "2026-01-01",
                "end_date": "2026-12-31",
                "evidence_quote": "Architecture of Light review from 2026-01-01 to 2026-12-31",
                "source_url": "https://m.example/news/review-of-light",
            }],
        },
    )
    assert ed["verified_claims"] == []
    assert ed["rejected_claims"][0]["rejection_reason"] == "editorial_exhibition_blocked"

    drift = llm_probe.evaluate_wrapper_drift(
        [{"empty": False, "fields": {"title": "A", "status": None}}, {"empty": False, "fields": {"title": "B", "status": None}}],
        baseline_fill_rate=1.0,
        critical_fields=("status",),
    )
    assert drift["quarantine"] is True
    assert "critical_field_empty" in drift["reasons"]

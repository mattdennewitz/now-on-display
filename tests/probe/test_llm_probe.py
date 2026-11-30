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

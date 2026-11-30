"""Tests for bounded-concurrency async Phase-2 census runner and cross-domain clustering."""

from __future__ import annotations

import asyncio
import hashlib
import json

import httpx

from now_on_display import census
from now_on_display.archive import Archive
from now_on_display.capture_ledger import CaptureLedger
from now_on_display.config import Config
from now_on_display.store import Store

from replay_fixture import Corpus, site_map


def _source(url: str, name: str, kind: str = "museum") -> dict:
    sid = hashlib.sha256(url.encode()).hexdigest()
    iid = hashlib.sha256(name.encode()).hexdigest()
    return {
        "source_id": sid,
        "entry_url": url,
        "institutions": [{"id": iid, "kind": kind, "name": name}],
    }


def test_run_census_concurrent_resume_and_cross_domain_clusters(tmp_path, monkeypatch):
    monkeypatch.setattr(CaptureLedger, "_pace", lambda *args: None)

    template_show = (
        "<html><head><title>Show</title></head><body><nav><a href='/'>Home</a></nav>"
        "<main><article><h1>Annual Print Survey</h1>"
        "<dl><dt>Dates</dt><dd>Oct 1 - Dec 31, 2026</dd><dt>Gallery</dt><dd>Room 4</dd></dl>"
        "</article></main><footer>Museum Footer</footer></body></html>"
    ).encode()
    template_show_2 = (
        "<html><head><title>Show 2</title></head><body><nav><a href='/'>Home</a></nav>"
        "<main><article><h1>Sculpture Now</h1>"
        "<dl><dt>Dates</dt><dd>Nov 1 - Dec 20, 2026</dd><dt>Gallery</dt><dd>Room 8</dd></dl>"
        "</article></main><footer>Museum Footer</footer></body></html>"
    ).encode()

    pages = {
        "https://alpha.example/robots.txt": (200, {"content-type": "text/plain"}, b"User-agent: *\n"),
        "https://alpha.example/": (
            200,
            {"content-type": "text/html", "link": '</wp-json/>; rel="https://api.w.org/"'},
            b"<html><body><main><h1>Alpha</h1><a href='/exhibitions/one'>One</a><a href='/exhibitions/two'>Two</a></main></body></html>",
        ),
        "https://alpha.example/exhibitions/one": (200, {"content-type": "text/html"}, template_show),
        "https://alpha.example/exhibitions/two": (200, {"content-type": "text/html"}, template_show_2),
        "https://beta.example/robots.txt": (200, {"content-type": "text/plain"}, b"User-agent: *\n"),
        "https://beta.example/": (
            200,
            {"content-type": "text/html"},
            b"<html><body><main><h1>Beta</h1><a href='/exhibitions/main'>Main</a></main></body></html>",
        ),
        "https://beta.example/exhibitions/main": (200, {"content-type": "text/html"}, template_show),
        "https://beta.example/branch/robots.txt": (200, {"content-type": "text/plain"}, b"User-agent: *\n"),
        "https://beta.example/branch/": (
            200,
            {"content-type": "text/html"},
            b"<html><body><main><h1>Beta Branch</h1><p>Open gallery guide.</p></main></body></html>",
        ),
    }

    hits: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        hits.append(url)
        if url not in pages:
            return httpx.Response(404, headers={"content-type": "text/html"}, content=b"Not found")
        status, headers, content = pages[url]
        return httpx.Response(status, headers=headers, content=content)

    transport = httpx.MockTransport(handler)
    cfg = Config(
        user_agent="CensusProbe/1.0 (+https://example.org/contact)",
        source_request_limit=8,
        sample_reserve=2,
        campaign_request_limit=100,
        deadline_seconds=30,
    )
    sources = [
        _source("https://alpha.example/", "Alpha Museum"),
        _source("https://beta.example/", "Beta Museum"),
        _source("https://beta.example/branch/", "Beta Branch"),
    ]
    out_dir = tmp_path / "census-out"
    summary = asyncio.run(
        census.run_census(sources, cfg, out_dir, concurrency=4, transport=transport)
    )
    assert summary["total_sources"] == 3
    assert summary["completed_sources"] == 3
    assert summary["failed_sources"] == 0
    assert summary["resumed_sources"] == 0
    assert summary["endpoints_by_kind"].get("wp_json", 0) >= 1
    assert summary["total_requests"] == len(hits)
    assert any(c["domain_count"] >= 2 for c in summary["cross_domain_dom_clusters"])
    for src in sources:
        site_result = json.loads((out_dir / "sites" / src["source_id"] / "result.json").read_bytes())
        assert "recon_dossier" in site_result

    # Re-running against same output directory must resume with 0 extra HTTP hits.
    hits_before_resume = len(hits)
    resumed = asyncio.run(
        census.run_census(sources, cfg, out_dir, concurrency=4, transport=transport)
    )
    assert len(hits) == hits_before_resume
    assert resumed["resumed_sources"] == 3
    assert resumed["completed_sources"] == 3


def test_census_failure_isolation_loader_and_cli(tmp_path, monkeypatch):
    monkeypatch.setattr(CaptureLedger, "_pace", lambda *args: None)

    corpus = Corpus(tmp_path / "cohort")
    s1 = "https://one.example"
    s2 = "https://two.example"
    corpus.source(s1, "One Museum")
    corpus.source(s2, "Two Museum")
    corpus.response(s1 + "/robots.txt", 404)
    corpus.response(s1 + "/", 200, "<main><h1>One</h1></main>")
    corpus.response(s1 + "/sitemap.xml", 200, site_map(s1 + "/a"), content_type="application/xml")
    corpus.freeze(adequate=False)

    cohort_sources = census.load_census_sources(cohort=corpus.path, source_limit=1)
    assert len(cohort_sources) == 1
    assert cohort_sources[0]["entry_url"] == s1 + "/"

    state_dir = tmp_path / "state"
    with Store(state_dir) as store:
        store.ensure_source(cohort_sources[0]["source_id"], cohort_sources[0]["entry_url"])
    state_sources = census.load_census_sources(state=state_dir)
    assert [s["source_id"] for s in state_sources] == [cohort_sources[0]["source_id"]]

    # Verify per-site unexpected failure does not abort sibling sites in run_census.
    orig_sync = census._run_source_sync

    def flaky_sync(source, *args, **kwargs):
        if "two.example" in source["entry_url"]:
            raise RuntimeError("simulated site bug")
        return orig_sync(source, *args, **kwargs)

    monkeypatch.setattr(census, "_run_source_sync", flaky_sync)
    transport = httpx.MockTransport(lambda req: httpx.Response(200, headers={"content-type": "text/html"}, content=b"<main><h1>OK</h1></main>"))
    cfg = Config(
        user_agent="CensusProbe/1.0 (+https://example.org/contact)",
        source_request_limit=4,
        sample_reserve=2,
        campaign_request_limit=20,
    )
    both = [_source(s1 + "/", "One Museum"), _source(s2 + "/", "Two Museum")]
    res = asyncio.run(census.run_census(both, cfg, tmp_path / "flaky-out", concurrency=2, transport=transport))
    assert res["completed_sources"] == 1
    assert res["failed_sources"] == 1
    bad_json = json.loads((tmp_path / "flaky-out" / "sites" / both[1]["source_id"] / "result.json").read_bytes())
    assert bad_json["status"] == "failed" and bad_json["diagnostic"] == "RuntimeError"

    # CLI smoke test against Archive cohort with patched AsyncCaptureClient.
    cfg_path = tmp_path / "cfg.toml"
    cfg_path.write_text(
        'user_agent = "CensusCLI/1.0 (+https://example.org/contact)"\n'
        "campaign_request_limit = 20\n"
    )
    from now_on_display.capture_http import AsyncCaptureClient as RealAsyncCaptureClient
    monkeypatch.setattr(
        census,
        "AsyncCaptureClient",
        lambda **kwargs: RealAsyncCaptureClient(
            max_connections=kwargs.get("max_connections", 100),
            transport=transport,
        ),
    )
    monkeypatch.setattr(census, "_run_source_sync", orig_sync)
    rc = census.main([
        "--cohort", str(Archive(corpus.path).path),
        "--config", str(cfg_path),
        "--output", str(tmp_path / "cli-out"),
        "--concurrency", "2",
        "--source-limit", "1",
    ])
    assert rc == 0
    assert (tmp_path / "cli-out" / "census-summary.json").is_file()

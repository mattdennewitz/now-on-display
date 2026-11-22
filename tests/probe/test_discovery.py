"""Replay discovery cases exercise archive reads, not a synthetic network route."""

import gzip
from collections import Counter
from datetime import datetime, timedelta
from email.utils import format_datetime

import pytest

from now_on_display import crawl
from now_on_display.archive import START, Archive
from now_on_display.config import Config
from now_on_display.discovery import family_key, group_pages, select_samples
from now_on_display.store import Store

from replay_fixture import CAPTURED, Corpus, item_page, site_map


class RecordingArchive:
    def __init__(self, corpus):
        self.archive = Archive(corpus.path)
        self.sources = self.archive.sources
        self.requests = []

    def get(self, url):
        self.requests.append(url)
        return self.archive.get(url)


def _config(**kwargs):
    return Config(user_agent="FixtureProbe/1.0 (probe@fixtures.example)", campaign_request_limit=200, **kwargs)


def _run(store, archive, policy, config=None):
    config = config or _config()
    campaign = store.campaign(policy, config.model_dump(mode="json"), START)
    return crawl.run_arm(store, archive, config, policy, campaign)


def _index(*locations):
    nodes = "".join(f"<sitemap><loc>{location}</loc></sitemap>" for location in locations)
    return f'<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{nodes}</sitemapindex>'


def test_recursive_sitemaps_follow_links_but_charge_rejected_bodies(tmp_path):
    corpus = Corpus(tmp_path / "corpus")
    host = "https://museum.example"
    external = "https://collection.example"
    source_id, _, _ = corpus.source(host)
    root, nested = host + "/sitemap.xml", host + "/submaps.xml"
    bomb, clean, dtd = host + "/oversized.xml.gz", host + "/clean.xml.gz", host + "/malformed.xml"
    blocked, artwork = host + "/secret/object", host + "/object/123"
    redirect, final = host + "/object-redirect", host + "/object/final"
    private, unfamiliar = host + "/exhibition-private", host + "/exhibition-external"
    external_collection = external + "/exhibitions"
    corpus.response(host + "/robots.txt", 200,
                    f"User-agent: FixtureProbe\nDisallow: /secret/\nCrawl-delay: 4\nSitemap: {root}\n",
                    content_type="text/plain")
    corpus.response(host + "/", 200, f"""
        <main><a href="/collection">Collection</a><a href="{external_collection}">Exhibitions</a>
        <a href="https://unrelated.example/collection">Jobs</a>
        <a href="{blocked}">Object</a><a href="{redirect}">Object</a>
        <a href="{private}">Exhibition</a><a href="{unfamiliar}">Exhibition</a>
        <a href="/object/brochure.pdf">Artwork Guide</a></main>
    """)
    corpus.response(host + "/collection", 200, f'<a href="{artwork}"><span>Artwork</span></a>')
    corpus.response(artwork, 200, item_page("Still Life", "Example Museum", "On view in Gallery 4."),
                    content_type="application/ld+json")
    corpus.response(final, 200, item_page("Study", "Example Museum", "Not on view."),
                    content_type="application/ld+json")
    corpus.response(redirect, 302, headers={"location": final})
    corpus.response(private, 302, headers={"location": "http://127.0.0.1/art"})
    corpus.response(unfamiliar, 302, headers={"location": "https://unrelated.example/exhibitions"})
    corpus.response(external + "/robots.txt", 404)
    corpus.response(external_collection, 200, "<h1>Exhibitions</h1>")
    corpus.response(root, 200, _index(nested, nested, bomb, dtd), content_type="application/xml")
    corpus.response(nested, 200, _index(root, clean), content_type="application/xml")
    corpus.response(bomb, 200, gzip.compress(b" " * 100_000), content_type="application/gzip")
    corpus.response(dtd, 200, '<!DOCTYPE urlset [<!ENTITY foo "bad">]><urlset>&foo;</urlset>',
                    content_type="application/xml")
    corpus.response(clean, 200, gzip.compress(site_map(artwork, artwork, blocked).encode()),
                    content_type="application/gzip")
    corpus.freeze()
    config = _config(response_byte_limit=1200)
    archive = RecordingArchive(corpus)
    with Store(tmp_path / "enhanced") as store:
        enhanced, = _run(store, archive, "sitemap-families", config)
        campaign = store.campaign("sitemap-families", config.model_dump(mode="json"), START)
        run_id = store.run(campaign, source_id, START)
        saved = store.attempts(run_id)
    assert enhanced["status"] == "completed", enhanced
    assert enhanced["sitemap_documents_processed"] == 5
    assert all(Counter(archive.requests)[url] == 1 for url in (root, nested, bomb, clean, dtd, artwork))
    rejected_bomb = next(row for row in enhanced["attempts"] if row["url"] == bomb)
    assert rejected_bomb["error"] == "response_byte_limit" and rejected_bomb["bytes"] == 1200
    assert next(row for row in saved if row["url"] == bomb)["snapshot_hash"] is None
    assert {"url": dtd, "reason": "malformed_sitemap"} in enhanced["skips"]
    assert enhanced["pages"][artwork]["classification"]["page_type"] == "object_detail"
    assert enhanced["pages"][artwork]["captured_at"] == CAPTURED
    assert enhanced["pages"][blocked]["reason"] == "robots_disallowed"
    assert external_collection in archive.requests and external + "/robots.txt" in archive.requests
    assert not {blocked, host + "/object/brochure.pdf", "https://unrelated.example/collection"} & set(archive.requests)
    host_starts = [datetime.fromisoformat(row["started_at"]) for row in saved if row["url"].startswith(host)]
    assert all(second - first >= timedelta(seconds=4) for first, second in zip(host_starts, host_starts[1:]))

    archive.requests.clear()
    with Store(tmp_path / "baseline") as store:
        baseline, = _run(store, archive, "link-first", config)
    assert baseline["status"] == "completed", baseline
    assert not {root, nested, bomb, clean, dtd, blocked, "http://127.0.0.1/art"} & set(archive.requests)
    assert baseline["pages"][private]["reason"] == "redirect_target_denied"
    assert baseline["pages"][unfamiliar]["reason"] == "redirect_origin_denied"
    assert baseline["pages"][redirect]["request_index"] == baseline["pages"][final]["request_index"]
    assert archive.requests.count(final) == 1
    assert baseline["samples"] == [] and baseline["families"] == {}


def test_link_first_is_canonical_breadth_first_with_three_query_variants(tmp_path):
    corpus = Corpus(tmp_path / "corpus")
    host = "https://museum.example"
    corpus.source(host, entry="/site/")
    corpus.response(host + "/robots.txt", 404)
    tags = "".join(f'<a href="/collection?view={n}">Collection</a>' for n in (4, 2, 3, 1, 5))
    corpus.response(host + "/site/", 200, tags + '<a href="/exhibition">Exhibition</a>')
    for n in (1, 2, 3):
        corpus.response(host + f"/collection?view={n}", 200, '<a href="/artworks/1">Artwork</a>')
    corpus.response(host + "/exhibition", 200, "<h1>Exhibitions</h1>")
    corpus.freeze()
    archive = RecordingArchive(corpus)
    with Store(tmp_path / "state") as store:
        result, = _run(store, archive, "link-first")
    assert archive.requests == [host + path for path in (
        "/robots.txt", "/site/", "/collection?view=1", "/collection?view=2", "/collection?view=3",
        "/exhibition", "/artworks/1",
    )]
    assert result["status"] == "completed"
    assert result["pages"][host + "/collection?view=4"]["reason"] == "query_variant_limit"
    assert result["pages"][host + "/artworks/1"]["reason"] == "archive_miss"


def test_current_exhibition_lane_beats_collection_fanout_inside_same_cap(tmp_path):
    host = "https://museum.example"
    outside = "https://tickets.example/program/00"
    corpus = Corpus(tmp_path / "corpus")
    corpus.source(host)
    catalog = [f"/collection/{n:02d}" for n in range(7)]
    corpus.response(host + "/robots.txt", 404)
    corpus.response(
        host + "/", 200,
        '<nav><a href="/showing">Current Exhibitions</a>'
        '<a href="/z-showing">Exhibitions On View</a></nav>'
        + "".join(f'<a href="{href}">Collection</a>' for href in reversed(catalog)),
    )
    for href in catalog:
        corpus.response(host + href, 200, '<a href="/artworks/1">Artwork</a>')
    corpus.response(host + "/showing", 200, f"""
        <main>
          <div>
            <div><header><h2><strong>Current Exhibitions</strong> 4 results</h2></header></div>
            <div>
              <a href="/program/40"><label>Exhibition</label><h3>Field Notes</h3></a>
              <a href="/program/30"><label>Exhibition</label><h3>Thresholds</h3></a>
              <a href="/program/10"><label>Event, Exhibition</label><h3>Density</h3></a>
              <a href="/tickets/00"><label>Exhibition</label><span>On View</span><h3>Admission</h3></a>
              <a href="/past-exhibitions/00"><label>Exhibition</label><h3>Archive</h3></a>
              <a href="/program/00-hidden" hidden>Current Exhibition: Hidden</a>
              <a href="/program/00-hidden-label"><span hidden>Current Exhibition: Hidden</span>Overview</a>
              <nav><ul><li><a href="/program/00-nav">Exhibition Map</a></li></ul></nav>
            </div>
            <h2>Past Exhibitions</h2>
            <a href="/program/00-old"><label>Exhibition</label><h3>From Before</h3></a>
          </div>
          <section aria-label="On View Exhibitions">
            <ul>
              <li><a href="/program/20">Margins</a></li>
              <li><a href="{outside}">Off-site Programme</a></li>
            </ul>
          </section>
          <section>
            <h2>Calendar</h2>
            <a href="/program/00-dates"><label>Exhibition</label><h3>Dates Only</h3><time>2026–2027</time></a>
            <a href="/program/00-copy">Read about our current exhibition design process</a>
          </section>
        </main>
    """)
    corpus.response(
        host + "/program/10", 200,
        '<h1>Density</h1><a href="/program/15">Exhibition On View: Refraction</a>',
    )
    for href in ("/program/15", "/program/20", "/program/30", "/program/40", "/z-showing"):
        corpus.response(host + href, 200, "<h1>Overview</h1>")
    corpus.freeze()

    budget = {"source_request_limit": 8, "sample_reserve": 2}
    baseline = RecordingArchive(corpus)
    with Store(tmp_path / "baseline") as store:
        frozen, = _run(store, baseline, "link-first", _config(**budget))
    assert baseline.requests == [host + href for href in ("/robots.txt", "/", *catalog[:6])]
    assert not frozen["pages"][host + "/showing"]["fetched"]

    candidate = RecordingArchive(corpus)
    with Store(tmp_path / "candidate") as store:
        result, = _run(store, candidate, "link-first", _config(**budget, prioritize_current_exhibitions=True))
    assert candidate.requests == [host + href for href in (
        "/robots.txt", "/", "/showing", "/program/10", "/program/15", "/program/20", *catalog[:2],
    )]
    assert len(result["attempts"]) == len(frozen["attempts"]) == budget["source_request_limit"]
    assert result["pages"][host + "/program/15"]["discovery_parent"] == host + "/program/10"
    assert result["pages"][outside]["reason"] == "unrelated_origin"


def test_current_exhibition_lane_keeps_ordinary_children_at_observed_depth(tmp_path):
    host = "https://museum.example"
    corpus = Corpus(tmp_path / "corpus")
    corpus.source(host)
    corpus.response(host + "/robots.txt", 404)
    corpus.response(
        host + "/", 200, '<a href="/collection">Collection</a><a href="/showing">Current Exhibitions</a>',
    )
    corpus.response(host + "/showing", 200, '<a href="/refraction">Current Exhibition: Refraction</a>')
    corpus.response(host + "/refraction", 200, '<a href="/artwork/1">Artwork</a>')
    corpus.response(host + "/collection", 200, '<a href="/works/1">Artwork</a>')
    for href in ("/artwork/1", "/works/1"):
        corpus.response(host + href, 200, "<h1>Overview</h1>")
    corpus.freeze()

    archive = RecordingArchive(corpus)
    with Store(tmp_path / "state") as store:
        result, = _run(store, archive, "link-first", _config(prioritize_current_exhibitions=True))
    assert result["status"] == "completed"
    assert archive.requests == [
        host + href for href in ("/robots.txt", "/", "/showing", "/refraction", "/collection", "/works/1", "/artwork/1")
    ]


def test_current_exhibition_config_preserves_legacy_baseline_serialization():
    key = "prioritize_current_exhibitions"
    baseline = _config()
    assert not baseline.prioritize_current_exhibitions
    assert key not in baseline.model_dump(mode="json")
    assert _config(**{key: False}).model_dump(mode="json") == baseline.model_dump(mode="json")
    assert _config(**{key: True}).model_dump(mode="json")[key] is True


@pytest.mark.parametrize("prioritize_current_exhibitions", [False, True])
def test_fallback_and_fixed_family_slots_leave_unselected_urls_not_pending(tmp_path, prioritize_current_exhibitions):
    host = "https://museum.example"
    urls = [host + f"/object/style-{index}" for index in range(12)]
    corpus = Corpus(tmp_path / "corpus")
    corpus.source(host)
    corpus.response(host + "/robots.txt", 404)
    corpus.response(host + "/", 200, "<main>Entry</main>")
    corpus.response(host + "/sitemap.xml", 200, site_map(*urls), content_type="application/xml")
    for url in urls:
        corpus.response(url, 200, "<main><div id='app'></div><script src='/app.js'></script></main>")
    corpus.freeze()
    archive = RecordingArchive(corpus)
    with Store(tmp_path / "state") as store:
        matched, = _run(store, archive, "sitemap-families", _config(
            prioritize_current_exhibitions=prioritize_current_exhibitions,
        ))
    assert matched["status"] == "completed"
    assert len(matched["families"]) == 13 and len(matched["samples"]) == 12
    assert sum(page["reason"] == "family_limit" for page in matched["pages"].values()) == 1
    assert sum(url == host + "/sitemap.xml" for url in archive.requests) == 1
    shell = next(page for url, page in matched["pages"].items() if url in urls and page["selected"])
    assert shell["classification"]["page_type"] == "unknown"

    archive.requests.clear()
    with Store(tmp_path / "short-state") as store:
        short, = _run(store, archive, "sitemap-families", _config(
            source_request_limit=5, sample_reserve=2, prioritize_current_exhibitions=prioritize_current_exhibitions,
        ))
    assert short["status"] == "partial" and short["stop_reason"] == "source_request_limit"
    assert len(short["attempts"]) == 5
    assert sum(row["phase"] == "sample" for row in short["attempts"]) == 2
    assert any(page["selected"] and page["reason"] == "budget_deferred" for page in short["pages"].values())


def test_sibling_grouping_requires_listing_provenance_and_reserves_exploration():
    host = "https://museum.example"
    parents = [host + "/works", host + "/exhibitions"]
    siblings = [host + "/works/" + slug for slug in ("one", "two", "three")]
    candidates = set(siblings + [host + "/works/four"])
    candidates.update(host + f"/object/style-{index}" for index in range(15))
    candidates.update(host + f"/rare-{index}" for index in range(6))
    groups = group_pages(candidates, {parents[0]: set(siblings), parents[1]: set(siblings[:2])})
    assert {groups[url] for url in siblings} == {(host + "/works/{slug}", parents[0])}
    assert groups[host + "/works/four"] == (host + "/works/four", None)
    assert family_key(host + "/object/12?z=3&a=1&z=0") == host + "/object/{number}?a&z"
    assert family_key(host + "/object/123e4567-e89b-12d3-a456-426614174000") == host + "/object/{uuid}"
    known = {url for url in candidates if "rare" not in url}
    samples = select_samples("source", groups, known, 12, 3)
    assert len({sample["family_key"] for sample in samples[:12]}) == 12
    assert sum("rare" in sample["url"] for sample in samples[:12]) == 3
    assert all(sample["family_key"] in {item["family_key"] for item in samples[:12]} for sample in samples[12:])


def test_sampled_family_labels_remain_mixed_with_per_page_results(tmp_path):
    host = "https://museum.example"
    urls = [host + f"/object/{index}" for index in range(1, 4)]
    corpus = Corpus(tmp_path / "corpus")
    corpus.source(host)
    corpus.response(host + "/robots.txt", 404)
    corpus.response(host + "/", 200, '<a href="/collection">Collection</a>')
    corpus.response(host + "/sitemap.xml", 404)
    corpus.response(host + "/collection", 200, "".join(f'<a href="{url}">Object</a>' for url in urls))
    corpus.response(urls[0], 200, item_page("Sunset", "Example Museum", "Not on view."),
                    content_type="application/ld+json")
    corpus.response(urls[1], 200,
                    '{"@context":"https://schema.org","@type":"ExhibitionEvent","name":"Studies in Color",'
                    '"startDate":"2025-05-01","endDate":"2025-08-01"}',
                    content_type="application/ld+json")
    corpus.response(urls[2], 200, "<main>Unknown</main>")
    corpus.freeze()
    with Store(tmp_path / "state") as store:
        result, = _run(store, RecordingArchive(corpus), "sitemap-families")
    family = result["families"][host + "/object/{number}"]
    assert family["mixed"] and family["label"] is None
    assert set(family["samples"]) == set(urls)
    assert [result["pages"][url]["classification"]["page_type"] for url in urls] == [
        "object_detail", "exhibition_detail", "unknown",
    ]


def test_retry_and_shared_cooldown_use_simulated_time_not_capture_date(tmp_path):
    corpus = Corpus(tmp_path / "corpus")
    host = "https://museum.example"
    other = "https://other.example"
    corpus.source(host, name="First", entry="/a")
    corpus.source(host, name="Deferred", entry="/b")
    corpus.source(other, name="Unrelated")
    corpus.source(host, name="Released", entry="/c")
    corpus.response(host + "/robots.txt", 404)
    retry_at = datetime.fromisoformat(CAPTURED) + timedelta(seconds=5)
    corpus.response(host + "/a", 429, headers={"retry-after": format_datetime(retry_at, usegmt=True)})
    corpus.response(other + "/robots.txt", 404)
    corpus.response(other + "/", 200, "<main>Unrelated museum</main>", elapsed_ms=9000)
    corpus.response(host + "/c", 200, '<a href="/object/retry">Object</a><a href="/exhibition/net">Exhibition</a>')
    corpus.response(host + "/object/retry", 503)
    corpus.response(host + "/exhibition/net", None, error="disconnect")
    corpus.freeze()
    archive = RecordingArchive(corpus)
    with Store(tmp_path / "state") as store:
        rate_limited, deferred, independent, released = _run(store, archive, "link-first")
    assert rate_limited["stop_reason"] == "rate_limited"
    assert deferred["stop_reason"] == "host_cooldown" and deferred["attempts"] == []
    assert independent["status"] == released["status"] == "completed"
    assert archive.requests.count(host + "/object/retry") == archive.requests.count(host + "/exhibition/net") == 2
    assert host + "/b" not in archive.requests


def test_resume_frozen_samples_reuses_snapshot_without_contaminating_inventory(tmp_path, monkeypatch):
    corpus = Corpus(tmp_path / "corpus")
    host = "https://museum.example"
    collection = host + "/collection"
    not_discovered = host + "/object/behind-collection"
    corpus.source(host)
    corpus.response(host + "/robots.txt", 404)
    corpus.response(host + "/", 200, f'<a href="{collection}">Collection</a>')
    corpus.response(host + "/sitemap.xml", 200, site_map(collection), content_type="application/xml")
    corpus.response(collection, 200, f'<a href="{not_discovered}">Artwork</a>')
    corpus.freeze()
    archive = RecordingArchive(corpus)
    config = _config(source_request_limit=8, sample_reserve=5)

    class SimulatedCrash(BaseException):
        pass

    with Store(tmp_path / "interrupted") as store, monkeypatch.context() as patch:
        def crash(url, *_):
            assert url == collection
            raise SimulatedCrash

        patch.setattr(crawl, "classify", crash)
        with pytest.raises(SimulatedCrash):
            _run(store, archive, "sitemap-families", config)
    assert archive.requests == [host + "/robots.txt", host + "/", host + "/sitemap.xml", collection]

    with Store(tmp_path / "interrupted") as store:
        resumed, = _run(store, archive, "sitemap-families", config)
        assert _run(store, archive, "sitemap-families", config) == [resumed]
    assert archive.requests == [host + "/robots.txt", host + "/", host + "/sitemap.xml", collection]
    assert not_discovered not in resumed["pages"]
    with Store(tmp_path / "uninterrupted") as store:
        complete, = _run(store, RecordingArchive(corpus), "sitemap-families", config)
    assert resumed == complete


@pytest.mark.parametrize("policy", ["link-first", "sitemap-families"])
def test_redirect_aliases_in_listing_cycle_are_only_walked_once(tmp_path, monkeypatch, policy):
    corpus = Corpus(tmp_path / "corpus")
    host = "https://museum.example"
    a, b = host + "/collection-a", host + "/collection-b"
    final_a, final_b = host + "/a", host + "/b"
    corpus.source(host)
    corpus.response(host + "/robots.txt", 404)
    corpus.response(host + "/sitemap.xml", 404)
    corpus.response(host + "/", 200, f'<h1>Index</h1><a href="{a}">Collection</a>')
    corpus.response(a, 301, headers={"location": final_a})
    corpus.response(b, 301, headers={"location": final_b})
    corpus.response(final_a, 200, f'<a href="{b}">Collection</a>')
    corpus.response(final_b, 200, f'<a href="{a}">Collection</a>')
    corpus.freeze()
    visited = Counter()
    original = crawl.html_links

    def links(body, content_type):
        visited[body] += 1
        if visited[body] > 1:
            pytest.fail("discovery loop walked the same redirect target more than once")
        return original(body, content_type)

    monkeypatch.setattr(crawl, "html_links", links)
    with Store(tmp_path / "state") as store:
        result, = _run(store, RecordingArchive(corpus), policy)
    assert result["status"] == "completed"
    assert result["pages"][a]["final_url"] == final_a
    assert result["pages"][b]["final_url"] == final_b

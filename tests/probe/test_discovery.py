"""Replay discovery cases exercise archive reads, not a synthetic network route."""

import gzip
import json
from collections import Counter
from datetime import datetime, timedelta
from email.utils import format_datetime

import pytest

from now_on_display import crawl
from now_on_display.archive import START, Archive
from now_on_display.config import Config
from now_on_display.discovery import cluster_families, family_key, group_pages, select_samples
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


def test_canonical_http_and_www_redirects_enforce_target_robots(tmp_path):
    corpus = Corpus(tmp_path / "canonical-redirect")
    entry_origin = "http://museum.example"
    entry = entry_origin + "/"
    https_www = "https://www.museum.example/"
    target = "https://www.museum.example/exhibitions/current"
    disallowed = "https://www.museum.example/private/secret"
    corpus.source(entry_origin)
    corpus.response(entry_origin + "/robots.txt", 404)
    corpus.response(entry, 301, headers={"location": https_www})
    corpus.response(
        "https://www.museum.example/robots.txt", 200,
        "User-agent: *\nDisallow: /private/\n", content_type="text/plain",
    )
    corpus.response(
        https_www, 200,
        f'<html><body><nav><a href="{target}">Exhibitions</a><a href="{disallowed}">Exhibitions Private</a></nav></body></html>',
    )
    corpus.response(target, 200, "<main><h1>Current Exhibitions</h1></main>")
    corpus.freeze()

    with Store(tmp_path / "state") as store:
        result, = _run(store, RecordingArchive(corpus), "link-first")
    assert result["status"] == "completed"
    assert result["recon_dossier"]["access_profile"]["canonical_entry_url"] == https_www
    assert result["pages"][target]["fetched"]
    assert result["pages"][disallowed]["reason"] == "robots_disallowed"


def test_cross_domain_entry_redirect_records_candidate_and_respects_opt_in(tmp_path):
    corpus = Corpus(tmp_path / "cross-domain")
    old_origin = "https://oldgallery.example"
    old_entry = old_origin + "/"
    new_entry = "https://newgallery.example/"
    corpus.source(old_origin)
    corpus.response(old_entry + "robots.txt", 404)
    corpus.response(old_entry, 301, headers={"location": new_entry})
    corpus.response(new_entry + "robots.txt", 404)
    corpus.response(new_entry, 200, "<main><h1>Welcome</h1></main>")
    corpus.freeze()

    with Store(tmp_path / "default") as store:
        denied, = _run(store, RecordingArchive(corpus), "link-first")
    assert denied["status"] == "blocked"
    assert denied["stop_reason"] == "redirect_origin_denied"
    assert denied["recon_dossier"]["access_profile"]["canonical_redirect_candidate"] == {
        "from": old_entry, "to": new_entry, "status": 301,
    }

    with Store(tmp_path / "optin") as store:
        followed, = _run(
            store, RecordingArchive(corpus), "link-first",
            _config(allow_entry_permanent_redirect=True),
        )
    assert followed["status"] == "completed"
    assert followed["recon_dossier"]["access_profile"]["canonical_entry_url"] == new_entry
    assert followed["pages"][new_entry]["fetched"]


def test_trie_cluster_families_handles_sitemap_slugs_hex_ids_and_locales():
    candidates = [
        "https://museum.example/en/visit",
        "https://museum.example/en/about",
        "https://museum.example/en/exhibitions",
        "https://museum.example/en/exhibitions/light-2026",
        "https://museum.example/en/exhibitions/shadow-2026",
        "https://museum.example/en/exhibitions/color-2026",
        "https://museum.example/fr/exhibitions/lumiere-2026",
        "https://museum.example/en/collection/Cabinet--412dec5b7f084fa005ae8ba5d4fab593",
        "https://museum.example/en/collection/Vase--9911aabbccddeeff0011223344556677",
    ]
    nav_urls = {
        "https://museum.example/en/visit",
        "https://museum.example/en/about",
        "https://museum.example/en/exhibitions",
    }
    groups, meta = cluster_families(candidates, {}, nav_urls=nav_urls)
    assert groups["https://museum.example/en/visit"][0] == "https://museum.example/en/visit"
    assert groups["https://museum.example/en/about"][0] == "https://museum.example/en/about"
    assert groups["https://museum.example/en/exhibitions/light-2026"][0] == "https://museum.example/{locale}/exhibitions/{slug}"
    assert groups["https://museum.example/fr/exhibitions/lumiere-2026"][0] == "https://museum.example/{locale}/exhibitions/{slug}"
    assert meta["https://museum.example/{locale}/exhibitions/{slug}"]["locales"] == ["en", "fr"]
    assert meta["https://museum.example/{locale}/exhibitions/{slug}"]["url_count"] == 4
    assert (
        groups["https://museum.example/en/collection/Cabinet--412dec5b7f084fa005ae8ba5d4fab593"][0]
        == groups["https://museum.example/en/collection/Vase--9911aabbccddeeff0011223344556677"][0]
        == "https://museum.example/en/collection/{slug}--{hex_id}"
    )


def test_adaptive_recon_prioritizes_sitemaps_truncates_oversized_and_verifies_endpoints(tmp_path):
    corpus = Corpus(tmp_path / "adaptive")
    host = "https://museum.example"
    exh_1, exh_2, exh_3 = (f"{host}/ausstellungen/show-{i}" for i in range(3))
    blog_1 = f"{host}/news/post-1"
    wp_json = f"{host}/wp-json/"
    en_alt = f"{host}/en/"
    corpus.source(host)
    corpus.response(
        host + "/robots.txt", 200,
        f"Sitemap: {host}/sitemap-index.xml\n", content_type="text/plain",
    )
    corpus.response(
        host + "/sitemap-index.xml", 200,
        _index(host + "/post-sitemap.xml", host + "/exhibition-sitemap.xml"),
        content_type="application/xml",
    )
    corpus.response(host + "/post-sitemap.xml", 200, site_map(blog_1), content_type="application/xml")
    # Oversized exhibition sitemap: padding after valid entries must still recover exh_1..exh_3 when truncated.
    oversized_xml = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(f"<url><loc>{u}</loc></url>" for u in (exh_1, exh_2, exh_3))
        + "<!-- " + ("x" * 1500) + " --></urlset>"
    )
    corpus.response(host + "/exhibition-sitemap.xml", 200, oversized_xml, content_type="application/xml")
    corpus.response(
        host + "/", 200,
        f'<link rel="https://api.w.org/" href="{wp_json}">'
        f'<link rel="alternate" hreflang="en" href="{en_alt}">'
        '<nav><a href="/de/sammlung">Sammlung</a></nav>',
        headers={"link": f'<{wp_json}>; rel="https://api.w.org/"'},
    )
    corpus.response(en_alt, 200, "<main><h1>Exhibitions</h1></main>")
    corpus.response(host + "/de/sammlung", 200, "<main><h1>Sammlung</h1></main>")
    for u in (exh_1, exh_2, exh_3):
        corpus.response(u, 200, "<main><h1>Ausstellung</h1></main>")
    corpus.response(
        wp_json, 200,
        json.dumps({"namespaces": ["wp/v2"], "routes": {"/wp/v2/exhibitions": {}}}),
        content_type="application/json",
    )
    corpus.freeze()

    archive = RecordingArchive(corpus)
    with Store(tmp_path / "state") as store:
        result, = _run(
            store, archive, "adaptive-recon",
            _config(sitemap_limit=2, source_request_limit=16, sample_reserve=6, response_byte_limit=700),
        )
    # Must prioritize exhibition-sitemap.xml before post-sitemap.xml when sitemap_limit=2 (index + 1 child).
    assert host + "/exhibition-sitemap.xml" in archive.requests
    assert host + "/post-sitemap.xml" not in archive.requests
    assert any(s["reason"] == "sitemap_truncated" for s in result["skips"])
    # Discovery-fetched homepage and /en/ must be classified, not discarded.
    assert result["pages"][host + "/"]["classification"] is not None
    # Passively discovered wp-json endpoint must be verified and surfaced in recon_dossier.
    assert result["pages"][wp_json]["fetched"]
    assert result["recon_dossier"]["readiness_summary"] == "direct_api_available"
    assert any(
        ep["url"] == wp_json and ep["verified"]
        for ep in result["recon_dossier"]["discovered_endpoints"]
    )


def test_adaptive_recon_emits_template_alignment_and_reject_editorial_readiness(tmp_path):
    # 1. Templated catalog site -> wrapper_inducible_html + boilerplate subtraction.
    corpus = Corpus(tmp_path / "templated")
    host = "https://catalog.example"
    corpus.source(host)
    corpus.response(host + "/robots.txt", 404)
    corpus.response(host + "/", 200, "<main><h1>Welcome</h1></main>")
    objs = [f"{host}/object/{i}" for i in range(1, 4)]
    corpus.response(host + "/sitemap.xml", 200, site_map(*objs), content_type="application/xml")
    for idx, url in enumerate(objs, 1):
        corpus.response(
            url, 200,
            f"<html><body><nav><a href='/'>Home</a></nav>"
            f"<main><article><h1>Work {idx}</h1>"
            f"<dl><dt>Inventory</dt><dd>INV-{idx}</dd><dt>Room</dt><dd>Hall {idx}</dd></dl>"
            f"</article></main><footer>99 Museum Plaza</footer></body></html>",
        )
    corpus.freeze()
    with Store(tmp_path / "templated-state") as store:
        res, = _run(store, RecordingArchive(corpus), "adaptive-recon")
    dossier = res["recon_dossier"]
    assert dossier["readiness_summary"] == "wrapper_inducible_html"
    assert dossier["dom_clusters"]
    aligned = next(
        s["template_alignment"] for s in dossier["surface_map"] if s.get("template_alignment")
    )
    assert aligned["template_regularity"] == "templated_slots"
    assert not any("99 Museum Plaza" in sample for slot in aligned["variable_slots"] for sample in slot["samples"])

    # 2. Inverted facet site -> needs_facet_probe if unverified, inverted_facet_available once verified 200 ok.
    inv_unverified = Corpus(tmp_path / "inverted-unverified")
    inv_uhost = "https://facet-unverified.example"
    inv_unverified.source(inv_uhost)
    inv_unverified.response(inv_uhost + "/robots.txt", 404)
    inv_unverified.response(inv_uhost + "/sitemap.xml", 404)
    inv_unverified.response(
        inv_uhost + "/", 200,
        "<main><h1>Collection</h1><form action='/search' method='get'><input name='on_view' value='1'></form></main>",
    )
    inv_unverified.freeze()
    with Store(tmp_path / "inv-unv-state") as store:
        inv_unv_res, = _run(store, RecordingArchive(inv_unverified), "adaptive-recon")
    assert inv_unv_res["recon_dossier"]["readiness_summary"] == "needs_facet_probe"

    inv_corpus = Corpus(tmp_path / "inverted")
    inv_host = "https://facet.example"
    inv_corpus.source(inv_host)
    inv_corpus.response(inv_host + "/robots.txt", 404)
    inv_corpus.response(inv_host + "/sitemap.xml", 404)
    inv_corpus.response(
        inv_host + "/", 200,
        "<main><h1>Collection</h1><form action='/search' method='get'><input name='on_view' value='1'></form></main>",
    )
    inv_corpus.response(
        inv_host + "/search?on_view=1", 200,
        "<main><h1>Works Currently On View</h1></main>",
    )
    inv_corpus.freeze()
    with Store(tmp_path / "inv-state") as store:
        inv_res, = _run(store, RecordingArchive(inv_corpus), "adaptive-recon")
    assert inv_res["recon_dossier"]["readiness_summary"] == "inverted_facet_available"
    assert any(r["kind"] == "inverted_facet" for r in inv_res["acquisition_routes"])

    # 3. Pure editorial essay site -> reject_editorial_only (recommended_tier=skip).
    ed_corpus = Corpus(tmp_path / "editorial")
    ed_host = "https://journal.example"
    ed_corpus.source(ed_host)
    ed_corpus.response(ed_host + "/robots.txt", 404)
    ed_corpus.response(ed_host + "/sitemap.xml", 404)
    essay_p = " ".join(["reflection"] * 60)
    ed_corpus.response(
        ed_host + "/", 200,
        f"<html><body><main><article><h1>Quarterly Journal</h1><p>{essay_p}</p><p>{essay_p}</p></article></main></body></html>",
    )
    ed_corpus.freeze()
    with Store(tmp_path / "ed-state") as store:
        ed_res, = _run(store, RecordingArchive(ed_corpus), "adaptive-recon")
    assert ed_res["recon_dossier"]["readiness_summary"] == "reject_editorial_only"
    assert ed_res["recon_dossier"]["access_profile"]["recommended_fetch_tier"] == "skip"

    # 4. Prose-heavy commercial gallery -> NOT reject_editorial_only; routes to needs_llm_template_probe.
    gal_corpus = Corpus(tmp_path / "gallery-prose")
    gal_host = "https://lisson.example"
    gal_corpus.source(gal_host)
    gal_corpus.sources[0]["institutions"][0]["kind"] = "gallery"
    gal_corpus.response(gal_host + "/robots.txt", 404)
    gal_corpus.response(gal_host + "/sitemap.xml", 404)
    gal_p = " ".join(["sculpture", "light", "installation"] * 22)
    gal_corpus.response(
        gal_host + "/", 200,
        f"<html><body><main><article><h1>New Works</h1><p>{gal_p}</p><p>{gal_p}</p></article></main></body></html>",
    )
    gal_corpus.freeze()
    with Store(tmp_path / "gal-state") as store:
        gal_res, = _run(store, RecordingArchive(gal_corpus), "adaptive-recon")
    assert gal_res["recon_dossier"]["readiness_summary"] == "needs_llm_template_probe"

    # 5. Museum exhibition URL with long prose is also never silenced as reject_editorial_only.
    exh_corpus = Corpus(tmp_path / "exhibition-prose")
    exh_host = "https://exhprose.example"
    exh_corpus.source(exh_host)
    exh_corpus.response(exh_host + "/robots.txt", 404)
    exh_corpus.response(exh_host + "/sitemap.xml", 404)
    exh_corpus.response(exh_host + "/", 200, "<nav><a href='/exhibitions/spring'>Spring Show</a></nav>")
    exh_corpus.response(
        exh_host + "/exhibitions/spring", 200,
        f"<html><body><main><article><h1>Spring Show</h1><p>{gal_p}</p><p>{gal_p}</p></article></main></body></html>",
    )
    exh_corpus.freeze()
    with Store(tmp_path / "exh-state") as store:
        exh_res, = _run(store, RecordingArchive(exh_corpus), "adaptive-recon")
    assert exh_res["recon_dossier"]["readiness_summary"] == "needs_llm_template_probe"


def test_select_adaptive_samples_contrastive_and_inverted_facet_verification(tmp_path):
    from now_on_display.discovery import select_adaptive_samples

    # 1. Top 3 known families get up to 5 samples; exploration family gets <= 2.
    groups = {}
    family_meta = {}
    recognized = set()
    for fam_idx in range(1, 5):
        fam = f"https://m.example/fam{fam_idx}/{{slug}}"
        family_meta[fam] = {"url_count": 6, "locales": [], "depth": 2, "query_keys": [], "sample_examples": []}
        for item_idx in range(6):
            url = f"https://m.example/fam{fam_idx}/item-{item_idx}"
            groups[url] = (fam, "https://m.example/")
            if fam_idx <= 3:
                recognized.add(url)
    chosen_default = select_adaptive_samples(
        "src-1", groups, family_meta, recognized, set(), set(),
        family_limit=8, samples_per_family=3,
    )
    per_fam_default = {}
    for row in chosen_default:
        per_fam_default[row["family_key"]] = per_fam_default.get(row["family_key"], 0) + 1
    assert per_fam_default["https://m.example/fam1/{slug}"] == 3
    assert per_fam_default["https://m.example/fam4/{slug}"] <= 2

    chosen = select_adaptive_samples(
        "src-1", groups, family_meta, recognized, set(), set(),
        family_limit=8, samples_per_family=3, contrastive_samples=5,
    )
    per_fam = {}
    for row in chosen:
        per_fam[row["family_key"]] = per_fam.get(row["family_key"], 0) + 1
    assert per_fam["https://m.example/fam1/{slug}"] == 5
    assert per_fam["https://m.example/fam2/{slug}"] == 5
    assert per_fam["https://m.example/fam3/{slug}"] == 5
    assert per_fam["https://m.example/fam4/{slug}"] <= 2

    # 2. _verify_discovered_endpoints prioritizes inverted_facet and _variant allows >3 paginated facet queries.
    corpus = Corpus(tmp_path / "facet-verify")
    host = "https://facetverify.example"
    corpus.source(host)
    corpus.response(host + "/robots.txt", 404)
    corpus.response(host + "/sitemap.xml", 404)
    corpus.response(
        host + "/", 200,
        "<html><body><main>"
        "<form action='/collection/search' method='get'><input name='on_view' value='1'></form>"
        "<link rel='alternate' type='application/json' href='/wp-json/wp/v2/posts'>"
        "</main></body></html>",
    )
    corpus.response(
        host + "/collection/search?on_view=1", 200,
        "<html><body><main><h1>Works Currently On View</h1>"
        "<p><a href='/collection/search?on_view=1&page=2'>Next</a></p>"
        "<p><a href='/collection/search?on_view=1&page=3'>Page 3</a></p>"
        "<p><a href='/collection/search?on_view=1&page=4'>Page 4</a></p>"
        "<p><a href='/collection/search?on_view=1&page=5'>Page 5</a></p>"
        "<p><a href='/artworks?sort=a'>A</a></p>"
        "<p><a href='/artworks?sort=b'>B</a></p>"
        "<p><a href='/artworks?sort=c'>C</a></p>"
        "<p><a href='/artworks?sort=d'>D</a></p>"
        "</main></body></html>",
    )
    corpus.freeze()
    with Store(tmp_path / "fv-state") as store:
        archive = RecordingArchive(corpus)
        res, = _run(store, archive, "adaptive-recon")
    # inverted_facet synthesized '?on_view=1' should be fetched & verified cleanly.
    facet_ep = next(iter(res["recon_dossier"]["access_profile"]["inverted_facets"]))
    assert facet_ep["verified"] is True
    assert any(r["kind"] == "inverted_facet" for r in res["acquisition_routes"])
    assert res["pages"][host + "/collection/search?on_view=1"]["fetched"] is True

    # Steady-state toggle run_template_alignment=False skips align_cluster/cluster_by_dom.
    with Store(tmp_path / "steady-state") as store:
        archive = RecordingArchive(corpus)
        cfg = _config()
        cid = store.campaign("steady", {"p": "adaptive-recon"}, "2026-11-01T00:00:00+00:00")
        src = archive.sources[0]
        store.ensure_source(src["source_id"], src["entry_url"])
        rid = store.run(cid, src["source_id"], "2026-11-01T00:00:00+00:00")
        probe = crawl._Probe(
            store, archive, cfg, src, "adaptive-recon", rid,
            crawl.ReplayClock(crawl.datetime.fromisoformat("2026-11-01T00:00:00+00:00")),
            run_template_alignment=False,
        )
        status, reason = probe.execute()
        steady_res = probe.result(status, reason)
        assert steady_res["dom_clusters"] == []
        assert all("template_alignment" not in fam for fam in steady_res["families"].values())
        # Paginated facet queries >3 are admitted while ordinary sort variants cap at 3.
        assert probe._variant(host + "/collection/search?on_view=1&page=4") is True
        for q in ("sort=1", "sort=2", "sort=3"):
            assert probe._variant(host + "/other?" + q) is True
        assert probe._variant(host + "/other?sort=4") is False


def test_cluster_families_protects_root_and_locale_hubs_and_nav_reset():
    from now_on_display.discovery import html_links

    links = html_links(
        b"<html><body><nav><div><a href='/en/about'>About</a>"
        b"<main><a href='/de/exhibitions/show-a'>A</a><a href='/de/exhibitions/show-b'>B</a>"
        b"<a href='/de/exhibitions/show-c'>C</a><a href='/fr/exhibitions/show-d'>D</a></main>"
        b"<footer><a href='/contact'>Contact</a></footer></body></html>",
        "text/html",
    )
    in_nav = {link.href: link.in_nav for link in links}
    assert in_nav["/en/about"] is True
    assert in_nav["/de/exhibitions/show-a"] is False
    assert in_nav["/contact"] is False

    candidates = {
        "https://m.example/de/plan-visit",
        "https://m.example/de/contact-us",
        "https://m.example/de/join-support",
        "https://m.example/de/press-room",
        "https://m.example/de/exhibitions/show-a",
        "https://m.example/de/exhibitions/show-b",
        "https://m.example/de/exhibitions/show-c",
        "https://m.example/fr/exhibitions/show-a",
        "https://m.example/en/collection/paintings/w1",
        "https://m.example/en/collection/sculptures/w2",
        "https://m.example/en/collection/drawings/w3",
    }
    groups, _ = cluster_families(candidates, {}, nav_urls={
        "https://m.example/de/plan-visit",
        "https://m.example/de/contact-us",
        "https://m.example/de/join-support",
    })
    assert groups["https://m.example/de/plan-visit"][0] != groups["https://m.example/de/contact-us"][0]
    assert groups["https://m.example/de/exhibitions/show-a"][0] == groups["https://m.example/fr/exhibitions/show-a"][0]
    assert "/collection/paintings/" in groups["https://m.example/en/collection/paintings/w1"][0]


def test_adaptive_recon_preserves_sample_reserve_past_crawl_delay(tmp_path):
    corpus = Corpus(tmp_path / "crawl-delay-reserve")
    host = "https://slow.example"
    corpus.source(host)
    corpus.response(
        host + "/robots.txt", 200,
        "User-agent: *\nCrawl-delay: 8\nSitemap: https://slow.example/s1.xml\nSitemap: https://slow.example/s2.xml\n",
        content_type="text/plain",
    )
    corpus.response(host + "/", 200, "<main><a href='/exhibitions/current'>Current</a></main>")
    corpus.response(host + "/s1.xml", 200, site_map(host + "/obj/1", host + "/obj/2"), content_type="application/xml")
    corpus.response(host + "/s2.xml", 200, site_map(host + "/obj/3"), content_type="application/xml")
    corpus.response(host + "/exhibitions/current", 200, "<main><h1>Current</h1></main>")
    corpus.response(host + "/obj/1", 200, "<main><h1>Obj 1</h1></main>")
    corpus.response(host + "/obj/2", 200, "<main><h1>Obj 2</h1></main>")
    corpus.response(host + "/obj/3", 200, "<main><h1>Obj 3</h1></main>")
    corpus.freeze()
    base = _config()
    cfg = Config(
        user_agent=base.user_agent,
        deadline_seconds=48,
        source_request_limit=20,
        campaign_request_limit=40,
        sample_reserve=3,
    )
    with Store(tmp_path / "slow-state") as store:
        res, = _run(store, RecordingArchive(corpus), "adaptive-recon", cfg)
    assert res["status"] == "completed"
    assert res["samples"]


def test_multi_hop_entry_redirect_sets_canonical_redirect_candidate(tmp_path):
    corpus = Corpus(tmp_path / "multi-hop")
    entry = "https://old.example"
    corpus.source(entry)
    corpus.response(entry + "/robots.txt", 404)
    corpus.response(entry + "/", 301, "", headers={"location": "https://www.old.example/"})
    corpus.response("https://www.old.example/robots.txt", 404)
    corpus.response("https://www.old.example/", 301, "", headers={"location": "https://new-museum.example/"})
    corpus.freeze()
    with Store(tmp_path / "mh-state") as store:
        res, = _run(store, RecordingArchive(corpus), "adaptive-recon")
    assert res["recon_dossier"]["access_profile"]["canonical_redirect_candidate"] == {
        "from": "https://www.old.example/",
        "to": "https://new-museum.example/",
        "status": 301,
    }

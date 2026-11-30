from collections import Counter
import json

from now_on_display import crawl
from now_on_display.archive import Archive
from now_on_display.capture import collect
from now_on_display.capture_http import Result
from now_on_display.capture_ledger import CaptureLedger
from now_on_display.config import Config

from replay_fixture import CAPTURED, Corpus, site_map


def test_collects_union_once_without_opening_holdout_classifications(tmp_path, monkeypatch):
    corpus = Corpus(tmp_path / "cohort")
    site = "https://study.example"
    corpus.source(site)
    corpus.freeze(adequate=False)
    output = tmp_path / "capture"
    cfg = Config(user_agent="FixtureProbe/1.0 (+https://study.example/contact)", campaign_request_limit=80)
    hits = []
    listed = site + "/object/7"
    mapped = site + "/object/8"
    denied = site + "/hidden/9"
    pages = {
        site + "/robots.txt": ("text/plain", b"User-agent: *\nDisallow: /hidden/\n"),
        site + "/": ("text/html", f'<a href="{listed}">Artwork</a><a href="{denied}">Artwork</a>'.encode()),
        site + "/sitemap.xml": ("application/xml", site_map(mapped).encode()),
        listed: ("text/html", b"<main>Object seven</main>"),
        mapped: ("text/html", b"<main>Object eight</main>"),
    }

    def fake_fetch(url, *, user_agent, max_bytes, timeout, sitemap):
        hits.append(url)
        mime, body = pages[url]
        assert len(body) <= max_bytes and timeout <= 20 and user_agent == cfg.user_agent
        return Result(200, None, {"content-type": mime}, CAPTURED, 1, body)

    def forbidden(*args, **kwargs):
        raise AssertionError("capture walks must not classify holdout pages")

    monkeypatch.setattr(crawl, "classify", forbidden)
    monkeypatch.setattr(CaptureLedger, "_pace", lambda *args: None)
    frozen = Archive(corpus.path)
    report = collect(frozen, cfg, output, source_limit=1, direct_fetch=fake_fetch)
    assert Counter(hits) == Counter(pages.keys())
    assert report["collection_complete"] and report["adequate"]
    archive = Archive(output)
    assert archive.sources == frozen.sources and archive.response_count == len(pages)
    assert archive.get(mapped).read_body(1024) == pages[mapped][1]
    index = json.loads((output / "review-index.json").read_bytes())
    [review] = index["sources"]
    assert set(review["captured_page_urls"]) == {site + "/", listed, mapped}
    assert not (output / "reference.json").exists()
    original = (output / "manifest.json").read_bytes()
    assert collect(frozen, cfg, output, source_limit=1, direct_fetch=forbidden) == report
    assert (output / "manifest.json").read_bytes() == original


def test_capture_policies_selection_and_cli_override(tmp_path, monkeypatch):
    from now_on_display import capture as capture_mod

    corpus = Corpus(tmp_path / "cohort-single-policy")
    site = "https://single-policy.example"
    corpus.source(site)
    corpus.freeze(adequate=False)
    output = tmp_path / "out"
    cfg = Config(user_agent="FixtureProbe/1.0 (+https://single-policy.example/contact)", campaign_request_limit=40)
    cfg_path = tmp_path / "cfg.toml"
    cfg_path.write_text('user_agent = "FixtureProbe/1.0 (+https://single-policy.example/contact)"\ncampaign_request_limit = 40\n')
    pages = {
        site + "/robots.txt": ("text/plain", b"User-agent: *\n"),
        site + "/": ("text/html", b"<main><h1>Welcome</h1><a href='/exhibitions/current'>Current</a></main>"),
        site + "/sitemap.xml": ("application/xml", site_map(site + "/exhibitions/current").encode()),
        site + "/exhibitions/current": ("text/html", b"<main><h1>Current</h1></main>"),
    }

    def fake_fetch(url, *, user_agent, max_bytes, timeout, sitemap, truncate_sitemap=False):
        mime, body = pages[url]
        return Result(200, None, {"content-type": mime}, CAPTURED, 1, body)

    monkeypatch.setattr(capture_mod, "fetch", fake_fetch)
    monkeypatch.setattr(CaptureLedger, "_pace", lambda *args: None)
    rc = capture_mod.main([
        "--cohort", str(corpus.path),
        "--config", str(cfg_path),
        "--output", str(output),
        "--source-limit", "1",
        "--policies", "adaptive-recon",
    ])
    assert rc == 0
    inputs = json.loads((output / "capture-inputs.json").read_bytes())
    assert inputs["policies"] == ["adaptive-recon"]
    archive = Archive(output)
    assert archive.study["collection_complete"] is True
    assert archive.study["adequate"] is True
    ops_dirs = sorted(p.name for p in (output / "operations").iterdir())
    assert ops_dirs == ["adaptive-recon"]

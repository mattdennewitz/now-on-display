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

"""Exercise physical collection journaling and admission without network I/O."""

import hashlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from now_on_display import capture_ledger
from now_on_display.archive import Archive
from now_on_display.capture_ledger import CaptureLedger

FIRST = "https://example.org/"
SECOND = "http://example.org/sitemap.xml"
OTHER = "https://other.example.org/"
AGENT = "Probe (+https://example.net/contact)"
SOURCES = [{
    "source_id": hashlib.sha256(FIRST.encode()).hexdigest(),
    "entry_url": FIRST,
    "institutions": [dict(id="0" * 64, kind="museum", name="Example", split="holdout")],
}]


class Clock:
    def __init__(self):
        self.now = 1_700_000_000.0
        self.sleeps = []

    def time(self):
        return self.now

    def monotonic(self):
        return self.now - 1_700_000_000.0

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def result(self, status=200, *, headers=None, error=None, body=b"public body", elapsed_ms=0):
        return SimpleNamespace(
            status=status, headers=headers or {}, error=error, body=body, elapsed_ms=elapsed_ms,
            captured_at=datetime.fromtimestamp(self.now, tz=timezone.utc).isoformat(),
        )


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr(capture_ledger, "time", fake)
    return fake


def collect(ledger, url, *, delay=0, sitemap=False):
    return ledger.capture(url, delay=delay, timeout=20, limit=1024, sitemap=sitemap)


def test_cache_resume_and_manifest_body_deduplication(tmp_path, clock):
    calls = []

    def fetch(url, **options):
        calls.append((url, options))
        return clock.result(headers={"Content-Type": "text/html", "Set-Cookie": "private=1"})

    with CaptureLedger(tmp_path, SOURCES, user_agent=AGENT, fetch=fetch, campaign_limit=2) as ledger:
        first = collect(ledger, "https://EXAMPLE.org:443/#first")
        assert collect(ledger, FIRST, sitemap=True) == first
        assert first.headers == {"content-type": "text/html"}
        assert first.read_body(1024) == b"public body"
        with pytest.raises(BlockingIOError):
            CaptureLedger(tmp_path, SOURCES, user_agent=AGENT, fetch=fetch, campaign_limit=2)

    with CaptureLedger(tmp_path, SOURCES, user_agent=AGENT, fetch=fetch, campaign_limit=2) as ledger:
        assert ledger.get(FIRST) == first
        assert collect(ledger, OTHER).path == first.path
        assert ledger.denial(SECOND) == "campaign_request_limit"
        with pytest.raises(ValueError, match="campaign_request_limit"):
            collect(ledger, SECOND)
        assert ledger.denial(FIRST) is None
        responses = ledger.responses()

    assert [url for url, _ in calls] == [FIRST, OTHER]
    assert calls[0][1] == dict(user_agent=AGENT, max_bytes=1024, timeout=20, sitemap=False)
    assert len(list((tmp_path / "bodies").iterdir())) == 1
    (tmp_path / "manifest.json").write_text(json.dumps(dict(
        schema_version=1, sources=SOURCES, responses=responses, study=dict(adequate=False),
    )))
    assert Archive(tmp_path).get(FIRST).read_body(1024) == b"public body"
    with pytest.raises(ValueError, match="settings changed"):
        CaptureLedger(tmp_path, SOURCES, user_agent=AGENT, fetch=fetch, campaign_limit=3)


def test_start_to_start_pacing_shared_by_hostname_and_persisted(tmp_path, clock):
    starts = []

    def fetch(url, **_options):
        starts.append((url, clock.monotonic()))
        if url == FIRST:
            clock.now += 3  # longer than the minimum; shorter than the next Crawl-delay
        return clock.result()

    with CaptureLedger(tmp_path, SOURCES, user_agent=AGENT, fetch=fetch, campaign_limit=5) as ledger:
        collect(ledger, FIRST)
        collect(ledger, OTHER)
        collect(ledger, SECOND, delay=4, sitemap=True)
        collect(ledger, "https://other.example.org/another")
    with CaptureLedger(tmp_path, SOURCES, user_agent=AGENT, fetch=fetch, campaign_limit=5) as ledger:
        collect(ledger, "https://example.org./next")

    assert starts == [
        (FIRST, 0), (OTHER, 3), (SECOND, 4), ("https://other.example.org/another", 5),
        ("https://example.org./next", 8),
    ]
    assert clock.sleeps == [1, 1, 3]


def test_pacing_uses_actual_send_after_slow_dns(tmp_path, clock):
    starts = []

    def fetch(url, **_options):
        starts.append(clock.monotonic())
        if url == FIRST:
            clock.now += 3
        result = clock.result()
        result.sent_monotonic = clock.monotonic()
        return result

    with CaptureLedger(tmp_path, SOURCES, user_agent=AGENT, fetch=fetch, campaign_limit=2) as ledger:
        collect(ledger, FIRST)
    with CaptureLedger(tmp_path, SOURCES, user_agent=AGENT, fetch=fetch, campaign_limit=2) as ledger:
        collect(ledger, SECOND)

    assert starts == [0, 5]
    assert clock.sleeps == [2]


@pytest.mark.parametrize("headers,delay", [
    ({"retry-after": "10"}, 10),
    ({"retry-after": "Tue, 14 Nov 2023 22:13:30 GMT"}, 10),
    ({"retry-after": "bad date"}, 60),
])
def test_429_blocks_uncached_urls_before_campaign_cap_after_resume(tmp_path, clock, headers, delay):
    calls = []

    def fetch(url, **_options):
        calls.append(url)
        return clock.result(429, headers=headers) if url == FIRST else clock.result()

    with CaptureLedger(tmp_path, SOURCES, user_agent=AGENT, fetch=fetch, campaign_limit=2) as ledger:
        assert collect(ledger, FIRST).status == 429
        assert ledger.denial(SECOND) == "host_cooldown"
    with CaptureLedger(tmp_path, SOURCES, user_agent=AGENT, fetch=fetch, campaign_limit=2) as ledger:
        assert collect(ledger, FIRST).status == 429
        assert ledger.denial(SECOND) == "host_cooldown"
        with pytest.raises(ValueError, match="host_cooldown"):
            collect(ledger, SECOND)
        assert collect(ledger, OTHER).status == 200
        assert ledger.denial(SECOND) == "host_cooldown"
        clock.now += delay
        assert ledger.denial(SECOND) == "campaign_request_limit"
    assert calls == [FIRST, OTHER]
    assert not clock.sleeps


def test_interrupted_dispatch_stays_a_gap_and_keeps_its_slot(tmp_path, clock):
    calls = []

    def interrupted(url, **_options):
        calls.append(url)
        raise KeyboardInterrupt

    def fetch(url, **_options):
        calls.append(url)
        return clock.result(status=None, error="timeout", body=b"discard partial bytes")

    with pytest.raises(KeyboardInterrupt), CaptureLedger(
        tmp_path, SOURCES, user_agent=AGENT, fetch=interrupted, campaign_limit=2,
    ) as ledger:
        collect(ledger, FIRST, delay=3)

    with CaptureLedger(tmp_path, SOURCES, user_agent=AGENT, fetch=fetch, campaign_limit=2) as ledger:
        assert ledger.gaps() == [{"url": FIRST, "reason": "capture_interrupted"}]
        assert ledger.get(FIRST) is None
        assert ledger.responses() == []
        assert ledger.denial(FIRST) == "capture_interrupted"
        with pytest.raises(ValueError, match="capture_interrupted"):
            collect(ledger, FIRST)
        result = collect(ledger, SECOND)
        assert result.status is None and result.error == "timeout"
        assert result.path is None and result.read_body(1024) == b""
        assert [item["url"] for item in ledger.responses()] == [SECOND]
        assert ledger.denial(OTHER) == "campaign_request_limit"
    assert calls == [FIRST, SECOND]
    assert clock.sleeps == [3]

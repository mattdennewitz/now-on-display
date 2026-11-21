"""Offline state and budget regression tests; no network transport is used."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Barrier

from pydantic import ValidationError
import pytest

from now_on_display.config import Config
from now_on_display.store import Store, parse_seeds, writer_lock
from now_on_display.urls import canonical_url, origin

START = "2025-01-01T00:00:00Z"
BEFORE_DEADLINE = "2025-01-01T00:00:59.999999Z"
DEADLINE = "2025-01-01T00:01:00Z"


def _run(store: Store, campaign: int, source: str, url: str) -> int:
    store.ensure_source(source, url)
    return store.run(campaign, source, START)


def _settle(store: Store, attempt: int, *, status=200, error=None, size=0, finished_at=START, **kwargs):
    store.settle(
        attempt, status=status, error=error, elapsed_ms=0, size=size, finished_at=finished_at, **kwargs
    )


def test_writer_lock_excludes_another_process_but_allows_reporting(tmp_path: Path):
    with Store(tmp_path) as store:
        store.campaign("ready", {}, START)
    command = [sys.executable, "-c", """
from pathlib import Path
import sys
from now_on_display.store import Store, WriterLockedError, writer_lock
state = Path(sys.argv[1])
with Store(state) as store:
    assert store.report('ready') == []
try:
    with writer_lock(state):
        print('acquired')
except WriterLockedError:
    print('locked')
""", str(tmp_path)]

    with writer_lock(tmp_path):
        call = subprocess.run(command, check=True, capture_output=True, text=True, timeout=10)
        assert call.stdout.strip() == "locked"
    call = subprocess.run(command, check=True, capture_output=True, text=True, timeout=10)
    assert call.stdout.strip() == "acquired"


def test_source_limit_charges_redirects_retries_and_archive_misses(tmp_path: Path):
    entry = "https://gallery.example/"
    with Store(tmp_path) as store:
        campaign = store.campaign("arm", {}, START)
        run = _run(store, campaign, "gallery", entry)
        first = store.reserve(run, entry + "robots.txt", "inventory", START, 4, 20)
        assert first is not None
        _settle(store, first, status=404, body=b"")
        fetch = store.reserve(run, entry, "inventory", START, 4, 20)
        assert fetch is not None
        _settle(store, fetch, status=302, headers={"Location": "/exhibitions"}, body=b"")
        redirect = store.reserve(run, entry + "exhibitions", "inventory", START, 4, 20)
        assert redirect is not None
        _settle(store, redirect, status=503, body=b"")
        retry = store.reserve(run, entry + "exhibitions", "inventory", START, 4, 20)
        assert retry is not None
        _settle(store, retry, status=None, error="archive_miss")
        assert store.reserve(run, entry + "objects", "samples", START, 4, 20) is None
        attempts = store.attempts(run)
        assert [a["id"] for a in attempts] == [first, fetch, redirect, retry]
        assert [a["http_status"] for a in attempts] == [404, 302, 503, None]
        assert attempts[1]["headers"] == {"location": "/exhibitions"}
        assert attempts[-1]["error"] == "archive_miss"


def test_concurrent_reservations_share_the_campaign_cap(tmp_path: Path):
    urls = ["https://museum.example/", "https://gallery.example/"]
    with Store(tmp_path) as store:
        campaign = store.campaign("arm", {"campaign_request_limit": 1}, START)
        runs = [_run(store, campaign, str(index), url) for index, url in enumerate(urls)]
    gate = Barrier(2, timeout=10)

    def reserve(run_id: int, url: str) -> int | None:
        with Store(tmp_path) as store:
            gate.wait()
            return store.reserve(run_id, url, "inventory", START, 40, 1)

    with ThreadPoolExecutor(2) as pool:
        admitted = list(pool.map(reserve, runs, urls))
    assert sum(attempt is not None for attempt in admitted) == 1
    with Store(tmp_path) as store:
        attempts = [attempt for run in runs for attempt in store.attempts(run)]
        assert len(attempts) == 1 and attempts[0]["state"] == "in_flight"
        assert all(store.reserve(run, url, "inventory", START, 40, 1) is None for run, url in zip(runs, urls))


def test_hostname_cooldown_survives_restart_and_is_inclusive_at_deadline(tmp_path: Path):
    with Store(tmp_path) as store:
        campaign = store.campaign("previous", {}, START)
        run = _run(store, campaign, "shared-a", "https://shared.example/a")
        attempt = store.reserve(run, "https://shared.example/robots.txt", "inventory", START, 40, 40)
        assert attempt is not None
        _settle(store, attempt, status=429, cooldown=("shared.example", DEADLINE))

    with Store(tmp_path) as store:
        campaign = store.campaign("restart", {}, START)
        same = _run(store, campaign, "shared-b", "http://shared.example/b")
        different = _run(store, campaign, "independent", "https://other.example/")
        assert store.cooldown("SHARED.EXAMPLE.") == DEADLINE
        assert store.last_start("shared.example") == START
        assert store.reserve(same, "http://SHARED.EXAMPLE./b", "inventory", BEFORE_DEADLINE, 1, 2) is None
        assert store.attempts(same) == []
        assert store.reserve(different, "https://other.example/", "inventory", BEFORE_DEADLINE, 1, 2) is not None
        attempt = store.reserve(same, "http://shared.example/b", "inventory", DEADLINE, 1, 2)
        assert attempt is not None
        assert store.last_start("shared.example") == DEADLINE
        assert store.last_start("shared.example", BEFORE_DEADLINE) == START
        assert store.last_start("shared.example", DEADLINE) == DEADLINE
        _settle(store, attempt, status=429, finished_at=DEADLINE, cooldown=("shared.example", START))
        assert store.cooldown("shared.example") == DEADLINE
        assert store.campaign_time(campaign) == DEADLINE


def test_snapshot_and_attempt_are_durable_before_classification(tmp_path: Path):
    entry = "https://gallery.example/"
    capture_time = "2024-09-26T10:00:00Z"
    body = b"<h1>Gallery</h1>"
    with Store(tmp_path) as store:
        campaign = store.campaign("arm", {"b": 2, "a": 1}, START)
        run = _run(store, campaign, "gallery", entry)
        attempt = store.reserve(run, entry, "inventory", START, 40, 40)
        assert attempt is not None
        with pytest.raises(ValueError, match="snapshot size"):
            _settle(store, attempt, size=1, body=body)
        assert store.attempts(run)[0]["state"] == "in_flight"
        _settle(store, attempt, size=len(body), body=body, final_url=entry, captured_at=capture_time,
                headers={"Content-Type": "text/html", "ETag": "sample", "Set-Cookie": "secret"})
        limited = store.reserve(run, entry + "sample", "samples", START, 40, 40)
        assert limited is not None
        _settle(store, limited, error="byte_limit", size=10)

    with Store(tmp_path) as store:
        assert store.campaign("arm", {"a": 1, "b": 2}, DEADLINE) == campaign
        assert store.run(campaign, "gallery", DEADLINE) == run
        assert store.run_started_at(run) == START
        with pytest.raises(ValueError, match="different configuration"):
            store.campaign("arm", {"a": 3, "b": 2}, DEADLINE)
        observations = store.attempts(run)
        assert observations[0]["captured_at"] == capture_time
        assert observations[0]["headers"] == {"content-type": "text/html", "etag": "sample"}
        assert observations[1]["bytes"] == 10
        assert store.body(limited) is None
        assert store.body(attempt) == body
        assert store.classification(attempt, "input", "v1") is None
        result = {"schema_version": 1, "page_type": "other"}
        store.save_classification(attempt, "input", "v1", result)
        assert store.classification(attempt, "input", "v1") == result
        assert store.classification(attempt, "input", "v2") is None

        new_campaign = store.campaign("new-arm", {}, DEADLINE)
        new_run = _run(store, new_campaign, "gallery", entry)
        new_attempt = store.reserve(new_run, entry, "inventory", DEADLINE, 40, 40)
        assert new_attempt is not None and new_attempt != attempt
        _settle(store, new_attempt, size=len(body), body=body, finished_at=DEADLINE)
        assert store.db.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 1
        assert store.classification(new_attempt, "input", "v1") == result
        assert store.attempts(new_run)[0]["finished_at"] != observations[0]["finished_at"]


def test_frozen_order_and_strategy_versions_preserve_previous_results(tmp_path: Path):
    with Store(tmp_path) as store:
        campaign = store.campaign("arm", {}, START)
        run = _run(store, campaign, "gallery", "https://gallery.example/")
        empty_run = _run(store, campaign, "museum", "https://museum.example/")
        first = {"url": "https://gallery.example/object/2", "family_key": "objects"}
        second = {"url": "https://gallery.example/object/1", "family_key": "objects"}
        assert store.freeze_samples(run, [first, second], START) == [first, second]
        assert store.freeze_samples(run, [second], DEADLINE) == [first, second]
        assert store.freeze_samples(empty_run, [], START) == []
        assert store.freeze_samples(empty_run, [first], DEADLINE) == []
        partial = {"schema_version": 1, "status": "partial"}
        completed = {"schema_version": 1, "status": "completed"}
        store.finish(run, "partial", "budget", START, partial)
        store.finish(run, "partial", "budget", DEADLINE, partial)
        store.finish(run, "completed", None, DEADLINE, completed)
        assert store.strategy(run) == completed
        assert store.report("arm") == [completed]
        assert store.db.execute("SELECT COUNT(*) FROM strategies").fetchone()[0] == 2
        new_campaign = store.campaign("another", {}, DEADLINE)
        store.run(new_campaign, "gallery", DEADLINE)
        assert store.report("another") == []
        assert store.report("arm") == [completed]


def test_seed_institution_identity_and_atomic_import(tmp_path: Path):
    museums = tmp_path / "museums.csv"
    galleries = tmp_path / "galleries.csv"
    museum_header = "Museum Name,City,State / Region,Country,Country Code,Official Website URL,Operating Status\n"
    gallery_header = "Gallery Name,Size Tier,City & State,Official Website URL\n"
    museums.write_text(museum_header + "Museum One,City,NY,USA,US,HTTPS://Shared.Example:443#about,Active\n"
                       "Museum Two,City,NY,USA,US,https://shared.example/,Active\n", encoding="utf-8")
    galleries.write_text(gallery_header + "Gallery,Large,NY,https://shared.example/Gallery \n", encoding="utf-8")
    rows = parse_seeds(museums, galleries)
    assert rows[0]["source_id"] == rows[1]["source_id"] != rows[2]["source_id"]
    assert len({row["id"] for row in rows}) == 3
    assert rows[2]["seed_json"]["Official Website URL"].endswith(" ")
    with Store(tmp_path / "state") as store:
        assert store.db.execute("PRAGMA user_version").fetchone()[0] == 1
        assert store.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert store.db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert store.import_seeds([]) == {"imported": 0, "unchanged": 0, "errors": 0}
        assert store.import_seeds(rows) == {"imported": 3, "unchanged": 0, "errors": 0}
        assert store.import_seeds(rows) == {"imported": 0, "unchanged": 3, "errors": 0}
        sources = store.sources()
        assert {source["entry_url"]: len(source["institutions"]) for source in sources} == {
            "https://shared.example/": 2, "https://shared.example/Gallery": 1
        }
        with pytest.raises(sqlite3.IntegrityError):
            store.import_seeds([
                {**rows[0], "id": "new-id", "entry_url": "https://new.example/", "source_id": "new"},
                {**rows[0], "id": "invalid-id", "kind": "invalid"},
            ])
        assert store.sources() == sources
        galleries.write_text(gallery_header + "Gallery,Large,NY,ftp://shared.example/\n", encoding="utf-8")
        with pytest.raises(ValueError, match=r"galleries\.csv:2: invalid Official Website URL"):
            store.import_seeds(parse_seeds(museums, galleries))
        assert store.sources() == sources
        museums.write_text(museum_header, encoding="utf-8")
        galleries.write_text(gallery_header, encoding="utf-8")
        assert parse_seeds(museums, galleries) == []


def test_newer_sqlite_schema_is_refused(tmp_path: Path):
    with Store(tmp_path) as store:
        store.db.execute("PRAGMA user_version = 2")
    with pytest.raises(ValueError, match="unsupported SQLite schema version 2"):
        Store(tmp_path)


def test_strict_config_and_canonical_url(tmp_path: Path):
    path = tmp_path / "replay.toml"
    contact = 'user_agent = "OfflineProbe/1.0 (contact: probe@example.org)"\n'
    path.write_text(contact + "campaign_request_limit = 100\n", encoding="utf-8")
    config = Config.load(path)
    assert config.model_dump(mode="json")["source_request_limit"] == 40
    assert config.response_byte_limit == 2 * 1024**2 and config.sample_reserve == 12
    path.write_text(contact + "campaign_request_limit = 10\nsource_request_limit = 3\nsample_reserve = 1\n",
                    encoding="utf-8")
    assert Config.load(path).sample_reserve == 1
    for text in (
        'user_agent = "OfflineProbe/1.0"\ncampaign_request_limit = 100\n',
        contact + 'campaign_request_limit = "100"\n',
        contact + "campaign_request_limit = true\n",
        contact + "campaign_request_limit = 0\n",
        contact + "campaign_request_limit = 100\nallow_paid = true\n",
        contact + "campaign_request_limit = 100\nsource_request_limit = 3\nsample_reserve = 2\n",
        contact + "campaign_request_limit = 100\nsource_byte_limit = 1\nresponse_byte_limit = 2\n",
    ):
        path.write_text(text, encoding="utf-8")
        with pytest.raises(ValidationError):
            Config.load(path)
    assert canonical_url("HTTP://Host.Example:80/A/%2f//?b=2&a=%20#section") == (
        "http://host.example/A/%2f//?b=2&a=%20"
    )
    assert canonical_url("https://host.example?#section") == "https://host.example/?"
    assert origin("https://HOST.example:443/A?b=2") == "https://host.example"
    for url in ("ftp://host.example/", "https://host.example:8000/", "https://user@host.example/",
                "http://127.0.0.1/", "http://127.1/", "http://[::1]/", "https://localhost/",
                "https://[v1.somewhere]other.example/", "https://host.example/\tsecret"):
        with pytest.raises(ValueError):
            canonical_url(url)

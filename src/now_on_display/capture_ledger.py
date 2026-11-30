"""A single-writer journal for explicitly authorized public capture collection."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import sqlite3
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from .archive import SAFE_HEADERS, ArchivedResponse, Capture, Source
from .budget import _retry_delay
from .urls import canonical_url


class CaptureLedger:
    def __init__(self, root: Path, sources: list, *, user_agent: str, fetch: Callable,
                 campaign_limit: int):
        if type(campaign_limit) is not int or campaign_limit < 1:
            raise ValueError("collection campaign limit must be a positive integer")
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.user_agent = user_agent
        self.fetch = fetch
        self.campaign_limit = campaign_limit
        settings = json.dumps({
            "sources": [Source.model_validate(row).model_dump() for row in sources],
            "user_agent": user_agent,
            "campaign_limit": campaign_limit,
        }, sort_keys=True)
        self._starts: dict[str, tuple[float, float]] = {}
        self._lock = (self.root / ".capture.lock").open("ab")
        self._db = None
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._open(settings)
        except BaseException:
            self.close()
            raise

    def _open(self, settings: str) -> None:
        db = self._db = sqlite3.connect(self.root / "captures.sqlite3")
        version, = db.execute("PRAGMA user_version").fetchone()
        if version not in (0, 1):
            raise ValueError("unsupported capture ledger version")
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA synchronous = FULL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS campaign (settings TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS requests (
                url TEXT PRIMARY KEY, host TEXT NOT NULL, delay REAL NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('in_flight', 'interrupted', 'captured')),
                envelope TEXT,
                CHECK ((state = 'captured') = (envelope IS NOT NULL))
            );
            CREATE TABLE IF NOT EXISTS hosts (
                name TEXT PRIMARY KEY, started REAL NOT NULL, delay REAL NOT NULL,
                cooldown REAL NOT NULL DEFAULT 0
            );
            PRAGMA user_version = 1;
        """)
        with db:
            row = db.execute("SELECT settings FROM campaign").fetchone()
            if row is None:
                db.execute("INSERT INTO campaign VALUES (?)", (settings,))
            elif row[0] != settings:
                raise ValueError("collection settings changed for this capture ledger")
            # The dispatch may already have happened. Charge the slot, never repeat
            # the URL, and start a conservative launch interval at recovery time.
            for host, delay in db.execute(
                "SELECT host, MAX(delay) FROM requests WHERE state = 'in_flight' GROUP BY host"
            ):
                self._record_start(host, time.time(), delay)
            db.execute("UPDATE requests SET state = 'interrupted' WHERE state = 'in_flight'")
        bodies = self.root / "bodies"
        if not bodies.exists():
            bodies.mkdir()
            _sync_directory(self.root)
        # A crash before rename can leave only an unpublished temporary file.
        for pending in bodies.glob(".pending-*"):
            pending.unlink()

    def __enter__(self) -> CaptureLedger:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        try:
            if self._db is not None:
                self._db.close()
                self._db = None
        finally:
            self._lock.close()

    def _record_start(self, host: str, started: float, delay: float) -> None:
        self._db.execute("""
            INSERT INTO hosts (name, started, delay) VALUES (?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET started = excluded.started, delay = excluded.delay
        """, (host, started, delay))

    def _archived(self, capture: Capture) -> ArchivedResponse:
        path = self.root / capture.body_path if capture.body_path else None
        return ArchivedResponse(capture, path)

    def get(self, url: str) -> ArchivedResponse | None:
        row = self._db.execute("SELECT envelope FROM requests WHERE url = ?", (canonical_url(url),)).fetchone()
        if row is None or row[0] is None:
            return None
        return self._archived(Capture.model_validate_json(row[0]))

    def denial(self, url: str) -> str | None:
        url = canonical_url(url)
        row = self._db.execute("SELECT state FROM requests WHERE url = ?", (url,)).fetchone()
        if row == ("captured",):
            return None
        timing = self._db.execute("SELECT cooldown FROM hosts WHERE name = ?", (_hostname(url),)).fetchone()
        if timing is not None and timing[0] > time.time():
            return "host_cooldown"
        if row is not None:
            return "capture_interrupted"
        if self._db.execute("SELECT COUNT(*) FROM requests").fetchone()[0] >= self.campaign_limit:
            return "campaign_request_limit"
        return None

    def capture(self, url: str, *, delay: int | float, timeout: float, limit: int,
                sitemap: bool, truncate_sitemap: bool = False) -> ArchivedResponse:
        url = canonical_url(url)
        cached = self.get(url)
        if cached is not None:
            return cached
        if reason := self.denial(url):
            raise ValueError(reason)
        if not math.isfinite(delay):
            raise ValueError("collection pacing delay must be finite")
        delay = max(2.0, delay)
        host = _hostname(url)
        self._pace(host, delay)
        with self._db:
            self._db.execute(
                "INSERT INTO requests (url, host, delay, state) VALUES (?, ?, ?, 'in_flight')",
                (url, host, delay),
            )
        # Take the launch timestamps after the durable reservation, immediately
        # before invoking transport. Neither is based on response completion.
        started = time.time()
        self._starts[host] = (time.monotonic(), delay)
        if truncate_sitemap:
            result = self.fetch(
                url, user_agent=self.user_agent, max_bytes=limit, timeout=timeout,
                sitemap=sitemap, truncate_sitemap=True,
            )
        else:
            result = self.fetch(url, user_agent=self.user_agent, max_bytes=limit, timeout=timeout, sitemap=sitemap)
        if (sent := getattr(result, "sent_monotonic", None)) is not None:
            started = time.time() - (time.monotonic() - sent)
            self._starts[host] = (sent, delay)
        body = result.body if result.error is None else None
        decoded_bytes = getattr(result, "decoded_bytes_read", None)
        if decoded_bytes is not None and not 0 <= decoded_bytes <= limit:
            raise ValueError("capture transport exceeded the decoded-byte cap")
        if body is not None and (not isinstance(body, bytes) or len(body) > limit):
            raise ValueError("capture transport returned an invalid body")
        digest = hashlib.sha256(body).hexdigest() if body is not None else None
        headers = {key.lower(): value for key, value in result.headers.items() if key.lower() in SAFE_HEADERS}
        capture = Capture(
            url=url, captured_at=result.captured_at, status=result.status, error=result.error,
            headers=headers, sha256=digest, body_path=f"bodies/{digest}" if digest else None,
            bytes=len(body) if body is not None else 0, elapsed_ms=result.elapsed_ms,
            decoded_bytes_read=decoded_bytes,
            truncated=bool(getattr(result, "truncated", False)),
            provenance="direct_public_capture",
        )
        if body is not None:
            self._write_body(self.root / capture.body_path, body)
        with self._db:
            self._record_start(host, started, delay)
            if capture.status == 429:
                retry_after = None if capture.error == "invalid_response_headers" else capture.headers.get("retry-after")
                seconds = _retry_delay(retry_after, capture.captured_at)
                # SQLite REAL can represent infinity; extremely large advertised
                # waits must not wrap, overflow or shorten an existing cooldown.
                deadline = math.inf if seconds > 1e300 else time.time() + seconds
                self._db.execute("UPDATE hosts SET cooldown = MAX(cooldown, ?) WHERE name = ?", (deadline, host))
            self._db.execute(
                "UPDATE requests SET state = 'captured', envelope = ? WHERE url = ?",
                (capture.model_dump_json(), url),
            )
        return self._archived(capture)

    def _pace(self, host: str, delay: float) -> None:
        recent = self._starts.get(host)
        if recent is not None:
            started, previous_delay = recent
            now = time.monotonic
        else:
            row = self._db.execute("SELECT started, delay FROM hosts WHERE name = ?", (host,)).fetchone()
            if row is None:
                return
            started, previous_delay = row
            now = time.time
        not_before = started + max(previous_delay, delay)
        while (remaining := not_before - now()) > 0:
            time.sleep(remaining)

    @staticmethod
    def _write_body(path: Path, body: bytes) -> None:
        if path.exists():
            if path.read_bytes() != body:
                raise ValueError("content-addressed capture body does not match existing bytes")
            return
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False) as stream:
                temp_path = Path(stream.name)
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            temp_path.replace(path)
            _sync_directory(path.parent)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def responses(self) -> list[dict]:
        return [json.loads(row[0]) for row in self._db.execute(
            "SELECT envelope FROM requests WHERE state = 'captured' ORDER BY url"
        )]

    def gaps(self) -> list[dict]:
        return [{"url": row[0], "reason": "capture_interrupted"} for row in self._db.execute(
            "SELECT url FROM requests WHERE state != 'captured' ORDER BY url"
        )]


def _hostname(url: str) -> str:
    # A trailing DNS root dot changes URL identity, not the physical hostname.
    return urlsplit(url).hostname.removesuffix(".")


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

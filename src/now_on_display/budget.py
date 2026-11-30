"""Deterministic admission and settlement for archive-only target requests."""

import gzip
import re
import zlib
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from io import BytesIO
from urllib.parse import urlsplit

from .capture_http import _trim_utf8

_DIRECT_TIMEOUT_MS = 20_000
_NON_RETRYABLE = {
    "archive_miss", "interrupted", "response_byte_limit", "source_byte_limit",
    "malformed_sitemap_gzip", "incomplete_response", "deadline", "invalid_archive_body",
}
_ASSET_TYPES = {"application/pdf", "application/javascript", "text/javascript", "text/css"}


def _retry_delay(value, captured_at):
    try:
        if value is None:
            return 60
        value = value.strip()
        if re.fullmatch(r"[0-9]+", value):
            return int(value)
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, (date - datetime.fromisoformat(captured_at)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 60


@dataclass(slots=True)
class ReplayClock:
    now: datetime

    def stamp(self):
        return self.now.isoformat()


@dataclass(slots=True)
class Attempt:
    row: dict
    index: int
    truncated: bool = False

    @property
    def successful(self):
        return self.row["snapshot_hash"] is not None and self.reason is None

    @property
    def reason(self):
        status = self.row["http_status"]
        if status == 429:
            return "rate_limited"
        if status in {401, 403}:
            return "auth_required"
        if self.row["error"]:
            return self.row["error"]
        if status is None or not 200 <= status < 300:
            return "http_error"
        return None

    @property
    def retryable(self):
        status = self.row["http_status"]
        error = self.row["error"]
        if error in _NON_RETRYABLE:
            return False
        return (status is None and error is not None) or (status is not None and 500 <= status < 600)


class Budget:
    def __init__(self, store, archive, config, run_id, clock, *, reserve_samples, collector=None):
        self.store = store
        self.archive = archive
        self.collector = collector
        self.config = config
        self.run_id = run_id
        self.clock = clock
        self.reserve_samples = reserve_samples
        self.deadline = datetime.fromisoformat(store.run_started_at(run_id)) + timedelta(
            seconds=config.deadline_seconds,
        )
        self.by_url = defaultdict(list)
        self.attempts = []
        self.reached = 0
        self.used_bytes = 0
        for row in store.attempts(run_id):
            if row["state"] == "in_flight":
                store.settle(
                    row["id"], status=None, error="interrupted", elapsed_ms=0, size=0,
                    finished_at=row["started_at"], final_url=row["url"],
                )
                row.update(
                    state="settled", error="interrupted", elapsed_ms=0, bytes=0,
                    finished_at=row["started_at"], final_url=row["url"],
                )
            self._record(row)

    def _record(self, row, *, truncated=False):
        attempt = Attempt(row, len(self.attempts) + 1, truncated=truncated)
        self.attempts.append(attempt)
        self.by_url[row["url"]].append(attempt)
        return attempt

    def replay(self, attempt):
        """Advance only through the reached portion of the persisted chronology."""
        while self.reached < attempt.index:
            item = self.attempts[self.reached]
            self.used_bytes += item.row["bytes"]
            self.clock.now = max(self.clock.now, datetime.fromisoformat(item.row["finished_at"]))
            self.reached += 1

    def _limits(self, hostname, phase, delay):
        cfg = self.config
        now = self.clock.now
        if self.reached >= cfg.source_request_limit:
            return now, "source_request_limit"
        if phase == "discovery" and self.reserve_samples and (
            self.reached >= cfg.source_request_limit - self.reserve_samples
        ):
            return now, "sample_reserve"
        if self.used_bytes >= cfg.source_byte_limit:
            return now, "source_byte_limit"
        if (until := self.store.cooldown(hostname)) is not None and now < datetime.fromisoformat(until):
            return now, "host_cooldown"
        if (last := self.store.last_start(hostname, self.clock.stamp())) is not None:
            now = max(now, datetime.fromisoformat(last) + timedelta(seconds=max(2, delay)))
        if self.deadline - now < timedelta(milliseconds=1):
            return now, "deadline"
        return now, None

    def _read(self, response, is_sitemap, *, allow_truncate=False):
        cfg = self.config
        remaining = cfg.source_byte_limit - self.used_bytes
        limit = min(cfg.response_byte_limit, remaining)
        reason = "source_byte_limit" if remaining <= cfg.response_byte_limit else "response_byte_limit"
        truncate = bool(is_sitemap and allow_truncate and limit > 0)
        truncated = bool(getattr(response, "truncated", False))
        if response.bytes > limit:
            if not truncate:
                return None, limit, reason, False
            try:
                body = response.read_body(response.bytes)
            except ValueError:
                return None, response.bytes, "invalid_archive_body", False
            if body.startswith(b"\x1f\x8b"):
                try:
                    with gzip.GzipFile(fileobj=BytesIO(body)) as stream:
                        expanded = stream.read(limit + 1)
                except (OSError, EOFError, zlib.error):
                    return None, min(len(body), limit), "malformed_sitemap_gzip", False
                if len(expanded) > limit:
                    return _trim_utf8(expanded[:limit]), limit, None, True
                return expanded, len(expanded), None, False
            return _trim_utf8(body[:limit]), limit, None, True
        try:
            body = response.read_body(limit)
        except ValueError:
            return None, response.bytes, "invalid_archive_body", False
        if is_sitemap and body.startswith(b"\x1f\x8b"):
            try:
                with gzip.GzipFile(fileobj=BytesIO(body)) as stream:
                    expanded = stream.read(limit + 1)
            except (OSError, EOFError, zlib.error):
                return None, len(body), "malformed_sitemap_gzip", False
            if len(expanded) > limit:
                if truncate:
                    return _trim_utf8(expanded[:limit]), limit, None, True
                return None, limit, reason, False
            body = expanded
        return body, len(body), None, truncated

    def target(self, url, phase, *, delay=0, is_sitemap=False, truncate_sitemap=None):
        """Reserve, read exactly this URL's archived response, and commit its outcome."""
        hostname = urlsplit(url).hostname
        started, reason = self._limits(hostname, phase, delay)
        if reason is not None:
            return None, reason
        if self.collector is not None and (denial := self.collector.denial(url)) is not None:
            return None, denial
        if self.reached != len(self.attempts):
            raise RuntimeError("request order differs from the persisted replay")
        attempt_id = self.store.reserve(
            self.run_id, url, phase, started.isoformat(), self.config.source_request_limit,
            self.config.campaign_request_limit,
        )
        if attempt_id is None:
            return None, "campaign_request_limit"

        allow_truncate = self.config.truncate_oversized_sitemaps if truncate_sitemap is None else truncate_sitemap
        chosen_limit = min(_DIRECT_TIMEOUT_MS, (self.deadline - started) // timedelta(milliseconds=1))
        if self.collector is None:
            response = self.archive.get(url)
        else:
            capture_kwargs = dict(
                delay=delay, timeout=chosen_limit / 1000,
                limit=min(self.config.response_byte_limit, self.config.source_byte_limit - self.used_bytes),
                sitemap=is_sitemap,
            )
            if is_sitemap and allow_truncate:
                capture_kwargs["truncate_sitemap"] = True
            response = self.collector.capture(url, **capture_kwargs)
        status = None
        headers = {}
        captured_at = None
        body = None
        elapsed = size = 0
        cooldown = None
        truncated = False
        if response is None:
            error = "archive_miss"
        else:
            status = response.status
            headers = response.headers
            captured_at = response.captured_at
            error = response.error
            mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            charged = min(getattr(response, "decoded_bytes_read", response.bytes),
                          self.config.response_byte_limit, self.config.source_byte_limit - self.used_bytes)
            elapsed = min(response.elapsed_ms, chosen_limit)
            if response.elapsed_ms > chosen_limit:
                status = None
                error = "deadline" if chosen_limit < _DIRECT_TIMEOUT_MS else "timeout"
                size = charged
            elif error is not None:
                size = charged
            elif status == 206:
                size = charged
                error = "incomplete_response"
            elif not is_sitemap and (
                mime in _ASSET_TYPES or mime.startswith(("image/", "audio/", "video/", "font/"))
            ):
                error = "asset"
            else:
                body, size, error, truncated = self._read(response, is_sitemap, allow_truncate=allow_truncate)

        self.clock.now = started + timedelta(milliseconds=elapsed)
        if status == 429:
            wait = _retry_delay(headers.get("retry-after"), captured_at)
            try:
                not_before = self.clock.now + timedelta(seconds=wait)
            except OverflowError:
                not_before = self.clock.now + timedelta(seconds=60)
            cooldown = hostname, not_before.isoformat()
        self.store.settle(
            attempt_id, status=status, error=error, elapsed_ms=elapsed, size=size,
            finished_at=self.clock.stamp(), body=body, headers=headers, final_url=url,
            cooldown=cooldown, captured_at=captured_at,
        )
        # The store owns content addressing; this local marker is only a presence bit.
        row = {
            "id": attempt_id, "url": url, "phase": phase, "started_at": started.isoformat(),
            "finished_at": self.clock.stamp(), "state": "settled", "http_status": status,
            "error": error, "bytes": size, "elapsed_ms": elapsed, "captured_at": captured_at,
            "final_url": url, "headers": headers, "snapshot_hash": body is not None or None,
        }
        attempt = self._record(row, truncated=truncated)
        self.replay(attempt)
        return attempt, None

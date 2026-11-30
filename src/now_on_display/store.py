"""Seed identity, admission transactions, and persisted replay state."""

from collections.abc import Iterator
from contextlib import contextmanager
import csv
from datetime import UTC, datetime
import errno
import fcntl
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit

from .snapshots import selected_headers, write_snapshot
from .urls import canonical_url

_SCHEMA_VERSION = 1
_WEBSITE = "Official Website URL"
_SEEDS = {
    "museum": (
        "Museum Name", ("City", "State / Region", "Country", "Country Code"), "Operating Status"
    ),
    "gallery": ("Gallery Name", ("City & State",), "Size Tier"),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS institutions (
    id TEXT PRIMARY KEY NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('museum', 'gallery')),
    name TEXT NOT NULL,
    seed_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY NOT NULL,
    entry_url TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS institution_sources (
    institution_id TEXT NOT NULL REFERENCES institutions(id),
    source_id TEXT NOT NULL REFERENCES sources(id),
    PRIMARY KEY (source_id, institution_id)
);
CREATE TABLE IF NOT EXISTS campaigns (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    config_json TEXT NOT NULL,
    config_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id),
    source_id TEXT NOT NULL REFERENCES sources(id),
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'partial', 'blocked', 'failed')),
    stop_reason TEXT,
    sample_frozen_at TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE (campaign_id, source_id)
);
CREATE TABLE IF NOT EXISTS frontier (
    run_id INTEGER NOT NULL REFERENCES runs(id),
    url TEXT NOT NULL,
    kind TEXT NOT NULL,
    discovery_parent TEXT,
    state TEXT NOT NULL,
    family_key TEXT,
    reason TEXT,
    PRIMARY KEY (run_id, url, kind)
);
CREATE TABLE IF NOT EXISTS samples (
    run_id INTEGER NOT NULL REFERENCES runs(id),
    url TEXT NOT NULL,
    family_key TEXT NOT NULL,
    sample_order INTEGER NOT NULL,
    PRIMARY KEY (run_id, url),
    UNIQUE (run_id, sample_order)
);
CREATE TABLE IF NOT EXISTS host_cooldowns (
    hostname TEXT PRIMARY KEY NOT NULL,
    not_before_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    url TEXT NOT NULL,
    hostname TEXT NOT NULL,
    tier TEXT NOT NULL DEFAULT 'direct' CHECK (tier = 'direct'),
    phase TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('in_flight', 'settled')),
    http_status INTEGER CHECK (http_status BETWEEN 100 AND 599),
    error TEXT,
    elapsed_ms INTEGER CHECK (elapsed_ms >= 0),
    bytes INTEGER CHECK (bytes >= 0),
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS attempts_run ON attempts(run_id);
CREATE INDEX IF NOT EXISTS attempts_hostname_started ON attempts(hostname, started_at DESC);
CREATE TABLE IF NOT EXISTS snapshots (
    hash TEXT PRIMARY KEY NOT NULL,
    relative_path TEXT NOT NULL,
    content_type TEXT,
    bytes INTEGER NOT NULL CHECK (bytes >= 0)
);
CREATE TABLE IF NOT EXISTS responses (
    attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
    snapshot_hash TEXT REFERENCES snapshots(hash),
    final_url TEXT,
    selected_headers_json TEXT NOT NULL,
    captured_at TEXT
);
CREATE TABLE IF NOT EXISTS classifications (
    snapshot_hash TEXT NOT NULL REFERENCES snapshots(hash),
    input_hash TEXT NOT NULL,
    classifier_version TEXT NOT NULL,
    result_json TEXT NOT NULL,
    PRIMARY KEY (snapshot_hash, input_hash, classifier_version)
);
CREATE TABLE IF NOT EXISTS strategies (
    run_id INTEGER NOT NULL REFERENCES runs(id),
    version INTEGER NOT NULL,
    recorded_at TEXT NOT NULL,
    result_json TEXT NOT NULL,
    PRIMARY KEY (run_id, version)
);
"""


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: str) -> str:
    return sha256(value.encode("utf-8")).hexdigest()


def _parse_seed_file(path: Path, kind: str) -> Iterator[dict]:
    path = Path(path)
    name_field, locations, metadata_field = _SEEDS[kind]
    row_number = 1
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            fields = next(reader, [])
            missing = sorted({name_field, *locations, metadata_field, _WEBSITE} - set(fields))
            if missing:
                raise ValueError(f"missing headers: {', '.join(missing)}")
            if len(fields) != len(set(fields)) or any(not field or "\x00" in field for field in fields):
                raise ValueError("duplicate, empty, or invalid header")
            while True:
                row_number = reader.line_num + 1
                values = next(reader, None)
                if values is None:
                    break
                if len(values) != len(fields) or any("\x00" in value for value in values):
                    raise ValueError("malformed CSV row")
                seed = dict(zip(fields, values, strict=True))
                name = seed[name_field]
                if not name.strip():
                    raise ValueError(f"empty {name_field}")
                try:
                    entry_url = canonical_url(seed[_WEBSITE].strip(" \t"))
                except ValueError as error:
                    raise ValueError(f"invalid {_WEBSITE}: {error}") from error
                yield {
                    "id": _digest(_json([kind, name, [seed[field] for field in locations], entry_url])),
                    "kind": kind,
                    "name": name,
                    "seed_json": seed,
                    "source_id": _digest(entry_url),
                    "entry_url": entry_url,
                }
    except (ValueError, csv.Error) as error:
        raise ValueError(f"{path}:{row_number}: {error}") from error


def parse_seeds(museums: Path, galleries: Path) -> list[dict]:
    """Validate both inputs and derive stable institution and source IDs."""
    return [*_parse_seed_file(museums, "museum"), *_parse_seed_file(galleries, "gallery")]


class WriterLockedError(RuntimeError):
    """Another command holds the state directory's advisory writer lock."""


@contextmanager
def writer_lock(state: Path) -> Iterator[None]:
    state = Path(state)
    state.mkdir(parents=True, exist_ok=True)
    with (state / ".writer.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            raise WriterLockedError(f"state directory is already locked: {state}") from error
        yield


def _timestamp(value: str) -> str:
    """Make all ordered timestamps lexically comparable at microsecond precision."""
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("expected a timezone-aware timestamp")
    return instant.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _public_time(value: str) -> str:
    return value.removesuffix(".000000Z") + "Z" if value.endswith(".000000Z") else value


def _hostname(hostname: str) -> str:
    return hostname.lower().removesuffix(".")


class Store:
    def __init__(self, state: Path):
        self.root = Path(state)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.root / "probe.sqlite3", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, _SCHEMA_VERSION):
                raise ValueError(f"unsupported SQLite schema version {version}")
            self.db.execute("PRAGMA foreign_keys = ON")
            mode = self.db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if mode != "wal":
                raise RuntimeError("could not enable SQLite WAL")
            if version == 0:
                self.db.executescript(f"BEGIN IMMEDIATE;{_SCHEMA}PRAGMA user_version = {_SCHEMA_VERSION};COMMIT;")
        except BaseException:
            self.db.close()
            raise

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.db.close()

    @contextmanager
    def _write(self) -> Iterator[None]:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def import_seeds(self, rows: list[dict]) -> dict:
        imported = 0
        with self._write():
            for row in rows:
                self.ensure_source(row["source_id"], row["entry_url"])
                cursor = self.db.execute(
                    """INSERT INTO institutions(id, kind, name, seed_json) VALUES (?, ?, ?, ?)
                       ON CONFLICT(id) DO NOTHING""",
                    (row["id"], row["kind"], row["name"], _json(row["seed_json"])),
                )
                imported += cursor.rowcount
                self.db.execute(
                    """INSERT INTO institution_sources(institution_id, source_id) VALUES (?, ?)
                       ON CONFLICT(source_id, institution_id) DO NOTHING""",
                    (row["id"], row["source_id"]),
                )
        return {"imported": imported, "unchanged": len(rows) - imported, "errors": 0}

    def ensure_source(self, source_id: str, entry_url: str) -> None:
        entry_url = canonical_url(entry_url)
        cursor = self.db.execute(
            "INSERT INTO sources(id, entry_url) VALUES (?, ?) ON CONFLICT(id) DO NOTHING",
            (source_id, entry_url),
        )
        if not cursor.rowcount:
            existing = self.db.execute("SELECT entry_url FROM sources WHERE id = ?", (source_id,)).fetchone()
            if existing["entry_url"] != entry_url:
                raise ValueError(f"source {source_id!r} has a different entry URL")

    def sources(self) -> list[dict]:
        result = {}
        rows = self.db.execute(
            """SELECT s.id AS source_id, s.entry_url, i.id, i.kind, i.name
               FROM sources AS s
               LEFT JOIN institution_sources AS link ON link.source_id = s.id
               LEFT JOIN institutions AS i ON i.id = link.institution_id
               ORDER BY s.id, i.id"""
        )
        for row in rows:
            source_id = row["source_id"]
            if source_id not in result:
                result[source_id] = {"source_id": source_id, "entry_url": row["entry_url"], "institutions": []}
            if row["id"] is not None:
                result[source_id]["institutions"].append({key: row[key] for key in ("id", "kind", "name")})
        return list(result.values())

    def campaign(self, name: str, config: dict, timestamp: str) -> int:
        config_json = _json(config)
        with self._write():
            self.db.execute(
                """INSERT INTO campaigns(name, config_json, config_hash, status, started_at)
                   VALUES (?, ?, ?, 'running', ?) ON CONFLICT(name) DO NOTHING""",
                (name, config_json, _digest(config_json), _timestamp(timestamp)),
            )
            existing = self.db.execute("SELECT id, config_json FROM campaigns WHERE name = ?", (name,)).fetchone()
            if existing["config_json"] != config_json:
                raise ValueError(f"campaign {name!r} has a different configuration")
            return existing["id"]

    def finish_campaign(self, campaign_id: int, status: str, timestamp: str) -> None:
        cursor = self.db.execute(
            "UPDATE campaigns SET status = ?, finished_at = ? WHERE id = ?",
            (status, _timestamp(timestamp), campaign_id),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"unknown campaign ID: {campaign_id}")

    def campaign_time(self, campaign_id: int) -> str:
        row = self.db.execute(
            """SELECT MAX(stamp) FROM (
                   SELECT MAX(started_at, COALESCE(finished_at, started_at)) AS stamp
                   FROM campaigns WHERE id = :campaign
                   UNION ALL
                   SELECT MAX(started_at, COALESCE(finished_at, started_at))
                   FROM runs WHERE campaign_id = :campaign
                   UNION ALL
                   SELECT MAX(a.started_at, COALESCE(a.finished_at, a.started_at))
                   FROM attempts AS a JOIN runs AS r ON r.id = a.run_id
                   WHERE r.campaign_id = :campaign
               )""",
            {"campaign": campaign_id},
        ).fetchone()
        if row[0] is None:
            raise ValueError(f"unknown campaign ID: {campaign_id}")
        return _public_time(row[0])

    def run(self, campaign_id: int, source_id: str, timestamp: str) -> int:
        with self._write():
            self.db.execute(
                """INSERT INTO runs(campaign_id, source_id, status, started_at)
                   VALUES (?, ?, 'running', ?) ON CONFLICT(campaign_id, source_id) DO NOTHING""",
                (campaign_id, source_id, _timestamp(timestamp)),
            )
            row = self.db.execute(
                "SELECT id FROM runs WHERE campaign_id = ? AND source_id = ?", (campaign_id, source_id)
            ).fetchone()
            return row["id"]

    def run_started_at(self, run_id: int) -> str:
        row = self.db.execute("SELECT started_at FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise ValueError(f"unknown run ID: {run_id}")
        return _public_time(row["started_at"])

    def attempts(self, run_id: int) -> list[dict]:
        result = []
        rows = self.db.execute(
            """SELECT a.*, r.snapshot_hash, r.final_url, r.selected_headers_json, r.captured_at
               FROM attempts AS a LEFT JOIN responses AS r ON r.attempt_id = a.id
               WHERE a.run_id = ? ORDER BY a.id""",
            (run_id,),
        )
        for row in rows:
            attempt = dict(row)
            headers = attempt.pop("selected_headers_json")
            attempt["headers"] = json.loads(headers) if headers is not None else {}
            attempt["started_at"] = _public_time(attempt["started_at"])
            if attempt["finished_at"] is not None:
                attempt["finished_at"] = _public_time(attempt["finished_at"])
            result.append(attempt)
        return result

    def reserve(
        self, run_id: int, url: str, phase: str, started_at: str, source_limit: int, campaign_limit: int
    ) -> int | None:
        url = canonical_url(url)
        hostname = _hostname(urlsplit(url).hostname)
        started_at = _timestamp(started_at)
        with self._write():
            run = self.db.execute("SELECT campaign_id FROM runs WHERE id = ?", (run_id,)).fetchone()
            if run is None:
                raise ValueError(f"unknown run ID: {run_id}")
            cooldown = self.db.execute(
                "SELECT not_before_utc FROM host_cooldowns WHERE hostname = ?", (hostname,)
            ).fetchone()
            if cooldown is not None and cooldown["not_before_utc"] > started_at:
                return None
            source_requests = self.db.execute(
                "SELECT COUNT(*) FROM attempts WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            if source_requests >= source_limit:
                return None
            campaign_requests = self.db.execute(
                """SELECT COUNT(*) FROM attempts AS a JOIN runs AS r ON r.id = a.run_id
                   WHERE r.campaign_id = ?""",
                (run["campaign_id"],),
            ).fetchone()[0]
            if campaign_requests >= campaign_limit:
                return None
            cursor = self.db.execute(
                """INSERT INTO attempts(run_id, url, hostname, phase, state, started_at)
                   VALUES (?, ?, ?, ?, 'in_flight', ?)""",
                (run_id, url, hostname, phase, started_at),
            )
            return cursor.lastrowid

    def settle(
        self,
        attempt_id: int,
        *,
        status: int | None,
        error: str | None,
        elapsed_ms: int,
        size: int,
        finished_at: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        final_url: str | None = None,
        cooldown: tuple[str, str] | None = None,
        captured_at: str | None = None,
    ) -> None:
        selected = selected_headers(headers)
        with self._write():
            cursor = self.db.execute(
                """UPDATE attempts SET state = 'settled', http_status = ?, error = ?, elapsed_ms = ?,
                   bytes = ?, finished_at = ? WHERE id = ? AND state = 'in_flight'""",
                (status, error, elapsed_ms, size, _timestamp(finished_at), attempt_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"attempt {attempt_id} is not in flight")
            digest = None
            if body is not None and error is None and status is not None:
                if len(body) != size:
                    raise ValueError("decoded snapshot size does not match attempt bytes")
                digest, relative = write_snapshot(self.root, body)
                self.db.execute(
                    """INSERT INTO snapshots(hash, relative_path, content_type, bytes) VALUES (?, ?, ?, ?)
                       ON CONFLICT(hash) DO NOTHING""",
                    (digest, relative, selected.get("content-type"), size),
                )
            self.db.execute(
                """INSERT INTO responses(attempt_id, snapshot_hash, final_url, selected_headers_json, captured_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (attempt_id, digest, final_url, _json(selected), captured_at),
            )
            if cooldown is not None:
                hostname, not_before = cooldown
                self.db.execute(
                    """INSERT INTO host_cooldowns(hostname, not_before_utc) VALUES (?, ?)
                       ON CONFLICT(hostname) DO UPDATE SET not_before_utc = excluded.not_before_utc
                       WHERE excluded.not_before_utc > host_cooldowns.not_before_utc""",
                    (_hostname(hostname), _timestamp(not_before)),
                )

    def body(self, attempt_id: int) -> bytes | None:
        row = self.db.execute(
            """SELECT s.relative_path FROM responses AS r JOIN snapshots AS s ON s.hash = r.snapshot_hash
               WHERE r.attempt_id = ?""",
            (attempt_id,),
        ).fetchone()
        return (self.root / row["relative_path"]).read_bytes() if row is not None else None

    def cooldown(self, hostname: str) -> str | None:
        row = self.db.execute(
            "SELECT not_before_utc FROM host_cooldowns WHERE hostname = ?", (_hostname(hostname),)
        ).fetchone()
        return _public_time(row["not_before_utc"]) if row is not None else None

    def last_start(self, hostname: str, at_or_before: str | None = None) -> str | None:
        row = self.db.execute(
            """SELECT started_at FROM attempts WHERE hostname = ?
               AND started_at <= COALESCE(?, '9999-12-31T23:59:59.999999Z')
               ORDER BY started_at DESC LIMIT 1""",
            (_hostname(hostname), _timestamp(at_or_before) if at_or_before is not None else None),
        ).fetchone()
        return _public_time(row["started_at"]) if row is not None else None

    def frontier(self, run_id: int, items: list[dict]) -> None:
        with self._write():
            self.db.executemany(
                """INSERT INTO frontier(run_id, url, kind, discovery_parent, state, family_key, reason)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(run_id, url, kind) DO UPDATE SET discovery_parent = excluded.discovery_parent,
                   state = excluded.state, family_key = excluded.family_key, reason = excluded.reason""",
                ((run_id, item["url"], item["kind"], item["discovery_parent"], item["state"], item["family_key"],
                  item.get("reason")) for item in items),
            )

    def freeze_samples(self, run_id: int, samples: list[dict], timestamp: str) -> list[dict]:
        with self._write():
            cursor = self.db.execute(
                "UPDATE runs SET sample_frozen_at = ? WHERE id = ? AND sample_frozen_at IS NULL",
                (_timestamp(timestamp), run_id),
            )
            if cursor.rowcount:
                self.db.executemany(
                    "INSERT INTO samples(run_id, url, family_key, sample_order) VALUES (?, ?, ?, ?)",
                    ((run_id, sample["url"], sample["family_key"], index) for index, sample in enumerate(samples)),
                )
            return [dict(row) for row in self.db.execute(
                "SELECT url, family_key FROM samples WHERE run_id = ? ORDER BY sample_order", (run_id,)
            )]

    def finish(self, run_id: int, status: str, reason: str | None, timestamp: str, result: dict) -> None:
        result_json = _json(result)
        timestamp = _timestamp(timestamp)
        with self._write():
            cursor = self.db.execute(
                "UPDATE runs SET status = ?, stop_reason = ?, finished_at = ? WHERE id = ?",
                (status, reason, timestamp, run_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(f"unknown run ID: {run_id}")
            prior = self._latest_strategy(run_id)
            if prior is None or prior["result_json"] != result_json:
                version = 1 if prior is None else prior["version"] + 1
                self.db.execute(
                    "INSERT INTO strategies(run_id, version, recorded_at, result_json) VALUES (?, ?, ?, ?)",
                    (run_id, version, timestamp, result_json),
                )

    def _latest_strategy(self, run_id: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT version, result_json FROM strategies WHERE run_id = ? ORDER BY version DESC LIMIT 1",
            (run_id,),
        ).fetchone()

    def strategy(self, run_id: int) -> dict | None:
        row = self._latest_strategy(run_id)
        return json.loads(row["result_json"]) if row is not None else None

    def report(self, campaign_name: str) -> list[dict]:
        campaign = self.db.execute("SELECT id FROM campaigns WHERE name = ?", (campaign_name,)).fetchone()
        if campaign is None:
            raise ValueError(f"unknown campaign: {campaign_name!r}")
        return [json.loads(row["result_json"]) for row in self.db.execute(
            """SELECT s.result_json FROM runs AS r JOIN strategies AS s ON s.run_id = r.id
               WHERE r.campaign_id = ? AND s.version = (
                   SELECT MAX(version) FROM strategies WHERE run_id = r.id
               ) ORDER BY r.source_id""",
            (campaign["id"],),
        )]

    def save_classification(self, attempt_id: int, input_hash: str, classifier_version: str, result: dict) -> None:
        cursor = self.db.execute(
            """INSERT INTO classifications(snapshot_hash, input_hash, classifier_version, result_json)
               SELECT snapshot_hash, ?, ?, ? FROM responses WHERE attempt_id = ? AND snapshot_hash IS NOT NULL
               ON CONFLICT(snapshot_hash, input_hash, classifier_version) DO NOTHING""",
            (input_hash, classifier_version, _json(result), attempt_id),
        )
        if not cursor.rowcount and self.classification(attempt_id, input_hash, classifier_version) is None:
            raise ValueError(f"attempt {attempt_id} has no persisted snapshot")

    def classification(self, attempt_id: int, input_hash: str, classifier_version: str) -> dict | None:
        row = self.db.execute(
            """SELECT c.result_json FROM responses AS r
               JOIN classifications AS c ON c.snapshot_hash = r.snapshot_hash
               WHERE r.attempt_id = ? AND c.input_hash = ? AND c.classifier_version = ?""",
            (attempt_id, input_hash, classifier_version),
        ).fetchone()
        return json.loads(row["result_json"]) if row is not None else None

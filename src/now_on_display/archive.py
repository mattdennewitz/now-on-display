"""A replay manifest is a request index, not a source of inferred responses."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer, model_validator

from .urls import canonical_url

START = "2000-01-01T00:00:00+00:00"
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
SINGLE_VALUE_HEADERS = frozenset({
    "location", "content-type", "content-encoding", "etag", "last-modified", "retry-after", "date",
})
MULTI_VALUE_HEADERS = frozenset({
    "link", "vary", "cache-control", "x-robots-tag", "content-language",
    "server", "x-powered-by", "x-generator",
})
SAFE_HEADERS = SINGLE_VALUE_HEADERS | MULTI_VALUE_HEADERS


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Institution(Record):
    id: Digest
    kind: Literal["museum", "gallery"]
    name: str = Field(min_length=1)
    split: Literal["development", "holdout"]


class Source(Record):
    source_id: Digest
    entry_url: str
    institutions: list[Institution] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_identity(self):
        if canonical_url(self.entry_url) != self.entry_url:
            raise ValueError("entry URL must be canonical")
        if hashlib.sha256(self.entry_url.encode()).hexdigest() != self.source_id:
            raise ValueError("source_id must hash its canonical entry URL")
        if len({row.split for row in self.institutions}) != 1:
            raise ValueError("a source cannot straddle development and holdout")
        if len({row.id for row in self.institutions}) != len(self.institutions):
            raise ValueError("duplicate institution on a source")
        return self


class Capture(Record):
    url: str
    captured_at: str
    status: int | None = Field(ge=100, le=599)
    error: str | None = None
    headers: dict[str, str]
    sha256: Digest | None
    body_path: str | None
    bytes: int = Field(ge=0)
    provenance: str | dict = Field(min_length=1)
    elapsed_ms: int = Field(default=0, ge=0)
    decoded_bytes_read: int | None = Field(default=None, ge=0)
    truncated: bool = False

    @model_serializer(mode="wrap")
    def _serialize(self, handler):
        data = handler(self)
        if not self.truncated:
            data.pop("truncated", None)
        return data

    @field_validator("headers")
    @classmethod
    def safe_headers(cls, value):
        result = {}
        for key, text in value.items():
            key = key.lower()
            if key not in SAFE_HEADERS or key in result or any(c in text for c in "\r\n\0"):
                raise ValueError("capture includes unsafe or duplicated response headers")
            result[key] = text
        return result

    @model_validator(mode="after")
    def validate_capture(self):
        if canonical_url(self.url) != self.url:
            raise ValueError("capture request URL must be canonical")
        observed = datetime.fromisoformat(self.captured_at)
        if observed.utcoffset() != timedelta(0):
            raise ValueError("capture time must be UTC")
        self.captured_at = observed.astimezone(timezone.utc).isoformat()
        if self.status is None and not self.error:
            raise ValueError("a transport failure needs a recorded error")
        if bool(self.body_path) != bool(self.sha256) or (self.bytes and not self.sha256):
            raise ValueError("capture body needs a path, hash and byte count")
        if self.decoded_bytes_read is not None and self.decoded_bytes_read < self.bytes:
            raise ValueError("read-byte accounting cannot be smaller than the retained body")
        if self.status is not None and 200 <= self.status < 300 and self.status != 204:
            if not self.error and not self.body_path:
                raise ValueError("a complete successful capture needs a verified body")
        return self


class Manifest(Record):
    schema_version: Literal[1]
    sources: list[Source] = Field(min_length=1)
    responses: list[Capture]
    study: dict

    @model_validator(mode="after")
    def validate_index(self):
        if type(self.study.get("adequate")) is not bool:
            raise ValueError("study.adequate must be a boolean")
        if not isinstance(self.study.get("gaps", []), list):
            raise ValueError("study.gaps must be a list")
        if len({row.source_id for row in self.sources}) != len(self.sources):
            raise ValueError("duplicate source ID")
        hosts, identities = {}, {}
        for source in self.sources:
            host = urlsplit(source.entry_url).hostname
            split = source.institutions[0].split
            if hosts.setdefault(host, split) != split:
                raise ValueError("sources sharing a hostname cannot straddle development and holdout")
            for institution in source.institutions:
                if identities.setdefault(institution.id, institution) != institution:
                    raise ValueError("inconsistent metadata for the same institution ID")
        if len({row.url for row in self.responses}) != len(self.responses):
            raise ValueError("ambiguous duplicate capture request URL")
        return self


@dataclass(frozen=True, slots=True)
class ArchivedResponse:
    capture: Capture
    path: Path | None = field(repr=False)

    @property
    def status(self):
        return self.capture.status

    @property
    def error(self):
        return self.capture.error

    @property
    def headers(self):
        return self.capture.headers

    @property
    def captured_at(self):
        return self.capture.captured_at

    @property
    def elapsed_ms(self):
        return self.capture.elapsed_ms

    @property
    def bytes(self):
        return self.capture.bytes

    @property
    def decoded_bytes_read(self):
        return self.capture.decoded_bytes_read if self.capture.decoded_bytes_read is not None else self.bytes

    @property
    def truncated(self):
        return self.capture.truncated

    def read_body(self, limit: int) -> bytes:
        if self.bytes > limit:
            raise ValueError("archive body exceeds decoded byte limit")
        if self.path is None:
            return b""
        with self.path.open("rb") as stream:
            decoded = stream.read(self.bytes + 1)
        if len(decoded) != self.bytes or hashlib.sha256(decoded).hexdigest() != self.capture.sha256:
            raise ValueError(f"capture body does not match manifest for {self.capture.url}")
        return decoded


class Archive:
    START = START

    def __init__(self, corpus: Path):
        self.path = (corpus / "manifest.json" if corpus.is_dir() else corpus).resolve()
        raw = self.path.read_bytes()
        self.digest = hashlib.sha256(raw).hexdigest()
        manifest = Manifest.model_validate(json.loads(raw))
        root = self.path.parent
        self.sources = [row.model_dump() for row in manifest.sources]
        self.study = manifest.study
        self._responses = {}
        for row in manifest.responses:
            path = None
            if row.body_path is not None:
                relative = Path(row.body_path)
                if relative.is_absolute():
                    raise ValueError("capture body path must be within the corpus")
                path = (root / relative).resolve()
                if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size != row.bytes:
                    raise ValueError(f"capture body is missing, outside the corpus or has the wrong size: {row.url}")
            self._responses[row.url] = ArchivedResponse(row, path)

    @property
    def response_count(self):
        return len(self._responses)

    def get(self, url: str) -> ArchivedResponse | None:
        return self._responses.get(url)

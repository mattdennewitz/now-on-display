"""Strict configuration for the offline direct-only probe."""

from pathlib import Path
import re
import tomllib

from pydantic import (
    BaseModel, ConfigDict, PositiveInt, SerializerFunctionWrapHandler, field_validator, model_serializer, model_validator,
)

from .urls import canonical_url

_CONTACT_URL = re.compile(r"\bhttps?://[^\s()<>]+", re.IGNORECASE)
_CONTACT_EMAIL = re.compile(
    r"(?<![\w.@])[-\w.!#$%&'*+/=?^`{|}~]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+\b",
    re.IGNORECASE | re.ASCII,
)


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    user_agent: str
    campaign_request_limit: PositiveInt
    source_request_limit: PositiveInt = 40
    source_byte_limit: PositiveInt = 20 * 1024**2
    response_byte_limit: PositiveInt = 2 * 1024**2
    sitemap_limit: PositiveInt = 8
    url_limit: PositiveInt = 10_000
    family_limit: PositiveInt = 12
    samples_per_family: PositiveInt = 3
    cross_origin_limit: PositiveInt = 2
    deadline_seconds: PositiveInt = 600
    sample_reserve: PositiveInt = 12
    prioritize_current_exhibitions: bool = False
    allow_entry_permanent_redirect: bool = False
    truncate_oversized_sitemaps: bool = False

    @model_serializer(mode="wrap")
    def _serialize(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        # Keep pre-opt-in capture ledgers and replay fingerprints byte-compatible.
        for key in (
            "prioritize_current_exhibitions",
            "allow_entry_permanent_redirect",
            "truncate_oversized_sitemaps",
        ):
            if not getattr(self, key):
                data.pop(key, None)
        return data

    @field_validator("user_agent")
    @classmethod
    def require_contact(cls, value: str) -> str:
        if any(not 32 <= ord(char) <= 126 for char in value):
            raise ValueError("user_agent must be a single printable ASCII header value")
        if _CONTACT_EMAIL.search(value):
            return value
        for match in _CONTACT_URL.finditer(value):
            try:
                canonical_url(match.group())
            except ValueError:
                continue
            return value
        raise ValueError("user_agent must include a contact HTTP(S) URL or email address")

    @model_validator(mode="after")
    def validate_caps(self) -> "Config":
        if self.source_request_limit - self.sample_reserve < 2:
            raise ValueError("source_request_limit must leave at least two inventory requests outside sample_reserve")
        if self.response_byte_limit > self.source_byte_limit:
            raise ValueError("response_byte_limit cannot exceed source_byte_limit")
        return self

    @classmethod
    def load(cls, path: Path) -> "Config":
        with Path(path).open("rb") as stream:
            return cls.model_validate(tomllib.load(stream))

"""Persisted, snapshot-local classification contracts."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field

PageType = Literal[
    "collection_index", "object_detail", "exhibition_index", "exhibition_detail",
    "visit_location", "other", "unknown",
]
EvidenceField = Literal[
    "explicit_display_status", "physical_location", "exhibition_dates",
    "identified_artworks", "stable_object_identifiers", "pagination_or_object_links",
]
AssertionType = Literal["on_view", "not_on_view", "exhibition", "online_only", "contradictory"]
SubjectType = Literal["artwork", "exhibition"]


class Evidence(BaseModel):
    field: EvidenceField
    quote: str
    location: str
    subject: str | None = None


class Claim(BaseModel):
    subject: str
    subject_type: SubjectType
    assertion_type: AssertionType
    venue: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    quote: str
    location: str
    institution: str | None = None
    physical: bool
    conflicting_assertion: AssertionType | None = None


class Classification(BaseModel):
    schema_version: Literal[1] = 1
    page_type: PageType = "unknown"
    method: Literal["adapter", "heuristic"] = "heuristic"
    adapter: str
    adapter_version: str
    evidence: list[Evidence] = Field(default_factory=list)
    evidence_fields: list[EvidenceField] = Field(default_factory=list)
    linked_candidate_urls: list[str] = Field(default_factory=list)
    claims: list[Claim] = Field(default_factory=list)

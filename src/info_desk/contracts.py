"""Validated public requests and typed MCP results."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from info_desk.domain import ErrorView, EventView, Feed, ItemView, WarningView


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchRequest(StrictModel):
    item_id: int | None = Field(default=None, gt=0)
    keyword: str | None = Field(default=None, min_length=1, max_length=200)
    category: str | None = Field(default=None, min_length=1, max_length=64)
    triage_status: Literal["inbox", "saved", "ignored"] | None = None
    is_watched: bool | None = None
    code_status: Literal["unknown", "not_detected", "detected"] | None = None
    source_type: str | None = Field(
        default=None, min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$"
    )
    published_from: datetime | None = None
    published_before: datetime | None = None
    first_seen_after: datetime | None = None
    updated_after: datetime | None = None
    limit: int = Field(default=20, ge=1, le=100)
    cursor: str | None = None

    @field_validator(
        "published_from",
        "published_before",
        "first_seen_after",
        "updated_after",
    )
    @classmethod
    def require_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.utcoffset() is None:
            raise ValueError("timestamps must include a timezone offset")
        return value

    @field_validator("keyword", "category")
    @classmethod
    def reject_blank_text(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("text filters cannot be blank")
        return value

    @model_validator(mode="after")
    def validate_query(self) -> SearchRequest:
        if self.item_id is not None and any(
            value is not None
            for value in (
                self.keyword,
                self.category,
                self.triage_status,
                self.is_watched,
                self.code_status,
                self.source_type,
                self.published_from,
                self.published_before,
                self.first_seen_after,
                self.updated_after,
                self.cursor,
            )
        ):
            raise ValueError("item_id must be used as an exact query")
        if (
            self.published_from
            and self.published_before
            and self.published_from >= self.published_before
        ):
            raise ValueError("published_from must be earlier than published_before")
        return self


class EventsRequest(StrictModel):
    after_id: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=100)
    event_types: list[
        Literal["discovered", "source_attached", "content_changed", "code_detected"]
    ] | None = None
    include_ignored: bool = False
    only_watched: bool = False


class StatusRequest(StrictModel):
    feeds: list[Feed] | None = None

    @field_validator("feeds")
    @classmethod
    def validate_feeds(cls, value: list[Feed] | None) -> list[Feed] | None:
        if value is not None and (
            not value or len(value) != len(set(value))
            or any(not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", feed) for feed in value)
        ):
            raise ValueError("feeds must contain unique values")
        return value


class InspectRequest(StrictModel):
    target: str = Field(min_length=1, max_length=2048)


class SaveRequest(StrictModel):
    item_id: int | None = Field(default=None, gt=0)
    source: dict[str, str] | None = None
    expected_revision: int | None = Field(default=None, ge=0)
    triage_status: Literal["inbox", "saved", "ignored"] | None = None
    category: str | None = Field(default=None, max_length=64)
    is_watched: bool | None = None
    notes: str | None = Field(default=None, max_length=4000)

    @field_validator("category")
    @classmethod
    def validate_category(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("category cannot be blank")
        return value

    @model_validator(mode="after")
    def validate_save(self) -> SaveRequest:
        if (self.item_id is None) == (self.source is None):
            raise ValueError("provide exactly one of item_id or source")
        if self.item_id is not None and self.expected_revision is None:
            raise ValueError("expected_revision is required when updating an item")
        if self.source is not None and self.expected_revision is not None:
            raise ValueError("expected_revision is not valid when importing a source")
        if self.item_id is not None and all(
            value is None
            for value in (
                self.triage_status,
                self.category,
                self.is_watched,
                self.notes,
            )
        ):
            raise ValueError("at least one item field must be provided")
        if self.source is not None and set(self.source) != {"target"}:
            raise ValueError("source must contain only the target field")
        return self


class FetchRequest(StrictModel):
    days: int = Field(default=2, ge=1, le=14)
    feeds: list[Feed] | None = None
    topics: list[str] | None = None
    limit: int = Field(default=30, ge=1, le=100)
    arxiv_submission_categories: list[str] | None = Field(default=None, min_length=1, max_length=3)

    @model_validator(mode="after")
    def validate_topics(self) -> FetchRequest:
        if self.feeds is not None and (not self.feeds or len(set(self.feeds)) != len(self.feeds)):
            raise ValueError("feeds must contain unique values")
        if self.topics is not None:
            if not 1 <= len(self.topics) <= 10:
                raise ValueError("topics must contain 1 to 10 values")
            if any(not topic.strip() or len(topic) > 100 for topic in self.topics):
                raise ValueError("each topic must contain 1 to 100 non-space characters")
        if self.arxiv_submission_categories is not None:
            cats = self.arxiv_submission_categories
            if len(set(cats)) != len(cats) or any(
                not re.fullmatch(r"[a-z][a-z-]{0,19}(?:\.[A-Z]{2})?", cat) for cat in cats
            ):
                raise ValueError("arxiv_submission_categories must be unique category codes")
            if self.feeds != ["arxiv"]:
                raise ValueError("arxiv_submission_categories requires feeds=['arxiv']")
        return self


class SearchData(BaseModel):
    items: list[ItemView]
    next_cursor: str | None = None


class SearchResponse(BaseModel):
    ok: bool
    data: SearchData | None = None
    error: ErrorView | None = None
    warnings: list[WarningView] = Field(default_factory=list)


class EventsData(BaseModel):
    events: list[EventView]
    next_after_id: int
    has_more: bool


class EventsResponse(BaseModel):
    ok: bool
    data: EventsData | None = None
    error: ErrorView | None = None
    warnings: list[WarningView] = Field(default_factory=list)


class SyncJobStatus(BaseModel):
    job_key: str
    feed: Feed
    query: dict[str, object]
    coverage_from: datetime | None = None
    completed_until: datetime | None = None
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    last_status: Literal["never", "running", "success", "partial", "failed", "skipped"]
    last_error_code: str | None = None
    pending_segments: int = 0


class WatchRefreshStatus(BaseModel):
    last_attempt_at: datetime | None = None
    last_status: Literal["never", "running", "success", "partial", "failed", "skipped"]
    checked: int | None = None
    failed: int | None = None
    skipped: int = 0
    pending_due: bool
    due_count: int = 0
    watched_sources: int = 0
    failed_sources: int = 0
    next_due_at: datetime | None = None


class StatusData(BaseModel):
    jobs: list[SyncJobStatus]
    watch_refresh: WatchRefreshStatus


class StatusResponse(BaseModel):
    ok: bool
    data: StatusData | None = None
    error: ErrorView | None = None
    warnings: list[WarningView] = Field(default_factory=list)


class InspectSource(BaseModel):
    source_type: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    source_uid: str
    external_id: str
    url: str
    published_at: datetime | None = None
    source_updated_at: datetime | None = None


class ExtractedLink(BaseModel):
    url: str
    relation_type: str
    evidence_level: Literal["strong", "supporting", "weak"]
    evidence_origin: str | None = None
    evidence_excerpt: str | None = None


class ContentExcerpt(BaseModel):
    text: str = Field(max_length=4000)
    source_url: str
    truncated: bool
    trust: Literal["untrusted_external"]


class InspectData(BaseModel):
    source: InspectSource
    title: str
    summary: str
    checked_at: datetime
    code_status: Literal["unknown", "not_detected", "detected"]
    signals: list[str]
    root_files: list[str]
    checked_depth: int
    extracted_links: list[ExtractedLink]
    content_excerpt: ContentExcerpt | None = None
    limitations: list[str]


class InspectResponse(BaseModel):
    ok: bool
    data: InspectData | None = None
    error: ErrorView | None = None
    warnings: list[WarningView] = Field(default_factory=list)


class SaveData(BaseModel):
    item_id: int
    revision: int
    triage_status: Literal["inbox", "saved", "ignored"]
    action: Literal["created", "updated", "unchanged"]


class SaveResponse(BaseModel):
    ok: bool
    data: SaveData | None = None
    error: ErrorView | None = None
    warnings: list[WarningView] = Field(default_factory=list)


class FetchJob(BaseModel):
    job_key: str
    feed: Feed
    window_start: datetime
    window_end: datetime
    completed_until: datetime | None = None
    status: Literal["success", "partial", "failed", "skipped"]
    error_code: str | None = None
    retry_after_seconds: float | None = None
    query: dict[str, object] | None = None
    stats: dict[str, int]


class FetchStats(BaseModel):
    fetched: int
    new_items: int
    new_sources: int
    new_events: int
    conflicts: int


class FetchData(BaseModel):
    run_id: int
    started_at: datetime
    finished_at: datetime
    status: Literal["success", "partial", "failed", "skipped"]
    jobs: list[FetchJob]
    stats: FetchStats
    events_preview: list[EventView]
    events_preview_truncated: bool


class FetchResponse(BaseModel):
    ok: bool
    data: FetchData | None = None
    error: ErrorView | None = None
    warnings: list[WarningView] = Field(default_factory=list)

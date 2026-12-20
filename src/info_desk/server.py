"""MCP stdio adapter for the application service."""

from __future__ import annotations

import inspect
import logging
from datetime import datetime
from typing import Annotated, Any, Literal, TypeVar

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field
from pydantic import ValidationError as PydanticValidationError

from info_desk.contracts import (
    EventsRequest,
    EventsResponse,
    FetchRequest,
    FetchResponse,
    InspectRequest,
    InspectResponse,
    SaveRequest,
    SaveResponse,
    SearchRequest,
    SearchResponse,
    StatusRequest,
    StatusResponse,
)
from info_desk.domain import ToolResponse
from info_desk.exceptions import InfoDeskError
from info_desk.integrations.aihot import AIHOT_ENDPOINT, AIHOTClient, register_aihot_tools

logger = logging.getLogger(__name__)
ResponseModel = TypeVar("ResponseModel", bound=BaseModel)

LOCAL_READ_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
EXTERNAL_READ_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)
LOCAL_WRITE_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)
LOCAL_WRITE_EXTERNAL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)


def create_server(
    service: Any,
    *,
    profile: str = "standard",
    aihot_enabled: bool = False,
    aihot_client_factory: Any = None,
    workbench_enabled: bool = False,
) -> MCPServer:
    if profile not in {"read-only", "standard"}:
        raise ValueError("profile must be 'read-only' or 'standard'")

    server = MCPServer("information-desk", version="0.1.0")

    async def response_for(
        response_type: type[ResponseModel],
        operation: Any,
    ) -> ResponseModel:
        try:
            value = operation()
            if inspect.isawaitable(value):
                value = await value
            value = dict(value) if isinstance(value, dict) else value
            warnings = value.pop("warnings", []) if isinstance(value, dict) else []
        except InfoDeskError as error:
            details = {
                "code": error.code,
                "message": error.message,
                "retryable": error.retryable,
                "retry_after_seconds": error.retry_after_seconds,
                "details": error.details,
            }
            return response_type.model_validate({"ok": False, "error": details, "warnings": []})
        except PydanticValidationError:
            return response_type.model_validate(
                {
                    "ok": False,
                    "error": {
                        "code": "INVALID_ARGUMENT",
                        "message": "Request parameters did not satisfy the tool schema.",
                        "retryable": False,
                        "details": {},
                    },
                    "warnings": [],
                }
            )
        except Exception:
            logger.exception("Unhandled MCP tool failure")
            return response_type.model_validate(
                {
                    "ok": False,
                    "error": {
                        "code": "INTERNAL_ERROR",
                        "message": "The service could not complete this request.",
                        "retryable": False,
                        "details": {},
                    },
                    "warnings": [],
                }
            )
        try:
            return response_type.model_validate(
                {"ok": True, "data": value, "warnings": warnings}
            )
        except PydanticValidationError:
            logger.exception("MCP service result did not satisfy its output schema")
            return response_type.model_validate(
                {
                    "ok": False,
                    "error": {
                        "code": "INTERNAL_ERROR",
                        "message": "The service returned data outside the tool output schema.",
                        "retryable": False,
                        "details": {},
                    },
                    "warnings": [],
                }
            )

    @server.tool(annotations=LOCAL_READ_ANNOTATIONS)
    async def search_items(
        item_id: Annotated[int, Field(gt=0)] | None = None,
        keyword: Annotated[str, Field(min_length=1, max_length=200)] | None = None,
        category: Annotated[str, Field(min_length=1, max_length=64)] | None = None,
        triage_status: Literal["inbox", "saved", "ignored"] | None = None,
        is_watched: bool | None = None,
        code_status: Literal["unknown", "not_detected", "detected"] | None = None,
        source_type: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")] | None = None,
        published_from: datetime | None = None,
        published_before: datetime | None = None,
        first_seen_after: datetime | None = None,
        updated_after: datetime | None = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        cursor: Annotated[str, Field(max_length=512)] | None = None,
    ) -> SearchResponse:
        """Search the local research catalogue. This tool does not contact source websites."""
        return await response_for(
            SearchResponse,
            lambda: service.search_items(
                SearchRequest(
                    item_id=item_id,
                    keyword=keyword,
                    category=category,
                    triage_status=triage_status,
                    is_watched=is_watched,
                    code_status=code_status,
                    source_type=source_type,
                    published_from=published_from,
                    published_before=published_before,
                    first_seen_after=first_seen_after,
                    updated_after=updated_after,
                    limit=limit,
                    cursor=cursor,
                )
            ),
        )

    @server.tool(annotations=LOCAL_READ_ANNOTATIONS)
    async def list_events(
        after_id: Annotated[int, Field(ge=0)] = 0,
        limit: Annotated[int, Field(ge=1, le=100)] = 50,
        event_types: list[
            Literal["discovered", "source_attached", "content_changed", "code_detected"]
        ] | None = None,
        include_ignored: bool = False,
        only_watched: bool = False,
    ) -> EventsResponse:
        """Read durable changes in ascending event ID order."""
        return await response_for(
            EventsResponse,
            lambda: service.list_events(
                EventsRequest(
                    after_id=after_id,
                    limit=limit,
                    event_types=event_types,
                    include_ignored=include_ignored,
                    only_watched=only_watched,
                )
            ),
        )

    @server.tool(annotations=LOCAL_READ_ANNOTATIONS)
    async def get_sync_status(
        feeds: list[Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")]] | None = None,
    ) -> StatusResponse:
        """Read local synchronization coverage and recent run status."""
        return await response_for(
            StatusResponse, lambda: service.get_sync_status(StatusRequest(feeds=feeds))
        )

    if profile == "standard":

        @server.tool(annotations=EXTERNAL_READ_ANNOTATIONS)
        async def inspect_source(
            target: Annotated[str, Field(min_length=1, max_length=2048)]
        ) -> InspectResponse:
            """Inspect a supported raw arXiv ID or official arXiv, HF, or GitHub HTTPS URL."""
            return await response_for(
                InspectResponse,
                lambda: service.inspect_source(InspectRequest(target=target)),
            )

        @server.tool(annotations=LOCAL_WRITE_EXTERNAL_ANNOTATIONS)
        async def save_item(
            item_id: Annotated[int, Field(gt=0)] | None = None,
            source: dict[str, str] | None = None,
            expected_revision: Annotated[int, Field(ge=0)] | None = None,
            triage_status: Literal["inbox", "saved", "ignored"] | None = None,
            category: Annotated[str, Field(max_length=64)] | None = None,
            is_watched: bool | None = None,
            notes: Annotated[str, Field(max_length=4000)] | None = None,
        ) -> SaveResponse:
            """Save, ignore, follow, or annotate an item, or import a verified source."""
            return await response_for(
                SaveResponse,
                lambda: service.save_item(
                    SaveRequest(
                        item_id=item_id,
                        source=source,
                        expected_revision=expected_revision,
                        triage_status=triage_status,
                        category=category,
                        is_watched=is_watched,
                        notes=notes,
                    )
                ),
            )

        @server.tool(annotations=LOCAL_WRITE_EXTERNAL_ANNOTATIONS)
        async def fetch_updates(
            days: Annotated[int, Field(ge=1, le=14)] = 2,
            feeds: list[Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")]] | None = None,
            topics: list[Annotated[str, Field(min_length=1, max_length=100)]] | None = None,
            limit: Annotated[int, Field(ge=1, le=100)] = 30,
            arxiv_submission_categories: Annotated[
                list[str], Field(min_length=1, max_length=3)
            ] | None = None,
        ) -> FetchResponse:
            """Sync bounded source records locally.

            With feeds=["arxiv"], arxiv_submission_categories (e.g. ["cs.RO"])
            scans first submissions by category/date without a topic keyword filter.
            It does not measure arXiv announcement dates or discover revisions of older papers.
            """
            return await response_for(
                FetchResponse,
                lambda: service.fetch_updates(
                    FetchRequest(
                        days=days, feeds=feeds, topics=topics, limit=limit,
                        arxiv_submission_categories=arxiv_submission_categories,
                    )
                ),
            )

        if aihot_enabled:
            settings = getattr(service, "settings", None)
            timeout_sec = getattr(settings, "aihot_timeout_sec", 25)
            endpoint = getattr(settings, "aihot_endpoint", AIHOT_ENDPOINT)
            register_aihot_tools(
                server,
                aihot_client_factory
                or (lambda: AIHOTClient(endpoint=endpoint, timeout_sec=timeout_sec)),
            )

        if workbench_enabled:

            def _require_workbench() -> Any:
                workbench = getattr(service, "workbench", None)
                if workbench is None:
                    raise InfoDeskError(
                        "INTEGRATION_DISABLED",
                        "Workbench service is not configured on this server.",
                    )
                return workbench

            @server.tool(annotations=LOCAL_READ_ANNOTATIONS)
            async def workbench_get_profile() -> ToolResponse:
                """Return local profile.md tracks, current context, and review lens questions."""
                return await response_for(
                    ToolResponse,
                    lambda: _require_workbench().get_profile(),
                )

            @server.tool(annotations=LOCAL_READ_ANNOTATIONS)
            async def workbench_get_radar_candidates(
                days: Annotated[int, Field(ge=1, le=90)] = 3,
                focus: Annotated[str, Field(min_length=1, max_length=200)] | None = None,
                limit: Annotated[int, Field(ge=1, le=50)] = 10,
            ) -> ToolResponse:
                """Return ranked story clusters and quota-balanced top items using local profile.md."""
                return await response_for(
                    ToolResponse,
                    lambda: _require_workbench().get_radar_candidates(
                        days=days,
                        focus=focus,
                        limit=limit,
                    ),
                )

            @server.tool(annotations=LOCAL_WRITE_EXTERNAL_ANNOTATIONS)
            async def workbench_deep_fetch(
                item_ids: Annotated[list[Annotated[int, Field(gt=0)]], Field(min_length=1, max_length=15)] | None = None,
                days: Annotated[int, Field(ge=1, le=90)] = 7,
                top_n: Annotated[int, Field(ge=1, le=15)] = 5,
                force: bool = False,
            ) -> ToolResponse:
                """Fetch first-party full text, GitHub README/tree, or article body for top items."""
                return await response_for(
                    ToolResponse,
                    lambda: _require_workbench().deep_fetch(
                        item_ids=item_ids,
                        days=days,
                        top_n=top_n,
                        force=force,
                    ),
                )

            @server.tool(annotations=LOCAL_READ_ANNOTATIONS)
            async def workbench_get_story_dossier(
                cluster_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None,
                item_id: Annotated[int, Field(gt=0)] | None = None,
                days: Annotated[int, Field(ge=1, le=90)] = 7,
            ) -> ToolResponse:
                """Build a multi-perspective StoryDossier for a cluster or item."""
                return await response_for(
                    ToolResponse,
                    lambda: _require_workbench().get_story_dossier(
                        cluster_id=cluster_id,
                        item_id=item_id,
                        days=days,
                    ),
                )

            @server.tool(annotations=LOCAL_READ_ANNOTATIONS)
            async def workbench_get_artifact_outline(
                source_id: Annotated[int, Field(gt=0)],
            ) -> ToolResponse:
                """Return the compact chapter outline for a persisted source artifact."""
                return await response_for(
                    ToolResponse,
                    lambda: _require_workbench().get_artifact_outline(source_id),
                )

            @server.tool(annotations=LOCAL_READ_ANNOTATIONS)
            async def workbench_query_artifact_chunks(
                source_id: Annotated[int, Field(gt=0)],
                query: Annotated[str, Field(min_length=1, max_length=200)] | None = None,
                start_sec: Annotated[float, Field(ge=0)] | None = None,
                end_sec: Annotated[float, Field(ge=0)] | None = None,
                limit: Annotated[int, Field(ge=1, le=20)] = 5,
            ) -> ToolResponse:
                """Retrieve bounded artifact chunks with clickable ?t= timestamp deep links."""
                return await response_for(
                    ToolResponse,
                    lambda: _require_workbench().query_artifact_chunks(
                        source_id,
                        query=query,
                        start_sec=start_sec,
                        end_sec=end_sec,
                        limit=limit,
                    ),
                )

            @server.tool(annotations=LOCAL_WRITE_ANNOTATIONS)
            async def workbench_save_briefing(
                period: Literal["daily", "weekly", "topic"],
                title: Annotated[str, Field(min_length=1, max_length=300)],
                content_md: Annotated[str, Field(min_length=1, max_length=100_000)],
                window_start: Annotated[str, Field(max_length=64)] | None = None,
                window_end: Annotated[str, Field(max_length=64)] | None = None,
                item_decisions: dict[str, str] | None = None,
                export_obsidian: bool = False,
            ) -> ToolResponse:
                """Save a briefing, record item decisions, and optionally export Obsidian Markdown."""
                return await response_for(
                    ToolResponse,
                    lambda: _require_workbench().save_briefing(
                        period=period,
                        title=title,
                        content_md=content_md,
                        window_start=window_start,
                        window_end=window_end,
                        item_decisions=item_decisions,
                        export_obsidian=export_obsidian,
                    ),
                )

            @server.tool(annotations=LOCAL_WRITE_ANNOTATIONS)
            async def workbench_record_feedback(
                item_id: Annotated[int, Field(gt=0)],
                signal: Literal["boost", "mute", "learn", "test", "watch", "skip"],
                reason: Annotated[str, Field(max_length=500)] = "",
            ) -> ToolResponse:
                """Record curation feedback for an item to refine future radar ranking."""
                return await response_for(
                    ToolResponse,
                    lambda: _require_workbench().record_feedback(
                        item_id=item_id,
                        signal=signal,
                        reason=reason,
                    ),
                )

            @server.tool(annotations=LOCAL_WRITE_EXTERNAL_ANNOTATIONS)
            async def workbench_sync_subscriptions(
                days: Annotated[int, Field(ge=1, le=30)] = 2,
                kinds: list[Literal["rss", "podcast", "youtube", "bilibili"]] | None = None,
                limit_per_feed: Annotated[int, Field(ge=1, le=100)] = 20,
            ) -> ToolResponse:
                """Sync enabled RSS, podcast, YouTube, and Bilibili entries from subscriptions.toml."""
                return await response_for(
                    ToolResponse,
                    lambda: _require_workbench().sync_subscriptions(
                        days=days,
                        kinds=kinds,
                        limit_per_feed=limit_per_feed,
                    ),
                )

    return server


async def serve(
    service: Any,
    *,
    profile: str = "standard",
    aihot_enabled: bool = False,
    aihot_client_factory: Any = None,
    workbench_enabled: bool = False,
) -> None:
    await create_server(
        service,
        profile=profile,
        aihot_enabled=aihot_enabled,
        aihot_client_factory=aihot_client_factory,
        workbench_enabled=workbench_enabled,
    ).run_stdio_async()

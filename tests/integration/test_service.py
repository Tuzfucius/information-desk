from __future__ import annotations

import httpx
import pytest

from info_desk.contracts import EventsRequest, SaveRequest, SearchRequest, StatusRequest
from info_desk.exceptions import InfoDeskError, RevisionConflictError
from info_desk.http_client import SafeHttpClient
from info_desk.service import InformationService


def _service(settings, repository) -> tuple[InformationService, SafeHttpClient]:
    client = SafeHttpClient(transport=httpx.MockTransport(lambda request: httpx.Response(404, request=request)))
    return InformationService(settings, repository, client), client


@pytest.mark.asyncio
async def test_service_search_cursor_is_stable_and_bound_to_filters(repository, settings) -> None:
    service, client = _service(settings, repository)
    try:
        for title in ("one", "two", "three"):
            with repository.transaction() as connection:
                repository.create_item({"title": title}, now="2026-01-01T00:00:00Z", conn=connection)

        first = await service.search_items(SearchRequest(keyword="t", limit=1))
        assert first["items"][0].title == "three"
        assert first["next_cursor"]
        second = await service.search_items(
            SearchRequest(keyword="t", limit=1, cursor=first["next_cursor"])
        )
        assert [item.title for item in second["items"]] == ["two"]
        with pytest.raises(InfoDeskError) as raised:
            await service.search_items(SearchRequest(keyword="one", limit=1, cursor=first["next_cursor"]))
        assert raised.value.code == "INVALID_CURSOR"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_service_save_is_idempotent_and_revision_conflict_preserves_notes(repository, settings) -> None:
    service, client = _service(settings, repository)
    try:
        with repository.transaction() as connection:
            item_id = repository.create_item({"title": "paper"}, now="2026-01-01T00:00:00Z", conn=connection)
        first = await service.save_item(
            SaveRequest(item_id=item_id, expected_revision=0, triage_status="saved", notes="reviewed")
        )
        unchanged = await service.save_item(
            SaveRequest(item_id=item_id, expected_revision=1, triage_status="saved", notes="reviewed")
        )
        assert first["action"] == "updated"
        assert unchanged["action"] == "unchanged"
        assert unchanged["revision"] == 1
        with pytest.raises(RevisionConflictError):
            await service.save_item(
                SaveRequest(item_id=item_id, expected_revision=0, notes="stale")
            )
        assert repository.get_item(item_id)["notes"] == "reviewed"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_service_imports_new_source_and_reports_multi_item_conflict(repository, settings) -> None:
    service, client = _service(settings, repository)
    try:
        source_data = {
            "source_type": "arxiv",
            "source_uid": "2401.00990",
            "external_id": "2401.00990",
            "url": "https://arxiv.org/abs/2401.00990",
            "title": "New source",
            "description": "Abstract",
            "metadata": {},
        }

        async def inspect(_request):
            return {"source": source_data, "title": "New source", "summary": "Abstract"}

        service.inspect_source = inspect
        created = await service.save_item(SaveRequest(source={"target": "2401.00990"}))
        assert created["action"] == "created"
        assert created["triage_status"] == "saved"
        assert repository.get_item(created["item_id"])["category"] == "general"

        with repository.transaction() as connection:
            first = repository.create_item({"title": "Paper A"}, now="2026-01-01T00:00:00Z", conn=connection)
            second = repository.create_item({"title": "Paper B"}, now="2026-01-01T00:00:00Z", conn=connection)
        github_data = {
            "source_type": "github_repo", "source_uid": "919", "external_id": "org/code",
            "url": "https://github.com/org/code", "title": "org/code", "description": "",
            "metadata": {},
            "extracted_links": [
                {"url": "https://arxiv.org/abs/2401.00091", "relation_type": "official_code", "evidence_level": "strong", "evidence_origin": "test"},
                {"url": "https://arxiv.org/abs/2401.00092", "relation_type": "official_code", "evidence_level": "strong", "evidence_origin": "test"},
            ],
        }
        for uid, item_id in (("2401.00091", first), ("2401.00092", second)):
            with repository.transaction() as connection:
                repository.upsert_source(item_id, {
                    "source_type": "arxiv", "source_uid": uid, "external_id": uid,
                    "url": f"https://arxiv.org/abs/{uid}", "title": uid,
                }, now="2026-01-01T00:00:00Z", conn=connection)

        async def inspect_repo(_request):
            candidate = dict(github_data)
            links = candidate.pop("extracted_links")
            return {"source": candidate, "title": "org/code", "summary": "", "extracted_links": links}

        service.inspect_source = inspect_repo
        with pytest.raises(InfoDeskError) as conflict:
            await service.save_item(SaveRequest(source={"target": "https://github.com/org/code"}))
        assert conflict.value.code == "MERGE_CONFLICT"
        pending_id = conflict.value.details["pending_source_id"]
        assert set(conflict.value.details["candidate_item_ids"]) == {first, second}
        assert repository.get_source("github_repo", "919") is None
        assert repository.get_pending_source(pending_id)["status"] == "open"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_service_exact_search_includes_notes_and_reports_missing_item(repository, settings) -> None:
    service, client = _service(settings, repository)
    try:
        with repository.transaction() as connection:
            item_id = repository.create_item({"title": "exact", "notes": "private note"}, now="2026-01-01T00:00:00Z", conn=connection)
        result = await service.search_items(SearchRequest(item_id=item_id))
        assert result["items"][0].notes == "private note"
        with pytest.raises(InfoDeskError) as missing:
            await service.search_items(SearchRequest(item_id=999))
        assert missing.value.code == "NOT_FOUND"
    finally:
        await client.aclose()


def test_service_events_and_status_allow_independent_consumer_cursors(repository, settings) -> None:
    service, client = _service(settings, repository)
    try:
        with repository.transaction() as connection:
            item_id = repository.create_item({"title": "event item"}, now="2026-01-01T00:00:00Z", conn=connection)
            repository.create_event(item_id, None, "discovered", "service-event", {"title": "event item"}, created_at="2026-01-01T00:00:00Z", conn=connection)
        consumer_a = service.list_events(EventsRequest(after_id=0, limit=1))
        consumer_b = service.list_events(EventsRequest(after_id=0, limit=1))
        assert consumer_a["events"][0].id == consumer_b["events"][0].id
        status = service.get_sync_status(StatusRequest(feeds=["arxiv", "github"]))
        assert [job["last_status"] for job in status["jobs"]] == ["never", "never"]
        assert status["watch_refresh"]["pending_due"] is False
        repository.upsert_sync_state(
            "retired-job", "retired_feed", {"topic": "old"},
            now="2026-01-02T00:00:00Z", last_status="partial",
            last_error="PAGE_LIMIT",
        )
        all_status = service.get_sync_status(StatusRequest())
        retired = next(job for job in all_status["jobs"] if job["feed"] == "retired_feed")
        assert retired["last_status"] == "partial"
        assert retired["last_error_code"] == "PAGE_LIMIT"
    finally:
        import asyncio

        asyncio.run(client.aclose())


def test_inspection_route_converts_adapter_failures_to_structured_error(repository, settings) -> None:
    service, client = _service(settings, repository)
    try:
        response = httpx.Response(429, headers={"Retry-After": "4"}, request=httpx.Request("GET", "https://api.github.com"))
        error = service._upstream_error(response)
        assert error.code == "RATE_LIMITED"
        assert error.retry_after_seconds == 4
        assert service._candidate_from_inspection({
            "source": {
                "source_type": "github_repo", "source_uid": "9", "external_id": "a/b",
                "url": "https://github.com/a/b", "title": "a/b", "metadata": {"fork": False},
            },
            "code_status": "detected", "signals": ["file:main.py"],
        }).metadata == {"fork": False, "code_status": "detected", "code_signals": ["file:main.py"]}
    finally:
        import asyncio

        asyncio.run(client.aclose())


@pytest.mark.asyncio
async def test_service_save_item_from_real_source_inspector_preserves_fields_and_metadata(
    repository, settings
) -> None:
    arxiv_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
      <entry>
        <id>http://arxiv.org/abs/2601.12345v1</id>
        <updated>2026-01-02T03:04:05Z</updated>
        <published>2026-01-01T00:00:00Z</published>
        <title>End-to-End Save Item Paper</title>
        <summary>Preserves title, summary, and metadata without KeyError.</summary>
        <author><name>Ada Lovelace</name></author>
        <arxiv:primary_category term="cs.RO"/>
        <link title="pdf" href="https://arxiv.org/pdf/2601.12345v1" type="application/pdf"/>
      </entry>
    </feed>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "export.arxiv.org":
            return httpx.Response(200, text=arxiv_xml, request=request)
        if request.url.host == "api.github.com" and request.url.path == "/repos/org/demo":
            return httpx.Response(
                200,
                json={
                    "id": 4242,
                    "full_name": "org/demo",
                    "html_url": "https://github.com/org/demo",
                    "description": "Demo robotics repo",
                    "fork": False,
                    "default_branch": "main",
                    "stargazers_count": 123,
                    "pushed_at": "2026-01-03T00:00:00Z",
                    "created_at": "2025-12-01T00:00:00Z",
                    "updated_at": "2026-01-03T00:00:00Z",
                },
                request=request,
            )
        if request.url.host == "api.github.com" and request.url.path == "/repos/org/demo/contents":
            return httpx.Response(
                200,
                json=[{"name": "main.py", "type": "file"}],
                request=request,
            )
        return httpx.Response(404, request=request)

    client = SafeHttpClient(transport=httpx.MockTransport(handler))
    service = InformationService(settings, repository, client)
    try:
        saved_arxiv = await service.save_item(SaveRequest(source={"target": "2601.12345"}))
        assert saved_arxiv["action"] == "created"
        arxiv_item = repository.get_item(saved_arxiv["item_id"])
        assert arxiv_item["title"] == "End-to-End Save Item Paper"
        assert arxiv_item["summary"] == "Preserves title, summary, and metadata without KeyError."
        arxiv_source = repository.get_source("arxiv", "2601.12345")
        assert arxiv_source["metadata"]["authors"] == ["Ada Lovelace"]
        assert arxiv_source["metadata"]["categories"] == ["cs.RO"]

        # Verify calling _candidate_from_inspection directly on public InspectData dict works.
        public_inspection = await service.source_inspector.inspect("2601.12345")
        assert "title" not in public_inspection["source"]
        candidate = service._candidate_from_inspection(public_inspection)
        assert candidate.title == "End-to-End Save Item Paper"
        assert candidate.description == "Preserves title, summary, and metadata without KeyError."

        saved_github = await service.save_item(
            SaveRequest(source={"target": "https://github.com/org/demo"})
        )
        assert saved_github["action"] == "created"
        gh_item = repository.get_item(saved_github["item_id"])
        assert gh_item["title"] == "org/demo"
        assert gh_item["summary"] == "Demo robotics repo"
        assert gh_item["code_status"] == "detected"
        gh_source = repository.get_source("github_repo", "4242")
        assert gh_source["metadata"]["fork"] is False
        assert gh_source["metadata"]["stargazers_count"] == 123
        assert gh_source["metadata"]["code_status"] == "detected"
        assert gh_source["metadata"]["code_signals"] == ["file:main.py"]
    finally:
        await client.aclose()

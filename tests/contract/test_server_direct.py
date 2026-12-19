from __future__ import annotations

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from info_desk.exceptions import InfoDeskError
from info_desk.server import create_server


class FakeService:
    async def search_items(self, request):
        return {"items": [], "next_cursor": None}

    def list_events(self, request):
        return {"events": [], "next_after_id": request.after_id, "has_more": False}

    def get_sync_status(self, request):
        return {"jobs": [], "watch_refresh": {"last_status": "never", "pending_due": False}}

    async def inspect_source(self, request):
        return {"source": {"source_type": "arxiv", "source_uid": request.target, "external_id": request.target, "url": f"https://arxiv.org/abs/{request.target}"}, "title": "Paper", "summary": "", "checked_at": "2026-01-01T00:00:00Z", "code_status": "unknown", "signals": [], "root_files": [], "checked_depth": 0, "extracted_links": [], "content_excerpt": None, "limitations": []}

    async def save_item(self, request):
        raise InfoDeskError("REVISION_CONFLICT", "stale", details={"item_id": request.item_id})

    async def fetch_updates(self, request):
        zero = {"fetched": 0, "new_items": 0, "new_sources": 0, "new_events": 0, "conflicts": 0}
        return {
            "run_id": 1,
            "started_at": "2026-01-01T00:00:00Z",
            "finished_at": "2026-01-01T00:00:01Z",
            "status": "success",
            "jobs": [],
            "stats": zero,
            "events_preview": [],
            "events_preview_truncated": False,
            "warnings": [],
        }


@pytest.mark.asyncio
async def test_read_only_server_direct_contract_and_validation() -> None:
    server = create_server(FakeService(), profile="read-only")
    listed = await server.list_tools()
    assert {tool.name for tool in listed} == {"search_items", "list_events", "get_sync_status"}
    search_schema = next(tool.input_schema for tool in listed if tool.name == "search_items")
    assert search_schema["properties"]["limit"]["minimum"] == 1
    assert search_schema["properties"]["limit"]["maximum"] == 100
    output = await server.call_tool("search_items", {"keyword": "paper"})
    assert output.structured_content["ok"] is True
    with pytest.raises(ToolError):
        await server.call_tool("search_items", {"limit": 0})
    invalid = await server.call_tool("search_items", {"item_id": 1, "keyword": "mixed"})
    assert invalid.structured_content["ok"] is False
    assert invalid.structured_content["error"]["code"] == "INVALID_ARGUMENT"


@pytest.mark.asyncio
async def test_standard_server_direct_tools_and_structured_business_error() -> None:
    server = create_server(FakeService(), profile="standard")
    assert len(await server.list_tools()) == 6
    inspected = await server.call_tool("inspect_source", {"target": "2401.00001"})
    assert inspected.structured_content["data"]["title"] == "Paper"
    conflict = await server.call_tool("save_item", {"item_id": 3, "expected_revision": 0, "notes": "x"})
    assert conflict.structured_content["error"]["code"] == "REVISION_CONFLICT"
    fetch = await server.call_tool("fetch_updates", {"days": 1, "feeds": ["arxiv"]})
    assert fetch.structured_content["data"]["run_id"] == 1


@pytest.mark.asyncio
async def test_invalid_service_output_is_an_internal_error_not_user_input_error() -> None:
    service = FakeService()
    service.search_items = lambda _request: {"wrong": "shape"}
    result = await create_server(service).call_tool("search_items", {})
    assert result.structured_content["error"]["code"] == "INTERNAL_ERROR"


def test_server_rejects_unknown_profile() -> None:
    with pytest.raises(ValueError, match="profile"):
        create_server(FakeService(), profile="unsafe")


async def test_explicit_arxiv_category_mcp_input_preserves_scope() -> None:
    class CapturingService(FakeService):
        async def fetch_updates(self, request):
            self.request = request
            return await super().fetch_updates(request)

    service = CapturingService()
    server = create_server(service)
    result = await server.call_tool("fetch_updates", {
        "days": 4, "feeds": ["arxiv"], "arxiv_submission_categories": ["cs.RO"]
    })
    assert result.structured_content["ok"]
    assert service.request.arxiv_submission_categories == ["cs.RO"]

    for invalid in (
        {"feeds": ["hf_papers"], "arxiv_submission_categories": ["cs.RO"]},
        {"feeds": ["arxiv"], "arxiv_submission_categories": ["cs.RO OR all:*"]},
        {"feeds": ["arxiv"], "arxiv_submission_categories": ["cs.RO", "cs.RO"]},
    ):
        result = await server.call_tool("fetch_updates", invalid)
        assert result.structured_content["error"]["code"] == "INVALID_ARGUMENT"


@pytest.mark.asyncio
async def test_builtin_tools_declare_accurate_mcp_annotations() -> None:
    server = create_server(FakeService(), profile="standard")
    tools = {tool.name: tool for tool in await server.list_tools()}
    expected = {
        "search_items": (True, False, True, False),
        "list_events": (True, False, True, False),
        "get_sync_status": (True, False, True, False),
        "inspect_source": (True, False, True, True),
        "save_item": (False, False, True, True),
        "fetch_updates": (False, False, True, True),
    }
    assert set(tools) == set(expected)
    for name, (read_only, destructive, idempotent, open_world) in expected.items():
        ann = tools[name].annotations
        assert ann is not None, f"missing annotations on {name}"
        assert (
            ann.read_only_hint,
            ann.destructive_hint,
            ann.idempotent_hint,
            ann.open_world_hint,
        ) == (read_only, destructive, idempotent, open_world), name


@pytest.mark.asyncio
async def test_server_passes_configured_aihot_endpoint_to_client(monkeypatch) -> None:
    from types import SimpleNamespace

    import info_desk.server as server_module

    captured = {}

    class SpyAIHOTClient:
        def __init__(self, *, endpoint, timeout_sec):
            captured["endpoint"] = endpoint
            captured["timeout_sec"] = timeout_sec

        async def call_tool(self, name, arguments):
            from info_desk.integrations.aihot import AIHOTResponse

            return AIHOTResponse(ok=True, tool=name, data={"content": [], "isError": False})

    monkeypatch.setattr(server_module, "AIHOTClient", SpyAIHOTClient)
    service = FakeService()
    service.settings = SimpleNamespace(
        aihot_endpoint="https://aihot.news/api/mcp",
        aihot_timeout_sec=12,
    )
    server = create_server(service, profile="standard", aihot_enabled=True)
    result = await server.call_tool("aihot_get_hot_topics", {"limit": 1})
    assert result.structured_content["ok"] is True
    assert captured == {"endpoint": "https://aihot.news/api/mcp", "timeout_sec": 12}

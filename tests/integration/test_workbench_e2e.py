from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from info_desk import cli
from info_desk.app import create_application
from info_desk.config import Settings, load_settings
from info_desk.contracts import SaveRequest
from info_desk.exceptions import InfoDeskError, NotFoundError
from info_desk.server import create_server
from info_desk.storage.migrations import SCHEMA_VERSION, schema_version
from info_desk.storage.repository import Repository
from info_desk.storage.sqlite import Database
from info_desk.workbench import WORKBENCH_TOOL_NAMES, WorkbenchService


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _youtube_html(video_id: str = "dQw4w9WgXcQ") -> str:
    player = {
        "videoDetails": {
            "videoId": video_id,
            "title": "VLA Manipulation Open Weights Deep Dive",
            "shortDescription": "Covers https://arxiv.org/abs/2601.55555 and https://github.com/lab/vla-demo",
            "author": "Robotics Lab",
            "channelId": "UC1234567890abcdef",
            "lengthSeconds": "620",
            "viewCount": "42000",
        },
        "microformat": {
            "playerMicroformatRenderer": {
                "publishDate": "2026-01-05",
            }
        },
        "captions": {
            "playerCaptionsTracklistRenderer": {
                "captionTracks": [
                    {
                        "languageCode": "en",
                        "baseUrl": f"https://www.youtube.com/api/timedtext?v={video_id}&lang=en",
                    }
                ]
            }
        },
    }
    return f"<html><head><title>Ignored</title></head><body><script>var ytInitialPlayerResponse = {json.dumps(player)};</script></body></html>"


def _youtube_timedtext() -> dict:
    return {
        "events": [
            {"tStartMs": 0, "dDurationMs": 5000, "segs": [{"utf8": "Intro to VLA manipulation"}]},
            {"tStartMs": 120000, "dDurationMs": 6000, "segs": [{"utf8": "Ablation study with open weights policy"}]},
            {"tStartMs": 360000, "dDurationMs": 6000, "segs": [{"utf8": "Hardware evaluation on Franka arm"}]},
        ]
    }


def _bilibili_view_payload(bvid: str = "BV1xx411c7mD") -> dict:
    return {
        "code": 0,
        "data": {
            "bvid": bvid,
            "aid": 10001,
            "cid": 20002,
            "title": "具身智能 VLA 真机测评",
            "desc": "复现 https://arxiv.org/abs/2601.55555 论文代码",
            "pubdate": int(datetime.now(UTC).timestamp()),
            "duration": 480,
            "owner": {"name": "机器人UP", "mid": 9999},
            "stat": {"view": 10000, "like": 900, "favorite": 800, "coin": 500},
        },
    }


def _bilibili_player_payload() -> dict:
    return {
        "code": 0,
        "data": {
            "subtitle": {
                "subtitles": [
                    {
                        "lan": "zh-CN",
                        "subtitle_url": "//aisubtitle.hdslb.com/bfs/subtitle/demo.json",
                    }
                ]
            }
        },
    }


def _bilibili_subtitle_payload() -> dict:
    return {
        "body": [
            {"from": 10.0, "to": 16.0, "content": "大家好今天来看真机抓取"},
            {"from": 95.0, "to": 102.0, "content": "VLA 模型在多任务上表现稳定"},
        ]
    }


def test_config_loads_workbench_settings_and_hides_secrets(tmp_path: Path, monkeypatch) -> None:
    cfg = tmp_path / "config.toml"
    briefing_dir = tmp_path / "vault-briefings"
    cfg.write_text(
        f"""
[workbench]
enabled = false
briefing_export_dir = {json.dumps(str(briefing_dir))}
asr_backend = "local_faster_whisper"
asr_endpoint = "https://asr.example.test/v1"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("INFO_DESK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("BILIBILI_SESSDATA", "super-secret-bili")
    monkeypatch.setenv("INFO_DESK_ASR_API_KEY", "super-secret-asr")

    settings = load_settings(cfg)
    assert settings.workbench_enabled is False
    assert settings.workbench_briefing_dir == briefing_dir
    assert settings.workbench_asr_backend == "local_faster_whisper"
    assert settings.workbench_asr_endpoint == "https://asr.example.test/v1"
    assert settings.bilibili_sessdata == "super-secret-bili"
    assert settings.workbench_asr_api_key == "super-secret-asr"
    rendered = repr(settings)
    assert "super-secret-bili" not in rendered
    assert "super-secret-asr" not in rendered

    bad_cfg = tmp_path / "bad.toml"
    bad_cfg.write_text('[workbench]\nasr_endpoint = "ftp://bad.example/asr"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="invalid configuration"):
        load_settings(bad_cfg)


def test_schema_v3_migrates_to_v4_and_preserves_data(tmp_path: Path) -> None:
    db_path = tmp_path / "v3.db"
    sql_root = Path(__file__).parents[2] / "src/info_desk/storage/sql"
    conn = sqlite3.connect(db_path)
    conn.executescript((sql_root / "001_initial.sql").read_text(encoding="utf-8"))
    conn.executescript((sql_root / "002_reliability.sql").read_text(encoding="utf-8"))
    conn.executescript((sql_root / "003_m5_runtime.sql").read_text(encoding="utf-8"))
    conn.execute("PRAGMA user_version = 3")
    conn.execute(
        "INSERT INTO items (title, first_seen_at, last_seen_at, updated_at) "
        "VALUES ('Keep me across v4', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
    )
    conn.commit()
    conn.close()

    repo = Repository(Database(db_path))
    repo.initialize()
    repo.initialize()

    with repo.database.read() as migrated:
        assert SCHEMA_VERSION == 4
        assert schema_version(migrated) == 4
        assert migrated.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert migrated.execute("PRAGMA foreign_key_check").fetchall() == []
        assert migrated.execute("SELECT title FROM items WHERE id = 1").fetchone()[0] == (
            "Keep me across v4"
        )
        tables = {
            row[0]
            for row in migrated.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert {
            "source_artifacts",
            "enrichment_jobs",
            "story_clusters",
            "story_cluster_items",
            "briefings",
            "curation_feedback",
        }.issubset(tables)


@pytest.mark.asyncio
async def test_subscription_hosts_registered_explicitly_without_wildcards(tmp_path: Path) -> None:
    home = tmp_path / "subs-home"
    home.mkdir(mode=0o700)
    (home / "subscriptions.toml").write_text(
        """
[[rss]]
name = "Lab Blog"
tier = 1
url = "https://blog.example.org/feed.xml"
enabled = true

[[podcast]]
name = "Localhost Ignored"
tier = 2
url = "https://localhost/feed.xml"
enabled = true

[[rss]]
name = "Disabled Blog"
tier = 2
url = "https://disabled.example.org/feed.xml"
enabled = false
""",
        encoding="utf-8",
    )
    service, _repo, client = create_application(settings=Settings(home=home), initialize=True)
    try:
        assert "blog.example.org" in client._allowed_hosts
        assert "localhost" not in client._allowed_hosts
        assert "disabled.example.org" not in client._allowed_hosts
        assert "www.youtube.com" in client._allowed_hosts
        assert "api.bilibili.com" in client._allowed_hosts
        assert "aisubtitle.hdslb.com" in client._allowed_hosts
        assert service.workbench is not None
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_workbench_full_pipeline_ingest_artifacts_radar_dossier_briefing_feedback(
    tmp_path: Path,
) -> None:
    home = tmp_path / "wb-home"
    briefing_dir = tmp_path / "obsidian"
    settings = Settings(
        home=home,
        bilibili_sessdata="test-sessdata",
        workbench_briefing_dir=briefing_dir,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.youtube.com" and request.url.path == "/watch":
            return httpx.Response(200, text=_youtube_html(), request=request)
        if request.url.host == "www.youtube.com" and request.url.path == "/api/timedtext":
            return httpx.Response(200, json=_youtube_timedtext(), request=request)
        if request.url.host == "api.bilibili.com" and request.url.path == "/x/web-interface/view":
            return httpx.Response(200, json=_bilibili_view_payload(), request=request)
        if request.url.host == "api.bilibili.com" and request.url.path == "/x/player/v2":
            return httpx.Response(200, json=_bilibili_player_payload(), request=request)
        if request.url.host == "aisubtitle.hdslb.com":
            return httpx.Response(200, json=_bilibili_subtitle_payload(), request=request)
        return httpx.Response(404, request=request)

    transport = httpx.MockTransport(handler)
    service, repository, client = create_application(settings=settings, initialize=True)
    # Swap underlying httpx client transport for deterministic offline testing.
    await client.client.aclose()
    client.client = httpx.AsyncClient(transport=transport, follow_redirects=False)

    try:
        wb: WorkbenchService = service.workbench  # type: ignore[attr-defined]
        init_result = wb.init_workbench_files()
        assert init_result["profile_created"] is True
        assert init_result["subscriptions_created"] is True
        profile_path = home / "profile.md"
        profile_path.write_text(
            "## Focus\n- VLA\n## Boost\n- open weights\n- ablation study\n## Mute\n- giveaway\n",
            encoding="utf-8",
        )
        second_init = wb.init_workbench_files()
        assert second_init["profile_created"] is False
        assert "giveaway" in profile_path.read_text(encoding="utf-8")

        # Save YouTube and Bilibili videos via InformationService -> auto-persists L1 artifacts.
        saved_yt = await service.save_item(
            SaveRequest(source={"target": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"})
        )
        assert saved_yt["action"] == "created"
        yt_source = repository.get_source("youtube_video", "dQw4w9WgXcQ")
        assert yt_source is not None
        yt_source_id = int(yt_source["id"])

        saved_bili = await service.save_item(
            SaveRequest(source={"target": "https://www.bilibili.com/video/BV1xx411c7mD"})
        )
        assert saved_bili["action"] == "created"
        bili_source = repository.get_source("bilibili_video", "BV1xx411c7mD")
        assert bili_source is not None
        bili_source_id = int(bili_source["id"])

        # Add matching Tier-1 paper + GitHub repo and one noisy item.
        now = _now_iso()
        with repository.transaction() as conn:
            paper_item = repository.create_item(
                {
                    "title": "VLA Manipulation Paper",
                    "summary": "Open weights VLA manipulation ablation study",
                    "code_status": "detected",
                },
                now=now,
                conn=conn,
            )
            repository.upsert_source(
                paper_item,
                {
                    "source_type": "arxiv",
                    "source_uid": "2601.55555",
                    "external_id": "2601.55555",
                    "url": "https://arxiv.org/abs/2601.55555",
                    "title": "VLA Manipulation Paper",
                    "feed": "arxiv",
                },
                now=now,
                conn=conn,
            )
            rss_item = repository.create_item(
                {"title": "Lab Release Blog", "summary": "Short post"},
                now=now,
                conn=conn,
            )
            rss_source_id, _ = repository.upsert_source(
                rss_item,
                {
                    "source_type": "rss_entry",
                    "source_uid": "rss-1",
                    "external_id": "https://blog.example.org/post-1",
                    "url": "https://blog.example.org/post-1",
                    "title": "Lab Release Blog",
                    "feed": "rss",
                    "metadata": {"full_text": "First paragraph about VLA.\nSecond paragraph details."},
                },
                now=now,
                conn=conn,
            )
            noisy_item = repository.create_item(
                {"title": "Giveaway promo token", "summary": "giveaway"},
                now=now,
                conn=conn,
            )

        # Outline & chunks for YouTube transcript.
        outline = wb.get_artifact_outline(yt_source_id)
        assert outline["artifact_type"] == "transcript"
        assert outline["outline"]["total_duration_sec"] >= 360

        chunks = wb.query_artifact_chunks(yt_source_id, query="ablation study", limit=3)
        assert len(chunks["chunks"]) == 1
        assert "t=120" in (chunks["chunks"][0]["deep_link"] or "")

        bili_chunks = wb.query_artifact_chunks(bili_source_id, query="真机抓取", limit=3)
        assert len(bili_chunks["chunks"]) == 1
        assert "t=10" in (bili_chunks["chunks"][0]["deep_link"] or "")

        # Enrich RSS full_text artifact via queue worker.
        wb.enqueue_enrichment(rss_source_id, stage="full_text", priority=10)
        batch = await wb.run_enrichment_batch(limit=5, budget_sec=10.0)
        assert batch["done"] == 1
        rss_outline = wb.get_artifact_outline(rss_source_id)
        assert rss_outline["artifact_type"] == "full_text"

        # Radar clusters paper + YouTube + Bilibili together via shared arxiv:2601.55555.
        radar = wb.get_radar_candidates(days=7, limit=10)
        assert radar["profile_loaded"] is True
        vla_cluster = next(
            c for c in radar["clusters"] if "arxiv:2601.55555" in c["shared_entities"]
        )
        member_ids = {m["item_id"] for m in vla_cluster["members"]}
        assert {paper_item, saved_yt["item_id"], saved_bili["item_id"]}.issubset(member_ids)
        assert radar["top_items"][0]["item_id"] != noisy_item

        # Dossier separates Tier 1 facts vs Tier 2 analysis and includes outlines.
        dossier = wb.get_story_dossier(cluster_id=vla_cluster["cluster_key"], days=7)
        assert dossier["first_party_facts"]
        assert dossier["deep_analysis"]
        assert dossier["suggested_action"] == "Test"
        assert str(yt_source_id) in dossier["artifact_outlines"]

        # Feedback adjusts ranking score.
        before_score = next(
            item["score"] for item in radar["top_items"] if item["item_id"] == paper_item
        )
        fb = wb.record_feedback(item_id=paper_item, signal="boost", reason="high priority")
        assert fb["signal"] == "boost"
        radar_after = wb.get_radar_candidates(days=7, limit=10)
        after_score = next(
            item["score"] for item in radar_after["top_items"] if item["item_id"] == paper_item
        )
        assert after_score > before_score

        # Briefing persists + records decisions + exports Obsidian Markdown.
        briefing = wb.save_briefing(
            period="daily",
            title="VLA Daily Digest",
            content_md="## Top Story\n- VLA Manipulation",
            item_decisions={str(paper_item): "test", "999999": "watch"},
            export_obsidian=True,
        )
        assert briefing["decisions_recorded"] == 1
        assert briefing["warnings"]
        exported = Path(briefing["exported_path"])
        assert exported.exists()
        assert exported.parent == briefing_dir.resolve()
        md = exported.read_text(encoding="utf-8")
        assert "VLA Daily Digest" in md
        assert 'period: "daily"' in md

        # Direct MCP server exposes all 6 workbench tools with accurate annotations.
        server = create_server(service, profile="standard", workbench_enabled=True)
        listed = {tool.name: tool for tool in await server.list_tools()}
        assert set(WORKBENCH_TOOL_NAMES).issubset(listed)
        assert listed["workbench_get_radar_candidates"].annotations.read_only_hint is True
        assert listed["workbench_save_briefing"].annotations.read_only_hint is False
        assert listed["workbench_save_briefing"].annotations.idempotent_hint is False
        assert listed["workbench_record_feedback"].annotations.idempotent_hint is False
        assert listed["workbench_record_feedback"].annotations.open_world_hint is False

        mcp_radar = await server.call_tool("workbench_get_radar_candidates", {"days": 7})
        assert mcp_radar.structured_content["ok"] is True
        mcp_dossier = await server.call_tool(
            "workbench_get_story_dossier", {"item_id": paper_item}
        )
        assert mcp_dossier.structured_content["ok"] is True
        mcp_outline = await server.call_tool(
            "workbench_get_artifact_outline", {"source_id": yt_source_id}
        )
        assert mcp_outline.structured_content["ok"] is True
        mcp_chunks = await server.call_tool(
            "workbench_query_artifact_chunks",
            {"source_id": yt_source_id, "query": "Franka"},
        )
        assert mcp_chunks.structured_content["data"]["chunks"]
        mcp_fb = await server.call_tool(
            "workbench_record_feedback", {"item_id": paper_item, "signal": "learn"}
        )
        assert mcp_fb.structured_content["ok"] is True
        mcp_brief = await server.call_tool(
            "workbench_save_briefing",
            {"period": "topic", "title": "MCP Brief", "content_md": "Summary"},
        )
        assert mcp_brief.structured_content["ok"] is True

        # Missing targets raise structured errors.
        with pytest.raises(NotFoundError):
            wb.get_artifact_outline(999999)
        with pytest.raises(InfoDeskError) as exc:
            wb.get_story_dossier()
        assert exc.value.code == "INVALID_ARGUMENT"
        with pytest.raises(InfoDeskError) as exc_sig:
            wb.record_feedback(item_id=paper_item, signal="invalid")
        assert exc_sig.value.code == "INVALID_ARGUMENT"
    finally:
        await client.aclose()


def test_workbench_cli_subcommands_round_trip(monkeypatch, capsys, tmp_path: Path) -> None:
    home = tmp_path / "cli-wb-home"
    monkeypatch.setenv("INFO_DESK_HOME", str(home))

    def invoke(*args: str) -> dict:
        monkeypatch.setattr(sys, "argv", ["info-desk", *args])
        cli.main()
        return json.loads(capsys.readouterr().out)

    init_out = invoke("workbench", "init")
    assert init_out["ok"] is True
    assert init_out["profile_created"] is True

    repo = Repository(Database(home / "intel.db"))
    now = _now_iso()
    with repo.transaction() as conn:
        item_id = repo.create_item(
            {"title": "CLI VLA Video", "summary": "open weights"},
            now=now,
            conn=conn,
        )
        source_id, _ = repo.upsert_source(
            item_id,
            {
                "source_type": "youtube_video",
                "source_uid": "abcDEF12345",
                "external_id": "abcDEF12345",
                "url": "https://www.youtube.com/watch?v=abcDEF12345",
                "title": "CLI VLA Video",
                "feed": "youtube",
                "metadata": {
                    "transcript_segments": [
                        {"start": 42.0, "duration": 5.0, "text": "CLI chunk needle"}
                    ]
                },
            },
            now=now,
            conn=conn,
        )

    enrich_out = invoke("workbench", "enrich", "--source-id", str(source_id))
    assert enrich_out["status"] == "done"

    radar_out = invoke("workbench", "radar", "--days", "7", "--limit", "5")
    assert radar_out["total_candidates"] == 1

    dossier_out = invoke("workbench", "dossier", "--item-id", str(item_id))
    assert dossier_out["title"] == "CLI VLA Video"

    outline_out = invoke("workbench", "outline", str(source_id))
    assert outline_out["artifact_type"] == "transcript"

    chunks_out = invoke("workbench", "chunks", str(source_id), "--query", "needle")
    assert len(chunks_out["chunks"]) == 1
    assert "t=42" in chunks_out["chunks"][0]["deep_link"]


@pytest.mark.asyncio
async def test_mcp_stdio_workbench_tools_work_end_to_end(tmp_path: Path) -> None:
    home = tmp_path / "stdio-wb"
    repo = Repository(Database(home / "intel.db"))
    repo.initialize()
    if os.name != "nt":
        home.chmod(0o700)
    with repo.transaction() as conn:
        item_id = repo.create_item(
            {"title": "Stdio Workbench Item"},
            now=_now_iso(),
            conn=conn,
        )

    env = os.environ.copy()
    env["INFO_DESK_HOME"] = str(home)
    env.pop("GITHUB_TOKEN", None)
    env.pop("HF_TOKEN", None)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "info_desk.cli", "serve", "--transport", "stdio", "--profile", "standard"],
        env=env,
        cwd=str(tmp_path),
    )

    async with Client(params, read_timeout_seconds=10) as client:
        listed = await client.list_tools()
        names = {t.name for t in listed.tools}
        assert set(WORKBENCH_TOOL_NAMES).issubset(names)
        radar_res = await client.call_tool("workbench_get_radar_candidates", {"days": 7})
        payload = radar_res.structured_content or json.loads(radar_res.content[0].text)
        assert payload["ok"] is True
        assert payload["data"]["total_candidates"] == 1
        fb_res = await client.call_tool(
            "workbench_record_feedback",
            {"item_id": item_id, "signal": "watch", "reason": "stdio test"},
        )
        fb_payload = fb_res.structured_content or json.loads(fb_res.content[0].text)
        assert fb_payload["ok"] is True
        assert fb_payload["data"]["signal"] == "watch"


@pytest.mark.asyncio
async def test_run_enrichment_batch_releases_write_lock_and_enforces_timeout(
    tmp_path: Path, monkeypatch
) -> None:
    import threading
    import time

    home = tmp_path / "lock-wb"
    settings = Settings(home=home, workbench_asr_backend="local_faster_whisper")
    repo = Repository(Database(home / "intel.db"))
    repo.initialize()
    wb = WorkbenchService(settings, repo)

    now = _now_iso()
    with repo.transaction() as conn:
        item_id = repo.create_item({"title": "Blocking ASR test"}, now=now, conn=conn)
        src_id, _ = repo.upsert_source(
            item_id,
            {
                "source_type": "youtube_video",
                "source_uid": "lockTest123",
                "external_id": "lockTest123",
                "url": "https://www.youtube.com/watch?v=lockTest123",
                "title": "Blocking ASR test",
                "feed": "youtube",
                "metadata": {},
            },
            now=now,
            conn=conn,
        )
    job = wb.enqueue_enrichment(src_id, stage="asr", priority=10)

    handler_started = threading.Event()
    write_succeeded_during_handler = threading.Event()

    def slow_sync_enrich(_source):
        handler_started.set()
        assert write_succeeded_during_handler.wait(timeout=2.0), (
            "Concurrent SQLite write blocked — write lock was held during enrichment!"
        )
        from info_desk.workbench.transcription import EnrichmentResult

        return EnrichmentResult(
            artifact_type="transcript",
            format="json_segments",
            content_text="Off-loop transcript",
            generator="local_asr:faster_whisper",
        )

    monkeypatch.setattr(wb, "_enrich_source_sync", slow_sync_enrich)

    import asyncio

    task = asyncio.create_task(wb.run_enrichment_batch(limit=5, budget_sec=5.0))
    while not handler_started.is_set():
        await asyncio.sleep(0.01)

    # Must succeed immediately without SQLITE_BUSY because no write lock is held.
    fb = wb.record_feedback(item_id=item_id, signal="watch", reason="concurrent write")
    assert fb["signal"] == "watch"
    write_succeeded_during_handler.set()

    result = await task
    assert result["done"] == 1
    with repo.database.read() as conn:
        status = conn.execute(
            "SELECT status FROM enrichment_jobs WHERE id = ?", (job["id"],)
        ).fetchone()[0]
    assert status == "done"

    # Now verify asyncio.wait_for enforces per_item_timeout_sec for blocking work.
    with repo.transaction() as conn:
        src2_id, _ = repo.upsert_source(
            item_id,
            {
                "source_type": "youtube_video",
                "source_uid": "timeoutT123",
                "external_id": "timeoutT123",
                "url": "https://www.youtube.com/watch?v=timeoutT123",
                "title": "Timeout ASR test",
                "feed": "youtube",
                "metadata": {},
            },
            now=now,
            conn=conn,
        )
    job2 = wb.enqueue_enrichment(src2_id, stage="asr", priority=10)
    monkeypatch.setattr(wb, "_enrich_source_sync", lambda _s: time.sleep(0.5))
    timed_out = await wb.run_enrichment_batch(
        limit=5, budget_sec=1.0, per_item_timeout_sec=0.05
    )
    assert timed_out["failed"] == 1
    assert timed_out["results"][0]["code"] == "TIMEOUT"
    with repo.database.read() as conn:
        row = conn.execute(
            "SELECT status, last_error_code FROM enrichment_jobs WHERE id = ?", (job2["id"],)
        ).fetchone()
    assert tuple(row) == ("failed", "ENRICHMENT_TIMEOUT")


@pytest.mark.asyncio
async def test_openai_compatible_asr_reports_errors_and_wires_audio_transcription(
    tmp_path: Path, monkeypatch
) -> None:
    import info_desk.workbench.service as wb_service_mod
    from info_desk.workbench.artifacts import TranscriptSegment
    from info_desk.workbench.transcription import EnrichmentResult

    home = tmp_path / "openai-wb"
    repo = Repository(Database(home / "intel.db"))
    repo.initialize()
    now = _now_iso()
    with repo.transaction() as conn:
        item_id = repo.create_item({"title": "Podcast Episode"}, now=now, conn=conn)
        video_src_id, _ = repo.upsert_source(
            item_id,
            {
                "source_type": "youtube_video",
                "source_uid": "noAudio1234",
                "external_id": "noAudio1234",
                "url": "https://www.youtube.com/watch?v=noAudio1234",
                "title": "No Audio URL",
                "feed": "youtube",
                "metadata": {},
            },
            now=now,
            conn=conn,
        )
        podcast_src_id, _ = repo.upsert_source(
            item_id,
            {
                "source_type": "podcast_episode",
                "source_uid": "pod-1",
                "external_id": "https://cdn.example.org/ep1.mp3",
                "url": "https://cdn.example.org/ep1",
                "title": "Podcast Ep 1",
                "feed": "rss",
                "metadata": {"audio_url": "https://cdn.example.org/ep1.mp3"},
            },
            now=now,
            conn=conn,
        )

    # 1. Missing API key -> structured ASR_CONFIG_MISSING (not silent skip).
    wb_no_key = WorkbenchService(
        Settings(home=home, workbench_asr_backend="openai_compatible"),
        repo,
    )
    sync_err = wb_no_key.enrich_source(podcast_src_id)
    assert sync_err["status"] == "failed"
    assert sync_err["error_code"] == "ASR_CONFIG_MISSING"

    j1 = wb_no_key.enqueue_enrichment(podcast_src_id, stage="asr", priority=10)
    batch1 = await wb_no_key.run_enrichment_batch(limit=5, budget_sec=5.0)
    assert batch1["failed"] == 1
    assert batch1["results"][0]["code"] == "ASR_CONFIG_MISSING"
    with repo.database.read() as conn:
        row1 = conn.execute(
            "SELECT status, last_error_code, next_retry_at FROM enrichment_jobs WHERE id = ?",
            (j1["id"],),
        ).fetchone()
    assert tuple(row1) == ("failed", "ASR_CONFIG_MISSING", None)

    # 2. Key set, no audio_url -> ASR_BACKEND_UNSUPPORTED.
    class FakeHttp:
        async def get(self, url: str) -> httpx.Response:
            return httpx.Response(
                200,
                content=b"fake-mp3-bytes",
                headers={"content-type": "audio/mpeg"},
                request=httpx.Request("GET", url),
            )

    wb_with_key = WorkbenchService(
        Settings(
            home=home,
            workbench_asr_backend="openai_compatible",
            workbench_asr_api_key="test-key",
            workbench_asr_endpoint="https://asr.example.test/v1",
        ),
        repo,
        http_client=FakeHttp(),
    )
    sync_unsup = wb_with_key.enrich_source(video_src_id)
    assert sync_unsup["status"] == "failed"
    assert sync_unsup["error_code"] == "ASR_BACKEND_UNSUPPORTED"

    j2 = wb_with_key.enqueue_enrichment(video_src_id, stage="asr", priority=10)
    batch2 = await wb_with_key.run_enrichment_batch(limit=5, budget_sec=5.0)
    assert batch2["failed"] == 1
    assert batch2["results"][0]["code"] == "ASR_BACKEND_UNSUPPORTED"
    with repo.database.read() as conn:
        row2 = conn.execute(
            "SELECT last_error_code FROM enrichment_jobs WHERE id = ?", (j2["id"],)
        ).fetchone()
    assert row2[0] == "ASR_BACKEND_UNSUPPORTED"

    # 3. Key set + audio_url -> calls OpenAICompatibleAsrBackend and stores segments + artifact.
    class SpyOpenAIAsr:
        def __init__(self, *, api_key: str, base_url: str):
            assert api_key == "test-key"
            assert base_url == "https://asr.example.test/v1"

        async def transcribe_bytes(self, audio_bytes: bytes, **_kwargs):
            assert audio_bytes == b"fake-mp3-bytes"
            return EnrichmentResult(
                artifact_type="transcript",
                format="json_segments",
                content_text="Hello podcast listener",
                segments=[TranscriptSegment(start=12.0, duration=4.0, text="Hello podcast listener")],
                generator="openai_compatible_asr:whisper-1",
                language="en",
            )

    monkeypatch.setattr(wb_service_mod, "OpenAICompatibleAsrBackend", SpyOpenAIAsr)
    with repo.transaction() as conn:
        conn.execute(
            "UPDATE enrichment_jobs SET status = 'pending', attempts = 0 WHERE id = ?",
            (j1["id"],),
        )
    batch3 = await wb_with_key.run_enrichment_batch(limit=5, budget_sec=5.0)
    assert batch3["done"] == 1
    chunks = wb_with_key.query_artifact_chunks(podcast_src_id, query="listener")
    assert len(chunks["chunks"]) == 1
    assert chunks["chunks"][0]["start"] == 12.0


@pytest.mark.asyncio
async def test_workbench_sync_subscriptions_all_channels_cli_and_mcp(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from email.utils import format_datetime

    home = tmp_path / "sync-wb-home"
    home.mkdir(mode=0o700)
    settings = Settings(home=home)
    now_dt = datetime.now(UTC)
    now_rfc = format_datetime(now_dt)
    now_iso = now_dt.isoformat(timespec="seconds").replace("+00:00", "Z")
    now_ts = int(now_dt.timestamp())

    # Empty subscriptions -> skipped with NO_SUBSCRIPTIONS warning.
    service, repository, client = create_application(settings=settings, initialize=True)
    try:
        wb: WorkbenchService = service.workbench  # type: ignore[attr-defined]
        empty_res = await wb.sync_subscriptions(days=2)
        assert empty_res["status"] == "skipped"
        assert empty_res["stats"]["feeds_attempted"] == 0
        assert empty_res["warnings"][0]["code"] == "NO_SUBSCRIPTIONS"

        with pytest.raises(InfoDeskError) as bad_days:
            await wb.sync_subscriptions(days=0)
        assert bad_days.value.code == "INVALID_ARGUMENT"
        with pytest.raises(InfoDeskError) as bad_limit:
            await wb.sync_subscriptions(limit_per_feed=0)
        assert bad_limit.value.code == "INVALID_ARGUMENT"
        with pytest.raises(InfoDeskError) as bad_kind:
            await wb.sync_subscriptions(kinds=["xhs_sidecar"])
        assert bad_kind.value.code == "INVALID_ARGUMENT"
        with pytest.raises(InfoDeskError) as empty_kinds:
            await wb.sync_subscriptions(kinds=[])
        assert empty_kinds.value.code == "INVALID_ARGUMENT"
    finally:
        await client.aclose()

    # Configure RSS, Podcast, YouTube, Bilibili (fav_ratio filter), failing feed, and missing targets.
    (home / "subscriptions.toml").write_text(
        """
[[rss]]
name = "Lab Blog"
tier = 1
url = "https://lab.example.org/feed.xml"
enabled = true

[[rss]]
name = "Broken Blog"
tier = 2
url = "https://broken.example.org/feed.xml"
enabled = true

[[rss]]
name = "Missing URL RSS"
tier = 2
enabled = true

[[podcast]]
name = "Deep Dive Pod"
tier = 2
url = "https://pod.example.org/rss.xml"
enabled = true

[[youtube]]
name = "YT Robotics"
tier = 2
channel_id = "UC1234567890abcdef"
enabled = true

[[youtube]]
name = "Missing Channel YT"
tier = 2
enabled = true

[[bilibili]]
name = "Bili Favs"
tier = 2
media_id = "123456"
min_fav_ratio = 0.05
enabled = true

[[bilibili]]
name = "Bili Space"
tier = 2
mid = "654321"
enabled = true

[[bilibili]]
name = "Missing Target Bili"
tier = 2
enabled = true

[[rss]]
name = "Disabled Blog"
tier = 2
url = "https://disabled.example.org/feed.xml"
enabled = false
""",
        encoding="utf-8",
    )

    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Lab Blog</title>
<item>
  <guid>rss-post-1</guid>
  <title>RSS VLA Release</title>
  <link>https://lab.example.org/posts/vla-release</link>
  <description>Full article text about https://arxiv.org/abs/2610.28480</description>
  <pubDate>{now_rfc}</pubDate>
</item>
</channel></rss>"""

    pod_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Deep Dive Pod</title>
<item>
  <guid>pod-ep-1</guid>
  <title>Podcast Ep 1: Robotics</title>
  <link>https://pod.example.org/ep/1</link>
  <description>Discussion on VLA manipulation models.</description>
  <enclosure url="https://pod.example.org/audio/ep1.mp3" type="audio/mpeg" length="12345"/>
  <pubDate>{now_rfc}</pubDate>
</item>
</channel></rss>"""

    yt_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns:media="http://search.yahoo.com/mrss/">
  <title>YT Robotics</title>
  <entry>
    <id>yt:video:dQw4w9WgXcQ</id>
    <yt:videoId>dQw4w9WgXcQ</yt:videoId>
    <yt:channelId>UC1234567890abcdef</yt:channelId>
    <title>YT VLA Demo</title>
    <author><name>YT Robotics</name></author>
    <published>{now_iso}</published>
    <updated>{now_iso}</updated>
    <media:group>
      <media:description>Paper https://arxiv.org/abs/2610.28480</media:description>
    </media:group>
  </entry>
</feed>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "lab.example.org":
            return httpx.Response(200, text=rss_xml, request=request)
        if request.url.host == "broken.example.org":
            return httpx.Response(500, text="boom", request=request)
        if request.url.host == "pod.example.org":
            return httpx.Response(200, text=pod_xml, request=request)
        if request.url.host == "www.youtube.com" and request.url.path == "/feeds/videos.xml":
            return httpx.Response(200, text=yt_xml, request=request)
        if request.url.host == "api.bilibili.com" and request.url.path == "/x/v3/fav/resource/list":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "has_more": False,
                        "medias": [
                            {
                                "bvid": "BV1aa411c7mD",
                                "title": "High fav ratio Bili",
                                "intro": "Great robotics demo",
                                "pubtime": now_ts,
                                "cnt_info": {"play": 1000, "collect": 100},
                            },
                            {
                                "bvid": "BV1bb411c7mD",
                                "title": "Low fav ratio Bili",
                                "intro": "Filtered out video",
                                "pubtime": now_ts,
                                "cnt_info": {"play": 1000, "collect": 10},
                            },
                        ],
                    },
                },
                request=request,
            )
        if request.url.host == "api.bilibili.com" and request.url.path == "/x/space/wbi/arc/search":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "page": {"count": 1},
                        "list": {
                            "vlist": [
                                {
                                    "bvid": "BV1cc411c7mD",
                                    "title": "UP Space Video",
                                    "description": "From space feed",
                                    "created": now_ts,
                                    "play": 500,
                                }
                            ]
                        },
                    },
                },
                request=request,
            )
        return httpx.Response(404, request=request)

    service, repository, client = create_application(settings=settings, initialize=True)
    await client.client.aclose()
    client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    try:
        wb = service.workbench  # type: ignore[attr-defined]
        result = await wb.sync_subscriptions(days=2, limit_per_feed=10)
        assert result["status"] == "partial"
        assert result["stats"]["feeds_attempted"] == 6
        assert result["stats"]["feeds_succeeded"] == 5
        assert result["stats"]["feeds_failed"] == 1
        assert result["stats"]["fetched"] == 5
        assert result["stats"]["new_items"] == 5
        assert result["stats"]["new_sources"] == 5
        # RSS and Podcast entries carry full_text -> L1 artifacts auto-persisted!
        assert result["stats"]["artifacts_persisted"] >= 2

        assert repository.get_source("bilibili_video", "BV1aa411c7mD") is not None
        assert repository.get_source("bilibili_video", "BV1bb411c7mD") is None
        assert repository.get_source("bilibili_video", "BV1cc411c7mD") is not None
        assert repository.get_source("youtube_video", "dQw4w9WgXcQ") is not None
        with repository.database.read() as conn:
            rss_source_id = int(
                conn.execute(
                    "SELECT id FROM sources WHERE source_type = 'rss_entry' LIMIT 1"
                ).fetchone()[0]
            )
        assert wb.get_artifact_outline(rss_source_id)["artifact_type"] == "full_text"

        warning_codes = {w["code"] for w in result["warnings"]}
        assert "UPSTREAM_UNAVAILABLE" in warning_codes
        assert "MISSING_SUBSCRIPTION_TARGET" in warning_codes

        # MCP tool registration + annotations + execution.
        server = create_server(service, profile="standard", workbench_enabled=True)
        listed = {t.name: t for t in await server.list_tools()}
        assert "workbench_sync_subscriptions" in listed
        ann = listed["workbench_sync_subscriptions"].annotations
        assert (
            ann.read_only_hint,
            ann.destructive_hint,
            ann.idempotent_hint,
            ann.open_world_hint,
        ) == (False, False, True, True)
        mcp_sync = await server.call_tool(
            "workbench_sync_subscriptions",
            {"days": 2, "kinds": ["rss"], "limit_per_feed": 5},
        )
        assert mcp_sync.structured_content["ok"] is True
        assert mcp_sync.structured_content["data"]["status"] == "partial"
        # Re-sync is idempotent (no duplicate items created).
        assert mcp_sync.structured_content["data"]["stats"]["new_items"] == 0
    finally:
        await client.aclose()


def test_workbench_cli_sync_round_trip(tmp_path: Path, monkeypatch, capsys) -> None:
    from email.utils import format_datetime

    home = tmp_path / "cli-sync-wb"
    home.mkdir(mode=0o700)
    (home / "subscriptions.toml").write_text(
        """
[[podcast]]
name = "Deep Dive Pod"
tier = 2
url = "https://pod.example.org/rss.xml"
enabled = true
""",
        encoding="utf-8",
    )
    now_rfc = format_datetime(datetime.now(UTC))
    pod_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Deep Dive Pod</title>
<item>
  <guid>pod-ep-cli</guid>
  <title>CLI Podcast Ep 1</title>
  <link>https://pod.example.org/ep/cli</link>
  <description>CLI sync verification episode.</description>
  <enclosure url="https://pod.example.org/audio/cli.mp3" type="audio/mpeg" length="12345"/>
  <pubDate>{now_rfc}</pubDate>
</item>
</channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "pod.example.org":
            return httpx.Response(200, text=pod_xml, request=request)
        return httpx.Response(404, request=request)

    real_create_app = cli.create_application

    def patched_create_app(**kwargs):
        s, r, c = real_create_app(**kwargs)
        c.client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=False
        )
        return s, r, c

    monkeypatch.setattr(cli, "create_application", patched_create_app)
    monkeypatch.setenv("INFO_DESK_HOME", str(home))
    monkeypatch.setattr(
        sys,
        "argv",
        ["info-desk", "workbench", "sync", "--days", "2", "--kind", "podcast", "--limit-per-feed", "5"],
    )
    cli.main()
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["status"] == "success"
    assert cli_out["stats"]["feeds_attempted"] == 1
    assert cli_out["stats"]["fetched"] == 1
    assert cli_out["stats"]["new_items"] == 1

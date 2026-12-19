from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from info_desk.storage.repository import Repository
from info_desk.storage.sqlite import Database
from info_desk.workbench.artifacts import (
    ArtifactRepository,
    TranscriptSegment,
    build_artifact_outline,
    build_timestamp_link,
    format_timestamp,
    query_artifact_chunks,
)
from info_desk.workbench.schema import ensure_workbench_schema


def _expected_tables() -> set[str]:
    return {
        "source_artifacts",
        "enrichment_jobs",
        "story_clusters",
        "story_cluster_items",
        "briefings",
        "curation_feedback",
    }


def test_ensure_workbench_schema_idempotent_and_constraints() -> None:
    conn = sqlite3.connect(":memory:")
    caps_first = ensure_workbench_schema(conn)
    caps_second = ensure_workbench_schema(conn)
    assert caps_first == caps_second
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    assert _expected_tables().issubset(tables)

    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO source_artifacts (
                source_id, artifact_type, format, content_text, created_at, updated_at
            ) VALUES (1, 'invalid_type', 'text', 'x', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
            """
        )

    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO curation_feedback (item_id, signal, created_at)
            VALUES (1, 'bogus', '2026-01-01T00:00:00Z')
            """
        )
    conn.close()


def test_workbench_schema_coexists_with_core_repository(tmp_path: Path) -> None:
    db = Database(tmp_path / "intel.db")
    repo = Repository(db)
    repo.initialize()
    with db.transaction() as conn:
        caps = ensure_workbench_schema(conn)
        assert isinstance(caps["fts5"], bool)
        art_repo = ArtifactRepository(conn)
        art = art_repo.upsert_artifact(
            source_id=42,
            artifact_type="transcript",
            format="json_segments",
            content_text="Embodied robotics VLA evaluation with baseline comparison.",
            generator="subtitle_passthrough",
        )
        assert art["source_id"] == 42


def test_format_timestamp_and_deep_links() -> None:
    assert format_timestamp(0) == "00:00"
    assert format_timestamp(125.9) == "02:05"
    assert format_timestamp(3723) == "01:02:03"

    assert (
        build_timestamp_link("https://www.youtube.com/watch?v=abc123", 95)
        == "https://www.youtube.com/watch?v=abc123&t=95"
    )
    assert (
        build_timestamp_link("https://youtu.be/abc123?si=xyz", 42)
        == "https://youtu.be/abc123?si=xyz&t=42"
    )
    assert (
        build_timestamp_link("https://www.bilibili.com/video/BV1xx411c7mD", 180)
        == "https://www.bilibili.com/video/BV1xx411c7mD?t=180"
    )
    assert (
        build_timestamp_link("https://example.org/post", 30)
        == "https://example.org/post#t=30"
    )
    assert build_timestamp_link("javascript:alert(1)", 10) is None
    assert build_timestamp_link(None, 10) is None


def test_build_artifact_outline_respects_max_chapters_and_extracts_metadata() -> None:
    segments = [
        TranscriptSegment(
            start=float(i * 120),
            duration=110.0,
            text=(
                f"Chapter discussion about VLA robotics policy at step {i}. "
                "See https://github.com/org/vla-repo for code."
                if i == 0
                else f"我们继续讨论具身智能与机器人控制实验结果 {i}。"
            ),
            speaker="Alice" if i % 2 == 0 else "Bob",
        )
        for i in range(40)
    ]
    outline = build_artifact_outline(
        segments,
        title="Long Robotics Talk",
        max_chapters=8,
        chapter_window_sec=300.0,
    )
    assert outline.title == "Long Robotics Talk"
    assert 1 <= len(outline.chapters) <= 8
    assert outline.speakers == ["Alice", "Bob"]
    assert "https://github.com/org/vla-repo" in outline.extracted_urls
    assert outline.total_duration_sec > 4000
    assert outline.char_count > 100
    assert build_artifact_outline([], title="Empty").chapters == []


def test_query_artifact_chunks_bilingual_time_filter_and_bounds() -> None:
    segments = [
        {"start": 0.0, "duration": 20.0, "text": "Intro to diffusion policy benchmarks.", "speaker": "Host"},
        {"start": 100.0, "duration": 25.0, "text": "今天我们深入讲解具身智能与VLA模型的泛化能力。"},
        {"start": 220.0, "duration": 30.0, "text": "Hardware evaluation on Franka robot arm with ablation."},
        {"start": 400.0, "duration": 30.0, "text": "x" * 2600},
    ]

    zh_chunks = query_artifact_chunks(
        segments,
        query="具身智能 VLA",
        base_url="https://www.bilibili.com/video/BV1test",
        limit=3,
    )
    assert len(zh_chunks) == 1
    assert zh_chunks[0].deep_link == "https://www.bilibili.com/video/BV1test?t=100"
    assert zh_chunks[0].score > 0

    en_chunks = query_artifact_chunks(
        segments,
        query="Franka ablation",
        start_sec=180.0,
        end_sec=300.0,
        base_url="https://www.youtube.com/watch?v=vid1",
    )
    assert len(en_chunks) == 1
    assert en_chunks[0].deep_link == "https://www.youtube.com/watch?v=vid1&t=220"

    bounded = query_artifact_chunks(segments, start_sec=350.0, max_chars_per_chunk=500, limit=10)
    assert len(bounded) >= 5
    assert all(len(chunk.text) <= 500 for chunk in bounded)

    assert query_artifact_chunks(segments, query="nonexistent-token-xyz") == []
    assert query_artifact_chunks(segments, limit=0) == []


def test_artifact_repository_crud_and_bilingual_search() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    repo = ArtifactRepository(conn)

    first = repo.upsert_artifact(
        1,
        "transcript",
        format="json_segments",
        content_text="Vision-language-action manipulation on real hardware.",
        language="en",
        outline=build_artifact_outline([{"start": 0.0, "duration": 5.0, "text": "hello world"}]),
        generator="subtitle_passthrough",
        timestamp="2026-01-01T00:00:00Z",
    )
    updated = repo.upsert_artifact(
        1,
        "transcript",
        format="json_segments",
        content_text="Updated diffusion policy evaluation with robotic arm.",
        language="en",
        generator="local_asr:faster_whisper",
        timestamp="2026-01-02T00:00:00Z",
    )
    assert updated["created_at"] == first["created_at"]
    assert updated["updated_at"] == "2026-01-02T00:00:00Z"
    assert updated["content_hash"] != first["content_hash"]

    repo.upsert_artifact(
        2,
        "ocr",
        format="markdown",
        content_text="实测具身智能机器人抓取成功率提升显著，附开源代码。",
        language="zh",
        generator="xhs_normalizer",
    )

    assert len(repo.list_artifacts(1)) == 1
    assert repo.search_artifacts("diffusion policy")[0]["source_id"] == 1
    assert repo.search_artifacts("具身智能")[0]["source_id"] == 2
    assert repo.search_artifacts("抓取")[0]["source_id"] == 2
    assert repo.search_artifacts("diffusion", artifact_type="ocr") == []

    assert repo.delete_artifact(1, "transcript") is True
    assert repo.get_artifact(1, "transcript") is None
    assert repo.search_artifacts("diffusion policy") == []
    conn.close()


def test_enrichment_jobs_lifecycle_and_exponential_backoff() -> None:
    conn = sqlite3.connect(":memory:")
    repo = ArtifactRepository(conn)

    j_low = repo.enqueue_job(10, "asr", priority=80, timestamp="2026-01-01T00:00:00Z")
    j_high = repo.enqueue_job(11, "subtitle", priority=10, timestamp="2026-01-01T00:00:00Z")
    # Re-enqueue with higher priority (smaller number) lowers priority value
    j_low_again = repo.enqueue_job(10, "asr", priority=5, timestamp="2026-01-01T00:00:05Z")
    assert j_low_again["id"] == j_low["id"]
    assert j_low_again["priority"] == 5

    claimed = repo.claim_jobs(limit=5, now="2026-01-01T00:01:00Z")
    assert [j["id"] for j in claimed] == [j_low["id"], j_high["id"]]
    assert all(j["status"] == "running" and j["attempts"] == 1 for j in claimed)

    done = repo.complete_job(j_high["id"], now="2026-01-01T00:01:10Z")
    assert done is not None and done["status"] == "done"

    failed_1 = repo.fail_job(
        j_low["id"],
        error_code="ASR_TIMEOUT",
        error_message="timed out",
        max_attempts=3,
        base_backoff_sec=60.0,
        now="2026-01-01T00:02:00Z",
    )
    assert failed_1 is not None
    assert failed_1["status"] == "failed"
    assert failed_1["next_retry_at"] == "2026-01-01T00:03:00Z"

    # Not yet due
    assert repo.claim_jobs(now="2026-01-01T00:02:30Z") == []
    # Now due -> attempts becomes 2
    reclaimed = repo.claim_jobs(now="2026-01-01T00:03:00Z")
    assert len(reclaimed) == 1 and reclaimed[0]["attempts"] == 2

    failed_2 = repo.fail_job(
        j_low["id"],
        error_code="ASR_TIMEOUT",
        error_message="timed out again",
        max_attempts=3,
        base_backoff_sec=60.0,
        now="2026-01-01T00:03:00Z",
    )
    assert failed_2 is not None
    assert failed_2["next_retry_at"] == "2026-01-01T00:05:00Z"

    # Re-claim for 3rd and final attempt
    repo.claim_jobs(now="2026-01-01T00:05:00Z")
    failed_3 = repo.fail_job(
        j_low["id"],
        error_code="ASR_TIMEOUT",
        error_message="terminal",
        max_attempts=3,
        base_backoff_sec=60.0,
        now="2026-01-01T00:05:00Z",
    )
    assert failed_3 is not None
    assert failed_3["next_retry_at"] is None
    assert repo.claim_jobs(now="2026-01-02T00:00:00Z") == []
    conn.close()

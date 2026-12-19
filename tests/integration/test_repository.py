from __future__ import annotations

import sqlite3
from dataclasses import replace

import pytest

from info_desk.resolver import IdentityResolver
from info_desk.sources.base import CandidateSource


def test_automatic_observation_is_idempotent_and_only_material_changes_update_item(repository) -> None:
    resolver = IdentityResolver(repository)
    candidate = CandidateSource(
        source_type="arxiv",
        source_uid="2601.00100",
        external_id="2601.00100",
        url="https://arxiv.org/abs/2601.00100",
        title="Original title",
        description="Original abstract",
    )
    with repository.transaction() as connection:
        result = resolver.ingest_candidate(
            candidate, conn=connection, now="2026-01-01T00:00:00Z", run_id=None
        )
    initial = repository.get_item(result.item_id)

    with repository.transaction() as connection:
        resolver.ingest_candidate(
            candidate, conn=connection, now="2026-01-02T00:00:00Z", run_id=None
        )
    repeated = repository.get_item(result.item_id)

    assert repeated["last_seen_at"] == "2026-01-02T00:00:00Z"
    assert repeated["updated_at"] == initial["updated_at"]
    assert repeated["revision"] == initial["revision"]
    assert len(repository.list_events(after_id=0, limit=20)["events"]) == 1

    changed = replace(candidate, title="Revised title")
    with repository.transaction() as connection:
        resolver.ingest_candidate(
            changed, conn=connection, now="2026-01-03T00:00:00Z", run_id=None
        )
    material = repository.get_item(result.item_id)

    assert material["title"] == "Revised title"
    assert material["updated_at"] == "2026-01-03T00:00:00Z"
    assert material["revision"] == repeated["revision"]
    assert [event["event_type"] for event in repository.list_events(after_id=0, limit=20)["events"]] == [
        "discovered",
        "content_changed",
    ]


def test_last_checked_at_changes_only_when_an_inspection_is_recorded(repository) -> None:
    candidate = {
        "source_type": "github_repo",
        "source_uid": "201",
        "external_id": "owner/repo",
        "url": "https://github.com/owner/repo",
        "title": "owner/repo",
        "metadata": {},
    }
    with repository.transaction() as connection:
        item_id = repository.create_item({"title": "owner/repo"}, now="2026-01-01T00:00:00Z", conn=connection)
        source_id, _ = repository.upsert_source(item_id, candidate, now="2026-01-01T00:00:00Z", conn=connection)
    repository.upsert_source(item_id, candidate, now="2026-01-02T00:00:00Z")
    unchecked = repository.get_source("github_repo", "201")
    assert unchecked["last_checked_at"] is None

    inspected = {**candidate, "last_checked_at": "2026-01-03T00:00:00Z"}
    repository.upsert_source(item_id, inspected, now="2026-01-03T00:00:00Z")
    repeated = repository.upsert_source(item_id, candidate, now="2026-01-04T00:00:00Z")
    source = repository.get_source("github_repo", "201")

    assert repeated == (source_id, False)
    assert source["last_checked_at"] == "2026-01-03T00:00:00Z"


def test_github_rename_updates_external_id_without_changing_stable_identity(repository) -> None:
    with repository.transaction() as connection:
        item_id = repository.create_item({"title": "old/repo"}, now="2026-01-01T00:00:00Z", conn=connection)
        repository.upsert_source(
            item_id,
            {
                "source_type": "github_repo",
                "source_uid": "777",
                "external_id": "old/repo",
                "url": "https://github.com/old/repo",
                "title": "old/repo",
            },
            now="2026-01-01T00:00:00Z",
            conn=connection,
        )
    repository.upsert_source(
        item_id,
        {
            "source_type": "github_repo",
            "source_uid": "777",
            "external_id": "new/repo",
            "url": "https://github.com/new/repo",
            "title": "new/repo",
        },
        now="2026-01-02T00:00:00Z",
    )

    source = repository.get_source("github_repo", "777")
    assert source["external_id"] == "new/repo"
    assert source["item_id"] == item_id
    assert repository.get_source_by_external_id("github_repo", "old/repo") is None


def test_event_source_snapshot_survives_github_rename_and_consumer_cursors(repository) -> None:
    resolver = IdentityResolver(repository)
    candidate = CandidateSource(
        source_type="github_repo",
        source_uid="778",
        external_id="old/name",
        url="https://github.com/old/name",
        title="old/name",
    )
    with repository.transaction() as connection:
        result = resolver.ingest_candidate(
            candidate, conn=connection, now="2026-01-01T00:00:00Z", run_id=None
        )
    repository.upsert_source(
        result.item_id,
        {
            **candidate.to_dict(),
            "external_id": "new/name",
            "url": "https://github.com/new/name",
            "title": "new/name",
        },
        now="2026-01-02T00:00:00Z",
    )

    consumer_a = repository.list_events(after_id=0, limit=1)
    consumer_b = repository.list_events(after_id=0, limit=1)

    assert consumer_a == consumer_b
    assert consumer_a["events"][0]["source"]["external_id"] == "old/name"
    assert consumer_a["events"][0]["source"]["url"] == "https://github.com/old/name"
    assert repository.get_source("github_repo", "778")["external_id"] == "new/name"


def test_sync_coverage_advances_only_through_a_contiguous_complete_prefix(repository) -> None:
    job_key = "coverage-prefix"
    start = "2026-01-01T00:00:00Z"
    split = "2026-01-02T00:00:00Z"
    end = "2026-01-03T00:00:00Z"
    left_id = repository.enqueue_sync_segment(job_key, start, split)
    repository.enqueue_sync_segment(job_key, split, end)
    repository.complete_sync_segment(left_id)

    assert repository.contiguous_sync_coverage(job_key, start, end) == split

    right_id = repository.list_sync_segments(job_key)[0]["id"]
    repository.complete_sync_segment(right_id)
    assert repository.contiguous_sync_coverage(job_key, start, end) == end


def test_provider_cursor_and_segment_completion_share_one_transaction(repository) -> None:
    job_key = "cursor-atomicity"
    repository.upsert_sync_state(job_key, "cursor_feed", {}, now="2026-01-01T00:00:00Z")
    segment_id = repository.enqueue_sync_segment(
        job_key, "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"
    )
    with repository.transaction() as connection:
        connection.execute(
            """CREATE TRIGGER reject_segment_completion
               BEFORE UPDATE OF status ON sync_segments
               BEGIN SELECT RAISE(ABORT, 'injected completion failure'); END"""
        )

    with pytest.raises(sqlite3.IntegrityError, match="injected completion failure"):
        repository.complete_sync_segment(segment_id, provider_cursor="opaque-cursor")

    assert repository.get_sync_state(job_key)["provider_cursor"] is None
    assert repository.list_sync_segments(job_key)[0]["id"] == segment_id


def test_fts5_trigram_search_chinese_mixed_and_no_like_scan(repository) -> None:
    with repository.database.read() as connection:
        assert repository._has_fts(connection) is True
        assert repository._has_fts_trigram(connection) is True

    with repository.transaction() as connection:
        zh_id = repository.create_item(
            {"title": "具身智能与双臂机器人操作", "summary": "视觉语言动作模型评测"},
            now="2026-01-01T00:00:00Z",
            conn=connection,
        )
        mixed_id = repository.create_item(
            {"title": "VLM机器人抓取综述", "summary": "Diffusion Policy实战"},
            now="2026-01-02T00:00:00Z",
            conn=connection,
        )

    # Multi-char Chinese and mixed queries route purely to FTS5 without LIKE scans.
    zh_clause, _ = repository._build_keyword_clause(
        "具身智能", has_fts=True, has_trigram=True
    )
    assert "items_fts_trigram" in zh_clause
    assert "LIKE" not in zh_clause

    en_clause, _ = repository._build_keyword_clause(
        "Diffusion Policy", has_fts=True, has_trigram=True
    )
    assert "items_fts " in en_clause
    assert "LIKE" not in en_clause

    mixed_clause, _ = repository._build_keyword_clause(
        "VLM 机器人", has_fts=True, has_trigram=True
    )
    assert "items_fts_trigram" in mixed_clause
    assert "LIKE" not in mixed_clause

    # Short (<3 char) CJK query falls back to LIKE.
    short_clause, _ = repository._build_keyword_clause(
        "视觉", has_fts=True, has_trigram=True
    )
    assert "LIKE" in short_clause

    assert [row["item_id"] for row in repository.search_items(keyword="双臂机器人")] == [zh_id]
    assert [row["item_id"] for row in repository.search_items(keyword="VLM机器人")] == [mixed_id]
    assert [row["item_id"] for row in repository.search_items(keyword="VLM 机器人")] == [mixed_id]
    assert [row["item_id"] for row in repository.search_items(keyword="视觉")] == [zh_id]

    # Verify update and delete triggers keep items_fts_trigram in sync.
    repository.update_item(
        zh_id, 0, {"notes": "新增强化学习笔记"}, now="2026-01-03T00:00:00Z"
    )
    assert [row["item_id"] for row in repository.search_items(keyword="强化学习")] == [zh_id]

    with repository.transaction() as connection:
        connection.execute("DELETE FROM items WHERE id = ?", (zh_id,))
    assert repository.search_items(keyword="双臂机器人") == []
    assert repository.search_items(keyword="强化学习") == []


def test_migrate_creates_trigram_on_existing_v3_db_and_handles_missing_tokenizer(
    tmp_path,
) -> None:
    from info_desk.storage.migrations import _ensure_fts_table, migrate

    db_path = tmp_path / "existing.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        migrate(conn)
        conn.execute("INSERT INTO items (title, first_seen_at, last_seen_at, updated_at) VALUES (?, ?, ?, ?)",
                     ("人形机器人控制", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
        conn.execute("DROP TABLE items_fts_trigram")
        conn.execute("DROP TRIGGER IF EXISTS items_fts_trigram_insert")
        conn.execute("DROP TRIGGER IF EXISTS items_fts_trigram_delete")
        conn.execute("DROP TRIGGER IF EXISTS items_fts_trigram_update")
        conn.commit()

        # Re-running migrate on schema v3 rebuilds the missing trigram table.
        migrate(conn)
        rows = conn.execute(
            "SELECT rowid FROM items_fts_trigram WHERE items_fts_trigram MATCH ?",
            ('"人形机器人"',),
        ).fetchall()
        assert len(rows) == 1

        # Graceful SAVEPOINT rollback when trigram tokenizer is unavailable.
        conn.execute("DROP TABLE items_fts_trigram")
        conn.execute("DROP TRIGGER IF EXISTS items_fts_trigram_insert")
        conn.execute("DROP TRIGGER IF EXISTS items_fts_trigram_delete")
        conn.execute("DROP TRIGGER IF EXISTS items_fts_trigram_update")
        _ensure_fts_table(
            conn,
            table_name="items_fts_trigram",
            savepoint_name="fts_trigram_setup",
            create_sql=(
                "CREATE VIRTUAL TABLE items_fts_trigram USING fts5(title, summary, notes, "
                "tokenize='nonexistent_trigram_tokenizer')"
            ),
            error_tokens=("fts5", "no such module", "trigram", "no such tokenizer"),
        )
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='items_fts_trigram'"
        ).fetchone()
        assert exists is None
    finally:
        conn.close()

"""Idempotent SQLite schema for the Personal Agent-Native Intelligence Workbench."""

from __future__ import annotations

import sqlite3

WORKBENCH_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS source_artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL,
    artifact_type TEXT NOT NULL CHECK (
        artifact_type IN ('transcript', 'ocr', 'full_text', 'outline', 'keyframes', 'summary')
    ),
    language TEXT,
    format TEXT NOT NULL CHECK (format IN ('text', 'json_segments', 'markdown')),
    content_text TEXT NOT NULL DEFAULT '',
    outline_json TEXT,
    storage_path TEXT,
    generator TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (source_id, artifact_type)
);

CREATE INDEX IF NOT EXISTS idx_source_artifacts_source
    ON source_artifacts(source_id, artifact_type);

CREATE TABLE IF NOT EXISTS enrichment_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL,
    stage TEXT NOT NULL CHECK (stage IN ('subtitle', 'asr', 'ocr', 'full_text', 'outline')),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'done', 'failed', 'skipped')),
    priority INTEGER NOT NULL DEFAULT 50,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_retry_at TEXT,
    last_error_code TEXT,
    last_error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (source_id, stage)
);

CREATE INDEX IF NOT EXISTS idx_enrichment_jobs_queue
    ON enrichment_jobs(status, priority, next_retry_at, id);

CREATE TABLE IF NOT EXISTS story_clusters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cluster_key TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    signal_score REAL NOT NULL DEFAULT 0.0,
    source_count INTEGER NOT NULL DEFAULT 0,
    tier_mask TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    first_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_story_clusters_active
    ON story_clusters(status, signal_score DESC, updated_at DESC);

CREATE TABLE IF NOT EXISTS story_cluster_items (
    cluster_id INTEGER NOT NULL REFERENCES story_clusters(id) ON DELETE CASCADE,
    item_id INTEGER NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('primary', 'supporting', 'analysis', 'field_signal')),
    score REAL NOT NULL DEFAULT 0.0,
    added_at TEXT NOT NULL,
    PRIMARY KEY (cluster_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_story_cluster_items_item
    ON story_cluster_items(item_id);

CREATE TABLE IF NOT EXISTS briefings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period TEXT NOT NULL CHECK (period IN ('daily', 'weekly', 'topic')),
    title TEXT NOT NULL,
    window_start TEXT,
    window_end TEXT,
    content_md TEXT NOT NULL DEFAULT '',
    item_decisions_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_briefings_period
    ON briefings(period, created_at DESC);

CREATE TABLE IF NOT EXISTS curation_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    signal TEXT NOT NULL CHECK (signal IN ('boost', 'mute', 'learn', 'test', 'watch', 'skip')),
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_curation_feedback_item
    ON curation_feedback(item_id, created_at DESC);
"""


def _execute_statements(conn: sqlite3.Connection, sql: str) -> None:
    """Execute SQL statements without triggers from executescript() implicit commits."""
    statement = ""
    for line in sql.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            if statement.strip():
                conn.execute(statement)
            statement = ""
    if statement.strip():
        raise sqlite3.OperationalError("Incomplete SQL statement in workbench schema")


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _ensure_artifacts_fts(conn: sqlite3.Connection) -> bool:
    if _table_exists(conn, "artifacts_fts"):
        return True
    conn.execute("SAVEPOINT artifacts_fts_setup")
    try:
        statements = (
            (
                "CREATE VIRTUAL TABLE artifacts_fts USING fts5("
                "content_text, content='source_artifacts', content_rowid='id')"
            ),
            """
            CREATE TRIGGER artifacts_fts_insert AFTER INSERT ON source_artifacts BEGIN
                INSERT INTO artifacts_fts(rowid, content_text)
                VALUES (new.id, new.content_text);
            END
            """,
            """
            CREATE TRIGGER artifacts_fts_delete AFTER DELETE ON source_artifacts BEGIN
                INSERT INTO artifacts_fts(artifacts_fts, rowid, content_text)
                VALUES ('delete', old.id, old.content_text);
            END
            """,
            """
            CREATE TRIGGER artifacts_fts_update
            AFTER UPDATE OF content_text ON source_artifacts BEGIN
                INSERT INTO artifacts_fts(artifacts_fts, rowid, content_text)
                VALUES ('delete', old.id, old.content_text);
                INSERT INTO artifacts_fts(rowid, content_text)
                VALUES (new.id, new.content_text);
            END
            """,
            "INSERT INTO artifacts_fts(artifacts_fts) VALUES ('rebuild')",
        )
        for stmt in statements:
            conn.execute(stmt)
        conn.execute("RELEASE SAVEPOINT artifacts_fts_setup")
        return True
    except sqlite3.OperationalError as exc:
        conn.execute("ROLLBACK TO SAVEPOINT artifacts_fts_setup")
        conn.execute("RELEASE SAVEPOINT artifacts_fts_setup")
        msg = str(exc).lower()
        if "fts5" not in msg and "no such module" not in msg:
            raise
        return False


def _ensure_artifacts_fts_trigram(conn: sqlite3.Connection) -> bool:
    if _table_exists(conn, "artifacts_fts_trigram"):
        return True
    conn.execute("SAVEPOINT artifacts_fts_trigram_setup")
    try:
        statements = (
            (
                "CREATE VIRTUAL TABLE artifacts_fts_trigram USING fts5("
                "content_text, content='source_artifacts', content_rowid='id', "
                "tokenize='trigram')"
            ),
            """
            CREATE TRIGGER artifacts_fts_trigram_insert AFTER INSERT ON source_artifacts BEGIN
                INSERT INTO artifacts_fts_trigram(rowid, content_text)
                VALUES (new.id, new.content_text);
            END
            """,
            """
            CREATE TRIGGER artifacts_fts_trigram_delete AFTER DELETE ON source_artifacts BEGIN
                INSERT INTO artifacts_fts_trigram(artifacts_fts_trigram, rowid, content_text)
                VALUES ('delete', old.id, old.content_text);
            END
            """,
            """
            CREATE TRIGGER artifacts_fts_trigram_update
            AFTER UPDATE OF content_text ON source_artifacts BEGIN
                INSERT INTO artifacts_fts_trigram(artifacts_fts_trigram, rowid, content_text)
                VALUES ('delete', old.id, old.content_text);
                INSERT INTO artifacts_fts_trigram(rowid, content_text)
                VALUES (new.id, new.content_text);
            END
            """,
            "INSERT INTO artifacts_fts_trigram(artifacts_fts_trigram) VALUES ('rebuild')",
        )
        for stmt in statements:
            conn.execute(stmt)
        conn.execute("RELEASE SAVEPOINT artifacts_fts_trigram_setup")
        return True
    except sqlite3.OperationalError as exc:
        conn.execute("ROLLBACK TO SAVEPOINT artifacts_fts_trigram_setup")
        conn.execute("RELEASE SAVEPOINT artifacts_fts_trigram_setup")
        msg = str(exc).lower()
        if "fts5" not in msg and "trigram" not in msg and "no such module" not in msg:
            raise
        return False


def ensure_workbench_schema(conn: sqlite3.Connection) -> dict[str, bool]:
    """Ensure all workbench tables, indexes, and optional FTS5 indexes exist."""
    _execute_statements(conn, WORKBENCH_SCHEMA_SQL)
    fts5 = _ensure_artifacts_fts(conn)
    trigram = _ensure_artifacts_fts_trigram(conn) if fts5 else False
    return {"fts5": fts5, "trigram": trigram}

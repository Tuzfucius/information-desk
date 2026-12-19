-- Schema v4: Personal Agent-Native Intelligence Workbench tables and indexes.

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

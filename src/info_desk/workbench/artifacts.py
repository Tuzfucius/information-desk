"""Progressive disclosure engine and SQLite repository for source artifacts."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from pydantic import BaseModel, Field

from info_desk.sources.base import now_utc
from info_desk.workbench.schema import ensure_workbench_schema

ArtifactType = Literal["transcript", "ocr", "full_text", "outline", "keyframes", "summary"]
ArtifactFormat = Literal["text", "json_segments", "markdown"]
EnrichmentStage = Literal["subtitle", "asr", "ocr", "full_text", "outline"]
EnrichmentStatus = Literal["pending", "running", "done", "failed", "skipped"]

_URL_RE = re.compile(r"https?://[^\s<>()\[\]\"'，。！？；：、]+")
_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./+-]*")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
_HAS_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")

_EN_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "do", "for", "from",
    "get", "got", "has", "have", "he", "her", "here", "his", "how", "i", "if", "in",
    "into", "is", "it", "its", "just", "like", "me", "more", "my", "no", "not", "now",
    "of", "on", "one", "or", "our", "out", "she", "so", "some", "that", "the", "their",
    "them", "then", "there", "these", "they", "this", "to", "too", "up", "us", "very",
    "was", "we", "were", "what", "when", "which", "who", "will", "with", "you", "your",
})

_ZH_STOPWORDS = frozenset({
    "我们", "你们", "他们", "这个", "那个", "一个", "一些", "因为", "所以", "如果",
    "但是", "然后", "就是", "还是", "或者", "非常", "可以", "可能", "需要", "已经",
    "没有", "不是", "这样", "那样", "这里", "那里", "什么", "怎么", "为什么", "大家",
    "今天", "现在", "时候", "觉得", "进行", "通过", "以及", "关于", "对于", "来说",
})

_TIMESTAMP_HOSTS = (
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "bilibili.com",
    "www.bilibili.com",
    "m.bilibili.com",
    "b23.tv",
)


class TranscriptSegment(BaseModel):
    """A single timestamped segment from subtitles, ASR, or chunked text."""

    start: float = Field(ge=0.0)
    duration: float = Field(default=0.0, ge=0.0)
    text: str
    speaker: str | None = None

    @property
    def end(self) -> float:
        return self.start + self.duration


class OutlineChapter(BaseModel):
    """Compact chapter summary inside an ArtifactOutline."""

    start: float
    end: float
    timestamp_label: str
    preview: str
    keywords: list[str] = Field(default_factory=list)


class ArtifactOutline(BaseModel):
    """Bounded high-level map for progressive disclosure of long artifacts."""

    title: str = ""
    chapters: list[OutlineChapter] = Field(default_factory=list)
    total_duration_sec: float = 0.0
    char_count: int = 0
    speakers: list[str] = Field(default_factory=list)
    extracted_urls: list[str] = Field(default_factory=list)


class ArtifactChunk(BaseModel):
    """A bounded readable passage returned from progressive disclosure queries."""

    start: float
    end: float
    timestamp_label: str
    text: str
    score: float = 0.0
    deep_link: str | None = None
    speakers: list[str] = Field(default_factory=list)


def format_timestamp(seconds: float) -> str:
    """Format seconds as MM:SS or HH:MM:SS."""
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def build_timestamp_link(base_url: str | None, start_sec: float) -> str | None:
    """Attach a safe timestamp deep link (?t=<sec> for YouTube/Bilibili)."""
    if not base_url:
        return None
    stripped = base_url.strip()
    if not stripped:
        return None
    parsed = urlparse(stripped)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    sec = max(0, int(start_sec))
    host = parsed.netloc.lower().split(":", 1)[0]
    if host in _TIMESTAMP_HOSTS:
        params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "t"]
        params.append(("t", str(sec)))
        return urlunparse(parsed._replace(query=urlencode(params)))
    return urlunparse(parsed._replace(fragment=f"t={sec}"))


def _coerce_segments(
    segments: Sequence[TranscriptSegment | dict[str, Any]],
) -> list[TranscriptSegment]:
    coerced: list[TranscriptSegment] = []
    for raw in segments:
        seg = raw if isinstance(raw, TranscriptSegment) else TranscriptSegment.model_validate(raw)
        cleaned_text = re.sub(r"\s+", " ", seg.text).strip()
        if not cleaned_text:
            continue
        coerced.append(
            TranscriptSegment(
                start=float(seg.start),
                duration=float(seg.duration),
                text=cleaned_text,
                speaker=seg.speaker.strip() if seg.speaker else None,
            )
        )
    coerced.sort(key=lambda item: (item.start, item.end))
    return coerced


def _extract_urls(texts: Sequence[str], *, limit: int = 20) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for text in texts:
        for match in _URL_RE.findall(text):
            url = match.rstrip(".,;:!?)")
            parsed = urlparse(url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                continue
            if url not in seen:
                urls.append(url)
                seen.add(url)
                if len(urls) >= limit:
                    return urls
    return urls


def _extract_keywords(text: str, *, limit: int = 5) -> list[str]:
    counts: Counter[str] = Counter()
    display: dict[str, str] = {}

    for word in _ASCII_WORD_RE.findall(text):
        low = word.lower().strip("._/+-")
        if len(low) < 2 or low in _EN_STOPWORDS or low.isdigit():
            continue
        counts[low] += 1
        display.setdefault(low, word if word.isupper() and len(word) <= 8 else low)

    for run in _CJK_RUN_RE.findall(text):
        if len(run) < 2:
            continue
        if len(run) <= 4:
            if run not in _ZH_STOPWORDS:
                counts[run] += 1
                display.setdefault(run, run)
        else:
            for idx in range(len(run) - 1):
                gram = run[idx : idx + 2]
                if gram not in _ZH_STOPWORDS:
                    counts[gram] += 1
                    display.setdefault(gram, gram)

    ranked = sorted(counts.items(), key=lambda pair: (-pair[1], -len(pair[0]), pair[0]))
    return [display[token] for token, _ in ranked[:limit]]


def _truncate_preview(text: str, max_chars: int = 120) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) <= max_chars:
        return compact
    return compact[: max_chars - 3].rstrip() + "..."


def build_artifact_outline(
    segments: Sequence[TranscriptSegment | dict[str, Any]],
    *,
    title: str = "",
    max_chapters: int = 12,
    chapter_window_sec: float = 300.0,
) -> ArtifactOutline:
    """Build a compact outline from timestamped segments for progressive disclosure."""
    coerced = _coerce_segments(segments)
    if not coerced:
        return ArtifactOutline(title=title.strip())

    max_ch = max(1, int(max_chapters))
    base_window = max(1.0, float(chapter_window_sec))
    first_start = coerced[0].start
    total_duration = max((seg.end for seg in coerced), default=0.0)
    span = max(0.0, total_duration - first_start)
    effective_window = max(base_window, math.ceil(span / max_ch) if span > 0 else base_window)

    char_count = sum(len(seg.text) for seg in coerced)
    speakers: list[str] = []
    seen_speakers: set[str] = set()
    for seg in coerced:
        if seg.speaker and seg.speaker not in seen_speakers:
            speakers.append(seg.speaker)
            seen_speakers.add(seg.speaker)

    extracted_urls = _extract_urls([seg.text for seg in coerced], limit=20)

    buckets: dict[int, list[TranscriptSegment]] = {}
    for seg in coerced:
        bucket_idx = int((seg.start - first_start) // effective_window)
        bucket_idx = min(bucket_idx, max_ch - 1)
        buckets.setdefault(bucket_idx, []).append(seg)

    chapters: list[OutlineChapter] = []
    for idx in sorted(buckets):
        group = buckets[idx]
        start = group[0].start
        end = max(seg.end for seg in group)
        joined = " ".join(seg.text for seg in group)
        chapters.append(
            OutlineChapter(
                start=round(start, 3),
                end=round(end, 3),
                timestamp_label=format_timestamp(start),
                preview=_truncate_preview(joined, max_chars=120),
                keywords=_extract_keywords(joined, limit=5),
            )
        )

    return ArtifactOutline(
        title=title.strip(),
        chapters=chapters,
        total_duration_sec=round(total_duration, 3),
        char_count=char_count,
        speakers=speakers,
        extracted_urls=extracted_urls,
    )


def _extract_query_terms(query: str) -> tuple[list[str], list[str]]:
    """Return (ascii_terms, cjk_terms) for bilingual scoring."""
    ascii_terms: list[str] = []
    for token in _ASCII_WORD_RE.findall(query):
        low = token.lower()
        if low not in _EN_STOPWORDS and low not in ascii_terms:
            ascii_terms.append(low)

    cjk_terms: list[str] = []
    for run in _CJK_RUN_RE.findall(query):
        if run not in cjk_terms:
            cjk_terms.append(run)
        if len(run) > 2:
            for idx in range(len(run) - 1):
                bigram = run[idx : idx + 2]
                if bigram not in _ZH_STOPWORDS and bigram not in cjk_terms:
                    cjk_terms.append(bigram)
    return ascii_terms, cjk_terms


def _score_chunk(text: str, ascii_terms: list[str], cjk_terms: list[str], raw_query: str) -> float:
    low = text.lower()
    score = 0.0
    raw_low = raw_query.strip().lower()
    if raw_low and len(raw_low) >= 2 and raw_low in low:
        score += 3.0

    for term in ascii_terms:
        count = low.count(term)
        if count:
            score += 1.0 + min(count - 1, 3) * 0.25

    for term in cjk_terms:
        count = text.count(term)
        if count:
            weight = 1.5 if len(term) >= 3 else 0.75
            score += weight + min(count - 1, 3) * 0.2

    return round(score, 4)


def _split_long_text(text: str, max_chars: int) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    parts: list[str] = []
    cursor = 0
    while cursor < len(text):
        end = min(len(text), cursor + max_chars)
        if end < len(text):
            split_at = max(text.rfind(" ", cursor, end), text.rfind("。", cursor, end))
            if split_at > cursor + max_chars // 2:
                end = split_at + 1
        chunk = text[cursor:end].strip()
        if chunk:
            parts.append(chunk)
        cursor = end
    return parts


def query_artifact_chunks(
    segments: Sequence[TranscriptSegment | dict[str, Any]],
    *,
    query: str | None = None,
    start_sec: float | None = None,
    end_sec: float | None = None,
    base_url: str | None = None,
    limit: int = 5,
    max_chars_per_chunk: int = 1200,
    max_gap_sec: float = 30.0,
) -> list[ArtifactChunk]:
    """Retrieve bounded, scored passages with clickable timestamp deep links."""
    if limit <= 0:
        return []
    max_chars = max(50, int(max_chars_per_chunk))
    coerced = _coerce_segments(segments)

    filtered: list[TranscriptSegment] = []
    for seg in coerced:
        if start_sec is not None and max(seg.end, seg.start) < start_sec:
            continue
        if end_sec is not None and seg.start > end_sec:
            continue
        filtered.append(seg)
    if not filtered:
        return []

    raw_chunks: list[tuple[float, float, str, list[str]]] = []
    buf_texts: list[str] = []
    buf_speakers: list[str] = []
    buf_len = 0
    chunk_start = filtered[0].start
    chunk_end = filtered[0].end

    def _flush() -> None:
        nonlocal buf_texts, buf_speakers, buf_len
        if not buf_texts:
            return
        text = " ".join(buf_texts)
        speakers = list(dict.fromkeys(buf_speakers))
        raw_chunks.append((chunk_start, chunk_end, text, speakers))
        buf_texts = []
        buf_speakers = []
        buf_len = 0

    for seg in filtered:
        if buf_texts and (seg.start - chunk_end) > max_gap_sec:
            _flush()
        seg_text = f"{seg.speaker}: {seg.text}" if seg.speaker else seg.text
        pieces = _split_long_text(seg_text, max_chars)
        for piece in pieces:
            projected = buf_len + (1 if buf_texts else 0) + len(piece)
            if buf_texts and projected > max_chars:
                _flush()
                chunk_start = seg.start
                chunk_end = seg.end
            if not buf_texts:
                chunk_start = seg.start
                chunk_end = seg.end
            else:
                chunk_end = max(chunk_end, seg.end)
            buf_texts.append(piece)
            buf_len += (1 if len(buf_texts) > 1 else 0) + len(piece)
            if seg.speaker:
                buf_speakers.append(seg.speaker)
    _flush()

    query_text = (query or "").strip()
    ascii_terms: list[str] = []
    cjk_terms: list[str] = []
    if query_text:
        ascii_terms, cjk_terms = _extract_query_terms(query_text)

    results: list[ArtifactChunk] = []
    for start, end, text, speakers in raw_chunks:
        score = _score_chunk(text, ascii_terms, cjk_terms, query_text) if query_text else 0.0
        if query_text and score <= 0.0:
            continue
        results.append(
            ArtifactChunk(
                start=round(start, 3),
                end=round(end, 3),
                timestamp_label=format_timestamp(start),
                text=text,
                score=score,
                deep_link=build_timestamp_link(base_url, start),
                speakers=speakers,
            )
        )

    if query_text:
        results.sort(key=lambda item: (-item.score, item.start))
    else:
        results.sort(key=lambda item: item.start)
    return results[:limit]


def _parse_iso(value: str | None) -> datetime:
    if not value:
        return datetime.now(UTC)
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _row_to_dict(cursor: sqlite3.Cursor, row: Any) -> dict[str, Any]:
    if isinstance(row, sqlite3.Row):
        return dict(row)
    columns = [desc[0] for desc in (cursor.description or ())]
    return dict(zip(columns, row, strict=True))


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fts_phrase_query(query: str) -> str:
    tokens = [tok.replace('"', "") for tok in _ASCII_WORD_RE.findall(query)]
    if not tokens:
        escaped = query.replace('"', '""')
        return f'"{escaped}"'
    return " AND ".join(f'"{tok}"' for tok in tokens)


class ArtifactRepository:
    """SQLite persistence for source artifacts, FTS search, and enrichment jobs."""

    def __init__(self, conn: sqlite3.Connection, *, auto_init: bool = True):
        self.conn = conn
        self._fts_caps = {"fts5": False, "trigram": False}
        if auto_init:
            self.ensure_schema()

    def ensure_schema(self) -> dict[str, bool]:
        self._fts_caps = ensure_workbench_schema(self.conn)
        return dict(self._fts_caps)

    def _has_table(self, name: str) -> bool:
        return (
            self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (name,),
            ).fetchone()
            is not None
        )

    def upsert_artifact(
        self,
        source_id: int,
        artifact_type: ArtifactType,
        *,
        format: ArtifactFormat,
        content_text: str,
        language: str | None = None,
        outline: ArtifactOutline | dict[str, Any] | str | None = None,
        storage_path: str | None = None,
        generator: str = "",
        timestamp: str | None = None,
    ) -> dict[str, Any]:
        ts = timestamp or now_utc()
        content_hash = hashlib.sha256(content_text.encode("utf-8")).hexdigest()
        outline_json: str | None
        if outline is None:
            outline_json = None
        elif isinstance(outline, ArtifactOutline):
            outline_json = json.dumps(outline.model_dump(), ensure_ascii=False, sort_keys=True)
        elif isinstance(outline, dict):
            outline_json = json.dumps(outline, ensure_ascii=False, sort_keys=True)
        else:
            outline_json = outline

        self.conn.execute(
            """
            INSERT INTO source_artifacts (
                source_id, artifact_type, language, format, content_text,
                outline_json, storage_path, generator, content_hash, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id, artifact_type) DO UPDATE SET
                language = excluded.language,
                format = excluded.format,
                content_text = excluded.content_text,
                outline_json = excluded.outline_json,
                storage_path = excluded.storage_path,
                generator = excluded.generator,
                content_hash = excluded.content_hash,
                updated_at = excluded.updated_at
            """,
            (
                source_id,
                artifact_type,
                language,
                format,
                content_text,
                outline_json,
                storage_path,
                generator,
                content_hash,
                ts,
                ts,
            ),
        )
        row = self.get_artifact(source_id, artifact_type)
        assert row is not None
        return row

    def get_artifact(self, source_id: int, artifact_type: ArtifactType) -> dict[str, Any] | None:
        cur = self.conn.execute(
            "SELECT * FROM source_artifacts WHERE source_id = ? AND artifact_type = ?",
            (source_id, artifact_type),
        )
        row = cur.fetchone()
        return _row_to_dict(cur, row) if row is not None else None

    def list_artifacts(self, source_id: int) -> list[dict[str, Any]]:
        cur = self.conn.execute(
            "SELECT * FROM source_artifacts WHERE source_id = ? ORDER BY artifact_type ASC",
            (source_id,),
        )
        return [_row_to_dict(cur, row) for row in cur.fetchall()]

    def delete_artifact(self, source_id: int, artifact_type: ArtifactType) -> bool:
        cur = self.conn.execute(
            "DELETE FROM source_artifacts WHERE source_id = ? AND artifact_type = ?",
            (source_id, artifact_type),
        )
        return cur.rowcount > 0

    def search_artifacts(
        self,
        query: str,
        *,
        artifact_type: ArtifactType | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        cleaned = query.strip()
        if not cleaned or limit <= 0:
            return []

        has_cjk = bool(_HAS_CJK_RE.search(cleaned))
        use_trigram = has_cjk and len(cleaned) >= 3 and self._has_table("artifacts_fts_trigram")
        use_fts5 = not has_cjk and self._has_table("artifacts_fts")

        params: list[Any] = []
        type_clause = ""
        if artifact_type is not None:
            type_clause = " AND a.artifact_type = ?"

        if use_trigram:
            escaped = cleaned.replace('"', '""')
            sql = (
                "SELECT a.* FROM source_artifacts a "
                "JOIN artifacts_fts_trigram f ON f.rowid = a.id "
                "WHERE artifacts_fts_trigram MATCH ?" + type_clause +
                " ORDER BY bm25(artifacts_fts_trigram), a.id DESC LIMIT ?"
            )
            params = [f'"{escaped}"']
            if artifact_type is not None:
                params.append(artifact_type)
            params.append(limit)
            cur = self.conn.execute(sql, params)
            return [_row_to_dict(cur, row) for row in cur.fetchall()]

        if use_fts5:
            fts_query = _fts_phrase_query(cleaned)
            sql = (
                "SELECT a.* FROM source_artifacts a "
                "JOIN artifacts_fts f ON f.rowid = a.id "
                "WHERE artifacts_fts MATCH ?" + type_clause +
                " ORDER BY bm25(artifacts_fts), a.id DESC LIMIT ?"
            )
            params = [fts_query]
            if artifact_type is not None:
                params.append(artifact_type)
            params.append(limit)
            cur = self.conn.execute(sql, params)
            return [_row_to_dict(cur, row) for row in cur.fetchall()]

        pattern = f"%{_escape_like(cleaned)}%"
        sql = (
            "SELECT a.* FROM source_artifacts a "
            "WHERE a.content_text LIKE ? ESCAPE '\\'" + type_clause +
            " ORDER BY a.updated_at DESC, a.id DESC LIMIT ?"
        )
        params = [pattern]
        if artifact_type is not None:
            params.append(artifact_type)
        params.append(limit)
        cur = self.conn.execute(sql, params)
        return [_row_to_dict(cur, row) for row in cur.fetchall()]

    def enqueue_job(
        self,
        source_id: int,
        stage: EnrichmentStage,
        *,
        priority: int = 50,
        timestamp: str | None = None,
    ) -> dict[str, Any]:
        ts = timestamp or now_utc()
        self.conn.execute(
            """
            INSERT INTO enrichment_jobs (
                source_id, stage, status, priority, attempts, created_at, updated_at
            ) VALUES (?, ?, 'pending', ?, 0, ?, ?)
            ON CONFLICT(source_id, stage) DO UPDATE SET
                priority = MIN(enrichment_jobs.priority, excluded.priority),
                updated_at = excluded.updated_at
            WHERE enrichment_jobs.status = 'pending'
            """,
            (source_id, stage, int(priority), ts, ts),
        )
        cur = self.conn.execute(
            "SELECT * FROM enrichment_jobs WHERE source_id = ? AND stage = ?",
            (source_id, stage),
        )
        row = cur.fetchone()
        assert row is not None
        return _row_to_dict(cur, row)

    def get_job(self, job_id: int) -> dict[str, Any] | None:
        cur = self.conn.execute("SELECT * FROM enrichment_jobs WHERE id = ?", (job_id,))
        row = cur.fetchone()
        return _row_to_dict(cur, row) if row is not None else None

    def list_jobs(
        self,
        *,
        status: EnrichmentStatus | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if status is not None:
            cur = self.conn.execute(
                "SELECT * FROM enrichment_jobs WHERE status = ? "
                "ORDER BY priority ASC, id ASC LIMIT ?",
                (status, limit),
            )
        else:
            cur = self.conn.execute(
                "SELECT * FROM enrichment_jobs ORDER BY priority ASC, id ASC LIMIT ?",
                (limit,),
            )
        return [_row_to_dict(cur, row) for row in cur.fetchall()]

    def claim_jobs(
        self,
        *,
        limit: int = 10,
        stages: Sequence[EnrichmentStage] | None = None,
        now: str | None = None,
    ) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        ts = now or now_utc()
        params: list[Any] = [ts]
        stage_clause = ""
        if stages:
            placeholders = ", ".join("?" for _ in stages)
            stage_clause = f" AND stage IN ({placeholders})"
            params.extend(stages)
        params.append(limit)

        self.conn.execute("SAVEPOINT claim_enrichment_jobs")
        try:
            cur = self.conn.execute(
                f"""
                SELECT id FROM enrichment_jobs
                WHERE (status = 'pending' OR (status = 'failed' AND next_retry_at IS NOT NULL))
                  AND (next_retry_at IS NULL OR next_retry_at <= ?)
                  {stage_clause}
                ORDER BY priority ASC, id ASC
                LIMIT ?
                """,
                params,
            )
            ids = [row[0] for row in cur.fetchall()]
            claimed: list[dict[str, Any]] = []
            for job_id in ids:
                updated = self.conn.execute(
                    """
                    UPDATE enrichment_jobs
                    SET status = 'running', attempts = attempts + 1, updated_at = ?
                    WHERE id = ?
                      AND (status = 'pending' OR (status = 'failed' AND next_retry_at IS NOT NULL))
                    """,
                    (ts, job_id),
                )
                if updated.rowcount == 1:
                    row = self.get_job(job_id)
                    if row is not None:
                        claimed.append(row)
            self.conn.execute("RELEASE SAVEPOINT claim_enrichment_jobs")
            return claimed
        except BaseException:
            self.conn.execute("ROLLBACK TO SAVEPOINT claim_enrichment_jobs")
            self.conn.execute("RELEASE SAVEPOINT claim_enrichment_jobs")
            raise

    def complete_job(
        self,
        job_id: int,
        *,
        skipped: bool = False,
        now: str | None = None,
    ) -> dict[str, Any] | None:
        ts = now or now_utc()
        status: EnrichmentStatus = "skipped" if skipped else "done"
        cur = self.conn.execute(
            """
            UPDATE enrichment_jobs
            SET status = ?, next_retry_at = NULL, last_error_code = NULL,
                last_error_message = NULL, updated_at = ?
            WHERE id = ?
            """,
            (status, ts, job_id),
        )
        if cur.rowcount == 0:
            return None
        return self.get_job(job_id)

    def fail_job(
        self,
        job_id: int,
        *,
        error_code: str,
        error_message: str,
        max_attempts: int = 5,
        base_backoff_sec: float = 60.0,
        max_backoff_sec: float = 86_400.0,
        retryable: bool = True,
        now: str | None = None,
    ) -> dict[str, Any] | None:
        job = self.get_job(job_id)
        if job is None:
            return None
        ts = now or now_utc()
        attempts = int(job["attempts"])
        next_retry_at: str | None = None
        if retryable and attempts < max_attempts:
            delay = min(max_backoff_sec, base_backoff_sec * (2 ** max(0, attempts - 1)))
            next_retry_at = _iso_z(_parse_iso(ts) + timedelta(seconds=delay))

        self.conn.execute(
            """
            UPDATE enrichment_jobs
            SET status = 'failed',
                next_retry_at = ?,
                last_error_code = ?,
                last_error_message = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (next_retry_at, error_code[:64], error_message[:500], ts, job_id),
        )
        return self.get_job(job_id)

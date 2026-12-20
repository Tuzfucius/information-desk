"""Application service for the Personal Agent-Native Intelligence Workbench."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from info_desk.config import Settings
from info_desk.exceptions import InfoDeskError, NotFoundError
from info_desk.platform_utils import ensure_app_private_directory
from info_desk.resolver import IdentityResolver
from info_desk.sources.base import AdapterError
from info_desk.storage.repository import Repository
from info_desk.workbench.artifacts import (
    ArtifactRepository,
    TranscriptSegment,
    build_artifact_outline,
)
from info_desk.workbench.artifacts import (
    query_artifact_chunks as _query_artifact_chunks,
)
from info_desk.workbench.curation import (
    BriefingRecord,
    build_story_dossier,
    cluster_stories,
    export_briefing_markdown,
    score_item,
    select_quota_radar,
)
from info_desk.workbench.deep_fetch import (
    fetch_article_deep_text,
    fetch_arxiv_deep_text,
    fetch_github_deep_text,
)
from info_desk.workbench.profile import (
    UserProfile,
    load_subscriptions,
    load_user_profile,
    render_default_profile_md,
    render_default_subscriptions_toml,
)
from info_desk.workbench.transcription import (
    EnrichmentError,
    EnrichmentResult,
    LocalAsrBackend,
    OpenAICompatibleAsrBackend,
    SubtitlePassThroughBackend,
)

WORKBENCH_TOOL_NAMES = (
    "workbench_get_profile",
    "workbench_get_radar_candidates",
    "workbench_deep_fetch",
    "workbench_get_story_dossier",
    "workbench_get_artifact_outline",
    "workbench_query_artifact_chunks",
    "workbench_save_briefing",
    "workbench_record_feedback",
    "workbench_sync_subscriptions",
)

VALID_SYNC_KINDS = ("rss", "podcast", "youtube", "bilibili")
VALID_FEEDBACK_SIGNALS = frozenset({"boost", "mute", "learn", "test", "watch", "skip"})
VALID_BRIEFING_PERIODS = frozenset({"daily", "weekly", "topic"})
_OUTLINE_PRIORITY = ("transcript", "ocr", "full_text", "outline", "summary")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _loads_json(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return default


def _text_to_segments(text: str) -> list[TranscriptSegment]:
    blocks = [chunk.strip() for chunk in text.splitlines() if chunk.strip()]
    if not blocks:
        stripped = text.strip()
        if not stripped:
            return []
        blocks = [stripped]
    return [TranscriptSegment(start=float(idx), duration=0.0, text=block) for idx, block in enumerate(blocks)]


class WorkbenchService:
    """High-precision intelligence workbench operations over the local SQLite database."""

    def __init__(
        self,
        settings: Settings,
        repository: Repository,
        *,
        http_client: Any = None,
        adapters: Any = None,
    ) -> None:
        self.settings = settings
        self.repository = repository
        self.http_client = http_client
        self.adapters = adapters
        self._subtitle_backend = SubtitlePassThroughBackend()

    def init_workbench_files(self) -> dict[str, Any]:
        """Create starter profile.md and subscriptions.toml if absent; never overwrite."""
        home = ensure_app_private_directory(self.settings.home)
        profile_path = home / "profile.md"
        subs_path = home / "subscriptions.toml"
        profile_created = False
        subs_created = False

        if not profile_path.exists():
            profile_path.write_text(render_default_profile_md(), encoding="utf-8")
            profile_created = True
        if not subs_path.exists():
            subs_path.write_text(render_default_subscriptions_toml(), encoding="utf-8")
            subs_created = True

        return {
            "ok": True,
            "home": str(home),
            "profile_path": str(profile_path),
            "profile_created": profile_created,
            "subscriptions_path": str(subs_path),
            "subscriptions_created": subs_created,
        }

    def persist_source_artifacts(
        self,
        source: Mapping[str, Any],
        *,
        now: str | None = None,
    ) -> list[str]:
        """Persist L1 subtitle transcript or full_text already carried in source metadata."""
        source_id = source.get("id")
        if source_id is None:
            return []
        metadata = source.get("metadata") if isinstance(source.get("metadata"), Mapping) else {}
        title = str(source.get("title") or "")
        ts = now or _now_iso()
        saved: list[str] = []

        subtitle_result = self._subtitle_backend.extract(metadata, title=title)
        full_text_raw = metadata.get("full_text")
        full_text = str(full_text_raw).strip() if isinstance(full_text_raw, str) else ""

        if subtitle_result is None and not full_text:
            return []

        with self.repository.transaction() as conn:
            repo = ArtifactRepository(conn, auto_init=False)
            if subtitle_result is not None:
                repo.upsert_artifact(
                    source_id=int(source_id),
                    artifact_type=subtitle_result.artifact_type,
                    format=subtitle_result.format,
                    content_text=subtitle_result.content_text,
                    language=subtitle_result.language,
                    outline=subtitle_result.outline,
                    generator=subtitle_result.generator,
                    timestamp=ts,
                )
                saved.append(subtitle_result.artifact_type)
            elif full_text:
                outline = build_artifact_outline(_text_to_segments(full_text), title=title)
                repo.upsert_artifact(
                    source_id=int(source_id),
                    artifact_type="full_text",
                    format="text",
                    content_text=full_text,
                    language=str(metadata.get("language") or "") or None,
                    outline=outline,
                    generator="source_metadata",
                    timestamp=ts,
                )
                saved.append("full_text")
        return saved

    def persist_item_source_artifacts(self, item_id: int, *, now: str | None = None) -> list[str]:
        """Best-effort L1 artifact persistence for all sources attached to an item."""
        saved: list[str] = []
        with self.repository.database.read() as conn:
            rows = conn.execute(
                "SELECT id, title, url, metadata_json FROM sources WHERE item_id = ?",
                (item_id,),
            ).fetchall()
        for row in rows:
            source = {
                "id": int(row["id"]),
                "title": row["title"],
                "url": row["url"],
                "metadata": _loads_json(row["metadata_json"], {}),
            }
            saved.extend(self.persist_source_artifacts(source, now=now))
        return saved

    async def sync_subscriptions(
        self,
        *,
        days: int = 2,
        kinds: list[str] | None = None,
        limit_per_feed: int = 20,
    ) -> dict[str, Any]:
        """Discover and ingest recent entries from enabled subscriptions.toml feeds."""
        if days < 1 or days > 30:
            raise InfoDeskError("INVALID_ARGUMENT", "days must be between 1 and 30.")
        if limit_per_feed < 1 or limit_per_feed > 100:
            raise InfoDeskError("INVALID_ARGUMENT", "limit_per_feed must be between 1 and 100.")

        if kinds is None:
            selected_kinds = list(VALID_SYNC_KINDS)
        else:
            selected_kinds = []
            seen_kinds: set[str] = set()
            for raw_kind in kinds:
                normalized = raw_kind.strip().lower()
                if normalized not in VALID_SYNC_KINDS:
                    raise InfoDeskError(
                        "INVALID_ARGUMENT",
                        f"Unsupported subscription kind: {raw_kind!r}. "
                        f"Expected one of: {', '.join(VALID_SYNC_KINDS)}.",
                    )
                if normalized not in seen_kinds:
                    selected_kinds.append(normalized)
                    seen_kinds.add(normalized)
            if not selected_kinds:
                raise InfoDeskError(
                    "INVALID_ARGUMENT",
                    f"kinds must contain at least one of: {', '.join(VALID_SYNC_KINDS)}.",
                )

        now_dt = datetime.now(UTC)
        window_start_dt = now_dt - timedelta(days=days)
        now_iso = now_dt.isoformat(timespec="seconds").replace("+00:00", "Z")
        window_start_iso = window_start_dt.isoformat(timespec="seconds").replace("+00:00", "Z")
        window = (window_start_dt, now_dt)

        subs = load_subscriptions(self.settings.home)
        entries = [
            entry
            for kind in selected_kinds
            for entry in subs.by_kind(kind, enabled_only=True)  # type: ignore[arg-type]
        ]

        stats = {
            "feeds_attempted": 0,
            "feeds_succeeded": 0,
            "feeds_failed": 0,
            "fetched": 0,
            "new_items": 0,
            "new_sources": 0,
            "new_events": 0,
            "artifacts_persisted": 0,
        }
        if not entries:
            return {
                "status": "skipped",
                "window_start": window_start_iso,
                "window_end": now_iso,
                "feeds": [],
                "stats": stats,
                "warnings": [
                    {
                        "code": "NO_SUBSCRIPTIONS",
                        "message": "No enabled subscriptions matched the selected kinds.",
                    }
                ],
            }

        if self.adapters is None:
            raise InfoDeskError("INTEGRATION_DISABLED", "Source adapters are not configured.")

        priorities: dict[str, int] = {}
        for feed_name in self.adapters:
            caps = (
                self.adapters.capabilities(feed_name)
                if hasattr(self.adapters, "capabilities")
                else getattr(self.adapters[feed_name], "capabilities", None)
            )
            if caps is not None and caps.title_priorities:
                priorities.update(caps.title_priorities)
        resolver = IdentityResolver(self.repository, priorities)

        feeds: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []

        for entry in entries:
            adapter_feed: str
            query: dict[str, Any]
            if entry.kind in {"rss", "podcast"}:
                if not entry.url:
                    warnings.append(
                        {
                            "code": "MISSING_SUBSCRIPTION_TARGET",
                            "kind": entry.kind,
                            "name": entry.name,
                            "message": f"Subscription '{entry.name}' is missing url.",
                        }
                    )
                    feeds.append(
                        {
                            "kind": entry.kind,
                            "name": entry.name,
                            "status": "skipped",
                            "reason": "missing_url",
                        }
                    )
                    continue
                adapter_feed = "rss"
                query = {"feed_url": entry.url, "source_name": entry.name}
            elif entry.kind == "youtube":
                if not entry.channel_id:
                    warnings.append(
                        {
                            "code": "MISSING_SUBSCRIPTION_TARGET",
                            "kind": entry.kind,
                            "name": entry.name,
                            "message": f"Subscription '{entry.name}' is missing channel_id.",
                        }
                    )
                    feeds.append(
                        {
                            "kind": entry.kind,
                            "name": entry.name,
                            "status": "skipped",
                            "reason": "missing_channel_id",
                        }
                    )
                    continue
                adapter_feed = "youtube"
                query = {"channel_id": entry.channel_id, "source_name": entry.name}
            else:
                if entry.media_id:
                    query = {"media_id": entry.media_id}
                elif entry.mid:
                    query = {"mid": entry.mid}
                else:
                    warnings.append(
                        {
                            "code": "MISSING_SUBSCRIPTION_TARGET",
                            "kind": entry.kind,
                            "name": entry.name,
                            "message": (
                                f"Subscription '{entry.name}' is missing both media_id and mid."
                            ),
                        }
                    )
                    feeds.append(
                        {
                            "kind": entry.kind,
                            "name": entry.name,
                            "status": "skipped",
                            "reason": "missing_bilibili_target",
                        }
                    )
                    continue
                adapter_feed = "bilibili"

            if adapter_feed not in self.adapters:
                warnings.append(
                    {
                        "code": "ADAPTER_UNAVAILABLE",
                        "kind": entry.kind,
                        "name": entry.name,
                        "message": f"Adapter '{adapter_feed}' is not configured.",
                    }
                )
                feeds.append(
                    {
                        "kind": entry.kind,
                        "name": entry.name,
                        "adapter": adapter_feed,
                        "status": "skipped",
                        "reason": "adapter_unavailable",
                    }
                )
                continue

            stats["feeds_attempted"] += 1
            adapter = self.adapters[adapter_feed]
            capabilities = (
                self.adapters.capabilities(adapter_feed)
                if hasattr(self.adapters, "capabilities")
                else getattr(adapter, "capabilities", None)
            )
            try:
                page = await adapter.discover(query, window)
                for page_warning in page.warnings:
                    warnings.append(
                        {
                            "code": page_warning,
                            "kind": entry.kind,
                            "name": entry.name,
                            "message": page_warning,
                        }
                    )
                records = list(page.records)
                if entry.kind == "bilibili" and entry.min_fav_ratio is not None:
                    records = [
                        record
                        for record in records
                        if not (
                            isinstance(record.metadata.get("fav_ratio"), (int, float))
                            and not isinstance(record.metadata.get("fav_ratio"), bool)
                            and float(record.metadata["fav_ratio"]) < entry.min_fav_ratio
                        )
                    ]
                records = records[:limit_per_feed]

                feed_new_items = 0
                feed_new_sources = 0
                feed_new_events = 0
                feed_artifacts = 0
                for record in records:
                    record.feed = adapter_feed
                    if capabilities is not None:
                        record.watch_interval_hours = capabilities.watch_interval_hours
                    with self.repository.transaction() as conn:
                        ingested = resolver.ingest_candidate(
                            record,
                            conn=conn,
                            now=now_iso,
                            run_id=None,
                            triage_status="inbox",
                        )
                    if ingested.item_created:
                        feed_new_items += 1
                    if ingested.source_created:
                        feed_new_sources += 1
                    feed_new_events += ingested.event_count
                    if ingested.item_id is not None:
                        try:
                            saved = self.persist_item_source_artifacts(
                                ingested.item_id, now=now_iso
                            )
                            feed_artifacts += len(saved)
                        except Exception as exc:  # noqa: BLE001
                            warnings.append(
                                {
                                    "code": "ARTIFACT_PERSIST_FAILED",
                                    "kind": entry.kind,
                                    "name": entry.name,
                                    "item_id": ingested.item_id,
                                    "message": f"{type(exc).__name__}: {exc}",
                                }
                            )

                stats["feeds_succeeded"] += 1
                stats["fetched"] += len(records)
                stats["new_items"] += feed_new_items
                stats["new_sources"] += feed_new_sources
                stats["new_events"] += feed_new_events
                stats["artifacts_persisted"] += feed_artifacts
                feeds.append(
                    {
                        "kind": entry.kind,
                        "name": entry.name,
                        "adapter": adapter_feed,
                        "status": "success",
                        "fetched": len(records),
                        "new_items": feed_new_items,
                        "new_sources": feed_new_sources,
                        "new_events": feed_new_events,
                        "artifacts_persisted": feed_artifacts,
                        "warnings": list(page.warnings),
                    }
                )
            except (AdapterError, InfoDeskError, httpx.HTTPError, TimeoutError) as exc:
                code = getattr(exc, "code", type(exc).__name__)
                message = getattr(exc, "message", str(exc))
                stats["feeds_failed"] += 1
                warnings.append(
                    {
                        "code": code,
                        "kind": entry.kind,
                        "name": entry.name,
                        "message": message,
                    }
                )
                feeds.append(
                    {
                        "kind": entry.kind,
                        "name": entry.name,
                        "adapter": adapter_feed,
                        "status": "failed",
                        "error_code": code,
                        "message": message,
                        "fetched": 0,
                        "new_items": 0,
                        "new_sources": 0,
                        "new_events": 0,
                        "artifacts_persisted": 0,
                    }
                )

        if stats["feeds_attempted"] == 0:
            overall_status = "skipped"
        elif stats["feeds_failed"] == 0:
            overall_status = "success"
        elif stats["feeds_succeeded"] == 0:
            overall_status = "failed"
        else:
            overall_status = "partial"

        return {
            "status": overall_status,
            "window_start": window_start_iso,
            "window_end": now_iso,
            "feeds": feeds,
            "stats": stats,
            "warnings": warnings,
        }

    def get_profile(self) -> dict[str, Any]:
        """Return structured local profile.md preferences including tracks, context, and review lens."""
        profile_path = Path(self.settings.home).expanduser() / "profile.md"
        profile_loaded = profile_path.exists()
        profile = load_user_profile(profile_path)
        return {
            "profile_loaded": profile_loaded,
            "profile_path": str(profile_path),
            "has_tracks": profile.has_tracks(),
            "track_a_topics": profile.track_a_topics,
            "track_b_topics": profile.track_b_topics,
            "track_c_topics": profile.track_c_topics,
            "focus_topics": profile.focus_topics,
            "current_context": profile.current_context,
            "review_lens": profile.review_lens,
            "signal_boosters": profile.signal_boosters,
            "noise_filters": profile.noise_filters,
        }

    def get_radar_candidates(
        self,
        *,
        days: int = 3,
        focus: str | None = None,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Rank and cluster recent non-ignored items against the local user profile."""
        if days < 1 or days > 90:
            raise InfoDeskError("INVALID_ARGUMENT", "days must be between 1 and 90.")
        if limit < 1 or limit > 50:
            raise InfoDeskError("INVALID_ARGUMENT", "limit must be between 1 and 50.")

        profile_path = Path(self.settings.home).expanduser() / "profile.md"
        profile_loaded = profile_path.exists()
        base_profile = load_user_profile(profile_path)
        active_profile = self._with_focus_override(base_profile, focus)

        items = self._load_candidate_items(days=days)
        feedback = self._load_feedback_history()
        scored_items, breakdowns = self._score_items(items, active_profile, feedback)
        clusters = cluster_stories(scored_items)

        ranked_pairs = sorted(
            zip(scored_items, breakdowns, strict=True),
            key=lambda pair: (-pair[1].total_score, -int(pair[0]["item_id"])),
        )
        quotas_applied = active_profile.has_tracks() and not (focus and focus.strip())
        if quotas_applied:
            selected_pairs, track_summary = select_quota_radar(ranked_pairs, limit=limit)
        else:
            selected_pairs = ranked_pairs[:limit]
            track_summary = {"A": 0, "B": 0, "C": 0, "general": 0}
            for _item, brk in selected_pairs:
                track_summary[brk.track] = track_summary.get(brk.track, 0) + 1

        top_items: list[dict[str, Any]] = []
        for item, breakdown in selected_pairs:
            top_items.append(
                {
                    "item_id": int(item["item_id"]),
                    "title": item["title"],
                    "track": breakdown.track,
                    "score": breakdown.total_score,
                    "score_breakdown": breakdown.model_dump(),
                    "source_types": sorted(
                        {
                            str(s.get("source_type", ""))
                            for s in item.get("sources", [])
                            if s.get("source_type")
                        }
                    ),
                    "code_status": item.get("code_status", "unknown"),
                    "has_transcript": bool(item.get("has_transcript")),
                    "updated_at": item.get("updated_at"),
                }
            )

        return {
            "profile_loaded": profile_loaded,
            "window_days": days,
            "focus": focus.strip() if focus and focus.strip() else None,
            "quotas_applied": quotas_applied,
            "track_summary": track_summary,
            "total_candidates": len(scored_items),
            "clusters": [cluster.model_dump() for cluster in clusters[:limit]],
            "top_items": top_items,
        }

    async def deep_fetch(
        self,
        *,
        item_ids: Sequence[int] | None = None,
        days: int = 7,
        top_n: int = 5,
        force: bool = False,
    ) -> dict[str, Any]:
        """Stage-2 deep fetch: persist full text/README/article artifacts for top items."""
        if days < 1 or days > 90:
            raise InfoDeskError("INVALID_ARGUMENT", "days must be between 1 and 90.")
        if top_n < 1 or top_n > 15:
            raise InfoDeskError("INVALID_ARGUMENT", "top_n must be between 1 and 15.")

        if item_ids is not None:
            target_ids: list[int] = []
            seen_ids: set[int] = set()
            for raw_id in item_ids:
                val = int(raw_id)
                if val <= 0:
                    raise InfoDeskError("INVALID_ARGUMENT", "item_ids must contain positive integers.")
                if val not in seen_ids:
                    target_ids.append(val)
                    seen_ids.add(val)
            target_ids = target_ids[:15]
        else:
            radar = self.get_radar_candidates(days=days, limit=top_n)
            target_ids = [int(row["item_id"]) for row in radar["top_items"]]

        if not target_ids:
            return {
                "status": "skipped",
                "target_item_ids": [],
                "fetched": 0,
                "cached": 0,
                "skipped": 0,
                "failed": 0,
                "results": [],
                "warnings": [],
            }

        if self.http_client is None:
            raise InfoDeskError("INTEGRATION_DISABLED", "HTTP client is not configured.")

        fetched = 0
        cached = 0
        skipped = 0
        failed = 0
        results: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        now_iso = _now_iso()

        for iid in target_ids:
            with self.repository.database.read() as conn:
                rows = conn.execute(
                    """
                    SELECT id, item_id, source_type, source_uid, external_id, url,
                           title, description, published_at, source_updated_at, metadata_json
                    FROM sources WHERE item_id = ? ORDER BY id ASC
                    """,
                    (iid,),
                ).fetchall()
                existing_artifacts: dict[int, set[str]] = {}
                if rows:
                    sids = [int(r["id"]) for r in rows]
                    ph = ", ".join("?" for _ in sids)
                    for arow in conn.execute(
                        f"SELECT source_id, artifact_type FROM source_artifacts WHERE source_id IN ({ph})",
                        sids,
                    ).fetchall():
                        existing_artifacts.setdefault(int(arow["source_id"]), set()).add(
                            str(arow["artifact_type"])
                        )

            if not rows:
                skipped += 1
                results.append({"item_id": iid, "source_id": None, "status": "skipped", "reason": "no_sources"})
                continue

            for row in rows:
                sid = int(row["id"])
                source = {
                    "id": sid,
                    "item_id": iid,
                    "source_type": row["source_type"],
                    "source_uid": row["source_uid"],
                    "external_id": row["external_id"],
                    "url": row["url"],
                    "title": row["title"],
                    "description": row["description"],
                    "metadata": _loads_json(row["metadata_json"], {}),
                }
                existing_types = existing_artifacts.get(sid, set())
                if not force and (existing_types & {"full_text", "transcript"}):
                    cached += 1
                    results.append(
                        {
                            "item_id": iid,
                            "source_id": sid,
                            "source_type": source["source_type"],
                            "status": "cached",
                        }
                    )
                    continue

                saved_l1 = self.persist_source_artifacts(source, now=now_iso)
                if saved_l1:
                    fetched += 1
                    results.append(
                        {
                            "item_id": iid,
                            "source_id": sid,
                            "source_type": source["source_type"],
                            "status": "fetched",
                            "generator": "source_metadata",
                            "artifact_types": saved_l1,
                        }
                    )
                    continue

                stype = str(source["source_type"] or "").lower()
                try:
                    outcome: tuple[str, str, list[str]] | None = None
                    if stype in {"arxiv", "hf_paper"}:
                        outcome = await fetch_arxiv_deep_text(self.http_client, source)
                    elif stype == "github_repo":
                        outcome = await fetch_github_deep_text(
                            self.http_client,
                            source,
                            github_token=self.settings.github_token,
                        )
                    elif stype in {"rss_entry", "official_blog"}:
                        outcome = await fetch_article_deep_text(self.http_client, source)
                    else:
                        skipped += 1
                        results.append(
                            {
                                "item_id": iid,
                                "source_id": sid,
                                "source_type": stype,
                                "status": "skipped",
                                "reason": "unsupported_source_type",
                            }
                        )
                        continue
                except (AdapterError, InfoDeskError, httpx.HTTPError, TimeoutError) as exc:
                    failed += 1
                    msg = getattr(exc, "message", str(exc))
                    warnings.append(
                        {
                            "code": getattr(exc, "code", type(exc).__name__),
                            "item_id": iid,
                            "source_id": sid,
                            "message": msg,
                        }
                    )
                    results.append(
                        {
                            "item_id": iid,
                            "source_id": sid,
                            "source_type": stype,
                            "status": "failed",
                            "message": msg,
                        }
                    )
                    continue

                if outcome is None:
                    skipped += 1
                    results.append(
                        {
                            "item_id": iid,
                            "source_id": sid,
                            "source_type": stype,
                            "status": "skipped",
                            "reason": "no_deep_content",
                        }
                    )
                    continue

                deep_text, generator, fetch_warnings = outcome
                for w in fetch_warnings:
                    warnings.append({"code": w, "item_id": iid, "source_id": sid, "message": w})
                title = str(source.get("title") or "")
                outline = build_artifact_outline(_text_to_segments(deep_text), title=title)
                with self.repository.transaction() as conn:
                    ArtifactRepository(conn, auto_init=False).upsert_artifact(
                        source_id=sid,
                        artifact_type="full_text",
                        format="markdown",
                        content_text=deep_text,
                        language=str(source["metadata"].get("language") or "") or None,
                        outline=outline,
                        generator=generator,
                        timestamp=now_iso,
                    )
                fetched += 1
                results.append(
                    {
                        "item_id": iid,
                        "source_id": sid,
                        "source_type": stype,
                        "status": "fetched",
                        "generator": generator,
                        "chars": len(deep_text),
                    }
                )

        if fetched == 0 and cached == 0 and failed > 0:
            overall = "failed"
        elif failed > 0:
            overall = "partial"
        elif fetched == 0 and cached == 0:
            overall = "skipped"
        else:
            overall = "success"

        return {
            "status": overall,
            "target_item_ids": target_ids,
            "fetched": fetched,
            "cached": cached,
            "skipped": skipped,
            "failed": failed,
            "results": results,
            "warnings": warnings,
        }

    def get_story_dossier(
        self,
        *,
        cluster_id: str | None = None,
        item_id: int | None = None,
        days: int = 7,
    ) -> dict[str, Any]:
        """Build an Agent-ready multi-perspective StoryDossier for a cluster or item."""
        if not cluster_id and item_id is None:
            raise InfoDeskError(
                "INVALID_ARGUMENT",
                "Provide either cluster_id or item_id.",
            )
        if days < 1 or days > 90:
            raise InfoDeskError("INVALID_ARGUMENT", "days must be between 1 and 90.")

        profile = load_user_profile(self.settings.home)
        items = self._load_candidate_items(days=days, include_item_id=item_id)
        feedback = self._load_feedback_history()
        scored_items, _breakdowns = self._score_items(items, profile, feedback)
        clusters = cluster_stories(scored_items)

        target_cluster = None
        if cluster_id:
            target_cluster = next((c for c in clusters if c.cluster_key == cluster_id), None)
        elif item_id is not None:
            target_cluster = next(
                (c for c in clusters if any(m.item_id == item_id for m in c.members)),
                None,
            )

        if target_cluster is None:
            label = cluster_id if cluster_id else f"item {item_id}"
            raise NotFoundError(f"Story cluster for {label} was not found.")

        source_ids: list[int] = []
        member_ids = {m.item_id for m in target_cluster.members}
        for item in scored_items:
            if int(item["item_id"]) in member_ids:
                for src in item.get("sources", []):
                    if src.get("id") is not None:
                        source_ids.append(int(src["id"]))

        outlines = self._load_artifact_outlines(source_ids)
        dossier = build_story_dossier(
            target_cluster,
            scored_items,
            artifact_outlines=outlines,
        )
        return dossier.model_dump()

    def get_artifact_outline(self, source_id: int) -> dict[str, Any]:
        """Return the compact outline for a persisted source artifact."""
        if source_id <= 0:
            raise InfoDeskError("INVALID_ARGUMENT", "source_id must be a positive integer.")
        with self.repository.database.read() as conn:
            source = self._get_source_row(conn, source_id)
            if source is None:
                raise NotFoundError(f"Source {source_id} was not found.")
            artifacts = ArtifactRepository(conn, auto_init=False).list_artifacts(source_id)

        if not artifacts:
            raise NotFoundError(f"No artifact found for source {source_id}.")

        chosen = self._select_primary_artifact(artifacts)
        outline_data = _loads_json(chosen.get("outline_json"), None)
        if not isinstance(outline_data, dict):
            segments = self._segments_for_source_and_artifact(source, chosen)
            outline_data = build_artifact_outline(
                segments, title=str(source.get("title") or "")
            ).model_dump()

        return {
            "source_id": source_id,
            "source_type": source["source_type"],
            "title": source["title"],
            "url": source["url"],
            "artifact_type": chosen["artifact_type"],
            "language": chosen.get("language"),
            "generator": chosen.get("generator") or "",
            "available_artifact_types": [row["artifact_type"] for row in artifacts],
            "outline": outline_data,
        }

    def query_artifact_chunks(
        self,
        source_id: int,
        *,
        query: str | None = None,
        start_sec: float | None = None,
        end_sec: float | None = None,
        limit: int = 5,
    ) -> dict[str, Any]:
        """Retrieve bounded chunks from a source artifact with ?t= timestamp deep links."""
        if source_id <= 0:
            raise InfoDeskError("INVALID_ARGUMENT", "source_id must be a positive integer.")
        if limit < 1 or limit > 20:
            raise InfoDeskError("INVALID_ARGUMENT", "limit must be between 1 and 20.")
        if start_sec is not None and start_sec < 0:
            raise InfoDeskError("INVALID_ARGUMENT", "start_sec must be non-negative.")
        if end_sec is not None and end_sec < 0:
            raise InfoDeskError("INVALID_ARGUMENT", "end_sec must be non-negative.")
        if start_sec is not None and end_sec is not None and end_sec < start_sec:
            raise InfoDeskError("INVALID_ARGUMENT", "end_sec must be greater than or equal to start_sec.")

        with self.repository.database.read() as conn:
            source = self._get_source_row(conn, source_id)
            if source is None:
                raise NotFoundError(f"Source {source_id} was not found.")
            artifacts = ArtifactRepository(conn, auto_init=False).list_artifacts(source_id)

        if not artifacts:
            raise NotFoundError(f"No artifact found for source {source_id}.")

        chosen = self._select_primary_artifact(artifacts)
        segments = self._segments_for_source_and_artifact(source, chosen)
        chunks = _query_artifact_chunks(
            segments,
            query=query,
            start_sec=start_sec,
            end_sec=end_sec,
            base_url=source.get("url"),
            limit=limit,
        )
        return {
            "source_id": source_id,
            "artifact_type": chosen["artifact_type"],
            "url": source["url"],
            "query": query,
            "chunks": [chunk.model_dump() for chunk in chunks],
        }

    def save_briefing(
        self,
        *,
        period: str,
        title: str,
        content_md: str,
        window_start: str | None = None,
        window_end: str | None = None,
        item_decisions: Mapping[str, str] | None = None,
        export_obsidian: bool = False,
        tags: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Persist a briefing, record item decisions as feedback, and optionally export Markdown."""
        norm_period = period.strip().lower()
        if norm_period not in VALID_BRIEFING_PERIODS:
            raise InfoDeskError(
                "INVALID_ARGUMENT",
                "period must be one of: daily, weekly, topic.",
            )
        clean_title = title.strip()
        clean_content = content_md.strip()
        if not clean_title:
            raise InfoDeskError("INVALID_ARGUMENT", "title must not be empty.")
        if not clean_content:
            raise InfoDeskError("INVALID_ARGUMENT", "content_md must not be empty.")

        decisions: dict[str, str] = {}
        warnings: list[dict[str, Any]] = []
        created_at = _now_iso()
        decisions_recorded = 0

        with self.repository.transaction() as conn:
            if item_decisions:
                for raw_id, raw_signal in item_decisions.items():
                    signal = str(raw_signal).strip().lower()
                    if signal not in VALID_FEEDBACK_SIGNALS:
                        warnings.append(
                            {
                                "code": "INVALID_FEEDBACK_SIGNAL",
                                "message": f"Skipped unknown decision signal '{raw_signal}' for item '{raw_id}'.",
                            }
                        )
                        continue
                    try:
                        item_id = int(raw_id)
                    except (TypeError, ValueError):
                        warnings.append(
                            {
                                "code": "INVALID_ITEM_ID",
                                "message": f"Skipped non-integer item_id '{raw_id}'.",
                            }
                        )
                        continue
                    exists = conn.execute(
                        "SELECT 1 FROM items WHERE id = ?",
                        (item_id,),
                    ).fetchone()
                    if exists is None:
                        warnings.append(
                            {
                                "code": "ITEM_NOT_FOUND",
                                "message": f"Skipped decision for missing item {item_id}.",
                            }
                        )
                        continue
                    decisions[str(item_id)] = signal
                    conn.execute(
                        """
                        INSERT INTO curation_feedback (item_id, signal, reason, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (item_id, signal, f"briefing:{clean_title[:100]}", created_at),
                    )
                    decisions_recorded += 1

            cursor = conn.execute(
                """
                INSERT INTO briefings (
                    period, title, window_start, window_end, content_md,
                    item_decisions_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    norm_period,
                    clean_title,
                    window_start,
                    window_end,
                    clean_content,
                    json.dumps(decisions, ensure_ascii=False, sort_keys=True),
                    created_at,
                ),
            )
            briefing_id = int(cursor.lastrowid)

        exported_path: str | None = None
        if export_obsidian:
            export_dir = self.settings.workbench_briefing_dir or (
                Path(self.settings.home).expanduser() / "briefings"
            )
            record = BriefingRecord(
                title=clean_title,
                period=norm_period,  # type: ignore[arg-type]
                window_start=window_start,
                window_end=window_end,
                content_md=clean_content,
                tags=list(tags or ["information-desk", norm_period]),
                source_count=len(decisions),
                item_decisions=decisions,
                created_at=created_at,
            )
            exported_path = str(export_briefing_markdown(record, export_dir))

        result: dict[str, Any] = {
            "briefing_id": briefing_id,
            "period": norm_period,
            "title": clean_title,
            "created_at": created_at,
            "decisions_recorded": decisions_recorded,
            "exported_path": exported_path,
        }
        if warnings:
            result["warnings"] = warnings
        return result

    def record_feedback(
        self,
        *,
        item_id: int,
        signal: str,
        reason: str = "",
    ) -> dict[str, Any]:
        """Validate and persist curation feedback for an item."""
        if item_id <= 0:
            raise InfoDeskError("INVALID_ARGUMENT", "item_id must be a positive integer.")
        norm_signal = signal.strip().lower()
        if norm_signal not in VALID_FEEDBACK_SIGNALS:
            raise InfoDeskError(
                "INVALID_ARGUMENT",
                "signal must be one of: boost, mute, learn, test, watch, skip.",
            )
        if self.repository.get_item(item_id) is None:
            raise NotFoundError(f"Item {item_id} was not found.")

        created_at = _now_iso()
        clean_reason = reason.strip()[:500]
        with self.repository.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT INTO curation_feedback (item_id, signal, reason, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (item_id, norm_signal, clean_reason, created_at),
            )
            feedback_id = int(cursor.lastrowid)

        return {
            "feedback_id": feedback_id,
            "item_id": item_id,
            "signal": norm_signal,
            "reason": clean_reason,
            "created_at": created_at,
        }

    def enqueue_enrichment(
        self,
        source_id: int,
        *,
        stage: str = "subtitle",
        priority: int = 50,
    ) -> dict[str, Any]:
        with self.repository.transaction() as conn:
            return ArtifactRepository(conn, auto_init=False).enqueue_job(
                source_id,
                stage,  # type: ignore[arg-type]
                priority=priority,
                timestamp=_now_iso(),
            )

    def enrich_source(self, source_id: int) -> dict[str, Any]:
        """Run L1 subtitle/full_text pass-through or configured local ASR for one source."""
        with self.repository.database.read() as conn:
            source = self._get_source_row(conn, source_id)
        if source is None:
            raise NotFoundError(f"Source {source_id} was not found.")

        try:
            outcome = self._enrich_source_sync(source)
        except EnrichmentError as exc:
            return {
                "source_id": source_id,
                "status": "failed",
                "error_code": exc.code,
                "message": str(exc),
            }

        if outcome is None:
            return {
                "source_id": source_id,
                "status": "skipped",
                "artifact_type": None,
                "generator": None,
            }

        self._store_enrichment_result(source_id, outcome)
        return {
            "source_id": source_id,
            "status": "done",
            "artifact_type": outcome.artifact_type,
            "generator": outcome.generator,
            "warnings": list(outcome.warnings),
        }

    async def run_enrichment_batch(
        self,
        *,
        limit: int = 10,
        budget_sec: float = 60.0,
        per_item_timeout_sec: float | None = None,
        max_attempts: int = 5,
    ) -> dict[str, Any]:
        """Process queued enrichment jobs without holding SQLite write locks across handlers."""
        if limit < 1 or limit > 100:
            raise InfoDeskError("INVALID_ARGUMENT", "limit must be between 1 and 100.")
        if budget_sec <= 0 or budget_sec > 3600:
            raise InfoDeskError("INVALID_ARGUMENT", "budget_sec must be between 0 and 3600.")

        ts = _now_iso()
        with self.repository.transaction() as conn:
            claimed = ArtifactRepository(conn, auto_init=False).claim_jobs(
                limit=limit,
                now=ts,
            )

        deadline = time.monotonic() + budget_sec
        item_cap = min(budget_sec, 30.0) if per_item_timeout_sec is None else max(
            0.01, float(per_item_timeout_sec)
        )
        done = 0
        skipped = 0
        failed = 0
        budget_exhausted = False
        results: list[dict[str, Any]] = []

        for job in claimed:
            job_id = int(job["id"])
            source_id = int(job["source_id"])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                budget_exhausted = True
                with self.repository.transaction() as conn:
                    ArtifactRepository(conn, auto_init=False).fail_job(
                        job_id,
                        error_code="BATCH_BUDGET_EXHAUSTED",
                        error_message="Batch time budget exhausted before processing job.",
                        max_attempts=max_attempts,
                        base_backoff_sec=0.0,
                        retryable=True,
                        now=ts,
                    )
                failed += 1
                results.append({"job_id": job_id, "status": "deferred"})
                continue

            with self.repository.database.read() as read_conn:
                source = self._get_source_row(read_conn, source_id)
            if source is None:
                with self.repository.transaction() as conn:
                    ArtifactRepository(conn, auto_init=False).complete_job(
                        job_id, skipped=True, now=ts
                    )
                skipped += 1
                results.append({"job_id": job_id, "status": "skipped"})
                continue

            item_timeout = min(item_cap, remaining)
            try:
                outcome = await asyncio.wait_for(
                    self._enrich_source_async(source),
                    timeout=item_timeout,
                )
            except TimeoutError:
                with self.repository.transaction() as conn:
                    ArtifactRepository(conn, auto_init=False).fail_job(
                        job_id,
                        error_code="ENRICHMENT_TIMEOUT",
                        error_message=f"Job exceeded timeout of {item_timeout:.2f}s.",
                        max_attempts=max_attempts,
                        retryable=True,
                        now=ts,
                    )
                failed += 1
                results.append({"job_id": job_id, "status": "failed", "code": "TIMEOUT"})
                continue
            except EnrichmentError as exc:
                with self.repository.transaction() as conn:
                    ArtifactRepository(conn, auto_init=False).fail_job(
                        job_id,
                        error_code=exc.code,
                        error_message=str(exc),
                        max_attempts=max_attempts,
                        retryable=exc.retryable,
                        now=ts,
                    )
                failed += 1
                results.append({"job_id": job_id, "status": "failed", "code": exc.code})
                continue
            except Exception as exc:  # noqa: BLE001
                with self.repository.transaction() as conn:
                    ArtifactRepository(conn, auto_init=False).fail_job(
                        job_id,
                        error_code="ENRICHMENT_ERROR",
                        error_message=f"{type(exc).__name__}: {exc}",
                        max_attempts=max_attempts,
                        retryable=True,
                        now=ts,
                    )
                failed += 1
                results.append({"job_id": job_id, "status": "failed", "code": "ERROR"})
                continue

            if outcome is None:
                with self.repository.transaction() as conn:
                    ArtifactRepository(conn, auto_init=False).complete_job(
                        job_id, skipped=True, now=ts
                    )
                skipped += 1
                results.append({"job_id": job_id, "status": "skipped"})
                continue

            with self.repository.transaction() as conn:
                self._store_enrichment_result_in_conn(conn, source_id, outcome, timestamp=ts)
                ArtifactRepository(conn, auto_init=False).complete_job(
                    job_id, skipped=False, now=ts
                )
            done += 1
            results.append(
                {
                    "job_id": job_id,
                    "status": "done",
                    "artifact_type": outcome.artifact_type,
                    "warnings": list(outcome.warnings),
                }
            )

        return {
            "claimed": len(claimed),
            "done": done,
            "skipped": skipped,
            "failed": failed,
            "budget_exhausted": budget_exhausted,
            "results": results,
        }

    async def _enrich_source_async(self, source: Mapping[str, Any]) -> EnrichmentResult | None:
        metadata = source.get("metadata") if isinstance(source.get("metadata"), Mapping) else {}
        title = str(source.get("title") or "")
        l1 = self._extract_l1_enrichment(metadata, title=title)
        if l1 is not None:
            return l1

        backend_mode = self.settings.workbench_asr_backend
        if backend_mode == "openai_compatible":
            return await self._transcribe_openai_compatible(source, metadata, title=title)
        if backend_mode in {"local_faster_whisper", "local_funasr"}:
            return await asyncio.to_thread(self._enrich_source_sync, source)
        return None

    async def _transcribe_openai_compatible(
        self,
        source: Mapping[str, Any],
        metadata: Mapping[str, Any],
        *,
        title: str,
    ) -> EnrichmentResult:
        api_key = (self.settings.workbench_asr_api_key or "").strip()
        if not api_key:
            raise EnrichmentError(
                "ASR_CONFIG_MISSING",
                "INFO_DESK_ASR_API_KEY is required when workbench_asr_backend is 'openai_compatible'.",
                retryable=False,
            )
        audio_url = str(metadata.get("audio_url") or "").strip()
        if not audio_url or self.http_client is None:
            raise EnrichmentError(
                "ASR_BACKEND_UNSUPPORTED",
                "openai_compatible ASR requires an explicit audio_url and HTTP client; "
                "use local_faster_whisper or local_funasr for video pages.",
                retryable=False,
            )
        try:
            response = await self.http_client.get(audio_url)
        except InfoDeskError as exc:
            raise EnrichmentError(
                "ASR_AUDIO_FETCH_FAILED",
                str(exc),
                retryable=exc.retryable,
            ) from exc
        if response.status_code >= 400:
            raise EnrichmentError(
                "ASR_AUDIO_FETCH_FAILED",
                f"Audio fetch returned HTTP {response.status_code}.",
                retryable=response.status_code in {429, 500, 502, 503, 504},
            )
        content_type = response.headers.get("content-type", "audio/mpeg").split(";", 1)[0].strip()
        backend = OpenAICompatibleAsrBackend(
            api_key=api_key,
            base_url=self.settings.workbench_asr_endpoint or "https://api.openai.com/v1",
        )
        return await backend.transcribe_bytes(
            response.content,
            content_type=content_type or "audio/mpeg",
            title=title,
            language=str(metadata.get("language") or "") or None,
        )

    def _extract_l1_enrichment(
        self,
        metadata: Mapping[str, Any],
        *,
        title: str,
    ) -> EnrichmentResult | None:
        subtitle = self._subtitle_backend.extract(metadata, title=title)
        if subtitle is not None:
            return subtitle

        full_text_raw = metadata.get("full_text")
        if isinstance(full_text_raw, str) and full_text_raw.strip():
            full_text = full_text_raw.strip()
            outline = build_artifact_outline(_text_to_segments(full_text), title=title)
            return EnrichmentResult(
                artifact_type="full_text",
                format="text",
                content_text=full_text,
                segments=[],
                outline=outline,
                generator="source_metadata",
                language=str(metadata.get("language") or "") or None,
                trust="untrusted_external",
            )
        return None

    def _enrich_source_sync(self, source: Mapping[str, Any]) -> EnrichmentResult | None:
        metadata = source.get("metadata") if isinstance(source.get("metadata"), Mapping) else {}
        title = str(source.get("title") or "")

        l1 = self._extract_l1_enrichment(metadata, title=title)
        if l1 is not None:
            return l1

        backend_mode = self.settings.workbench_asr_backend
        if backend_mode in {"local_faster_whisper", "local_funasr"}:
            engine = "faster_whisper" if backend_mode == "local_faster_whisper" else "funasr"
            media_url = str(metadata.get("audio_url") or source.get("url") or "").strip()
            if not media_url:
                return None
            asr = LocalAsrBackend(engine=engine)  # type: ignore[arg-type]
            return asr.transcribe_url(media_url, title=title)
        if backend_mode == "openai_compatible":
            if not (self.settings.workbench_asr_api_key or "").strip():
                raise EnrichmentError(
                    "ASR_CONFIG_MISSING",
                    "INFO_DESK_ASR_API_KEY is required when workbench_asr_backend is 'openai_compatible'.",
                    retryable=False,
                )
            raise EnrichmentError(
                "ASR_BACKEND_UNSUPPORTED",
                "openai_compatible ASR requires async batch enrichment ('run_enrichment_batch').",
                retryable=False,
            )

        return None

    def _store_enrichment_result(self, source_id: int, outcome: EnrichmentResult) -> None:
        ts = _now_iso()
        with self.repository.transaction() as conn:
            self._store_enrichment_result_in_conn(conn, source_id, outcome, timestamp=ts)

    @staticmethod
    def _store_enrichment_result_in_conn(
        conn: sqlite3.Connection,
        source_id: int,
        outcome: EnrichmentResult,
        *,
        timestamp: str,
    ) -> None:
        ArtifactRepository(conn, auto_init=False).upsert_artifact(
            source_id=source_id,
            artifact_type=outcome.artifact_type,
            format=outcome.format,
            content_text=outcome.content_text,
            language=outcome.language,
            outline=outcome.outline,
            generator=outcome.generator,
            timestamp=timestamp,
        )
        if outcome.segments:
            row = conn.execute(
                "SELECT metadata_json FROM sources WHERE id = ?",
                (source_id,),
            ).fetchone()
            if row is not None:
                meta = _loads_json(row["metadata_json"], {})
                meta["transcript_segments"] = [seg.model_dump() for seg in outcome.segments]
                meta["transcript_status"] = "fetched_asr"
                if outcome.language:
                    meta["subtitle_language"] = outcome.language
                conn.execute(
                    "UPDATE sources SET metadata_json = ? WHERE id = ?",
                    (json.dumps(meta, ensure_ascii=False, sort_keys=True), source_id),
                )

    def _load_candidate_items(
        self,
        *,
        days: int,
        include_item_id: int | None = None,
    ) -> list[dict[str, Any]]:
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        )
        with self.repository.database.read() as conn:
            params: list[Any] = [cutoff, cutoff]
            extra_clause = ""
            if include_item_id is not None:
                extra_clause = " OR i.id = ?"
                params.append(include_item_id)
            item_rows = conn.execute(
                f"""
                SELECT i.id AS item_id, i.title, i.summary, i.category, i.triage_status,
                       i.is_watched, i.code_status, i.notes, i.first_seen_at,
                       i.last_seen_at, i.updated_at, i.revision
                FROM items i
                WHERE i.triage_status != 'ignored'
                  AND (i.updated_at >= ? OR i.first_seen_at >= ?{extra_clause})
                ORDER BY i.updated_at DESC, i.id DESC
                """,
                params,
            ).fetchall()
            if not item_rows:
                return []

            item_ids = [int(row["item_id"]) for row in item_rows]
            placeholders = ", ".join("?" for _ in item_ids)

            src_rows = conn.execute(
                f"""
                SELECT id, item_id, source_type, source_uid, external_id, url,
                       title, description, published_at, source_updated_at, metadata_json
                FROM sources
                WHERE item_id IN ({placeholders})
                ORDER BY id ASC
                """,
                item_ids,
            ).fetchall()

            source_ids = [int(row["id"]) for row in src_rows]
            links_by_source: dict[int, list[dict[str, Any]]] = {}
            artifact_sources: set[int] = set()
            if source_ids:
                s_placeholders = ", ".join("?" for _ in source_ids)
                for lrow in conn.execute(
                    f"""
                    SELECT from_source_id, target_source_type, target_external_id,
                           target_url, relation_type, evidence_level, evidence_origin
                    FROM source_links
                    WHERE from_source_id IN ({s_placeholders})
                    """,
                    source_ids,
                ).fetchall():
                    links_by_source.setdefault(int(lrow["from_source_id"]), []).append(dict(lrow))
                for arow in conn.execute(
                    f"""
                    SELECT DISTINCT source_id FROM source_artifacts
                    WHERE source_id IN ({s_placeholders}) AND artifact_type IN ('transcript', 'full_text', 'ocr')
                    """,
                    source_ids,
                ).fetchall():
                    artifact_sources.add(int(arow["source_id"]))

        sources_by_item: dict[int, list[dict[str, Any]]] = {}
        transcript_items: set[int] = set()
        for row in src_rows:
            sid = int(row["id"])
            iid = int(row["item_id"])
            metadata = _loads_json(row["metadata_json"], {})
            if sid in artifact_sources or metadata.get("transcript_status") == "fetched_subtitle":
                transcript_items.add(iid)
            sources_by_item.setdefault(iid, []).append(
                {
                    "id": sid,
                    "source_type": row["source_type"],
                    "source_uid": row["source_uid"],
                    "external_id": row["external_id"],
                    "url": row["url"],
                    "title": row["title"],
                    "description": row["description"],
                    "published_at": row["published_at"],
                    "source_updated_at": row["source_updated_at"],
                    "metadata": metadata,
                    "extracted_links": links_by_source.get(sid, []),
                }
            )

        items: list[dict[str, Any]] = []
        for row in item_rows:
            iid = int(row["item_id"])
            item = dict(row)
            item["is_watched"] = bool(item["is_watched"])
            item["sources"] = sources_by_item.get(iid, [])
            item["has_transcript"] = iid in transcript_items
            items.append(item)
        return items

    def _load_feedback_history(self) -> list[dict[str, Any]]:
        with self.repository.database.read() as conn:
            rows = conn.execute(
                "SELECT id, item_id, signal, reason, created_at FROM curation_feedback ORDER BY id DESC LIMIT 1000"
            ).fetchall()
        return [dict(row) for row in rows]

    def _load_artifact_outlines(self, source_ids: Sequence[int]) -> dict[str, Any]:
        if not source_ids:
            return {}
        unique_ids = sorted({int(sid) for sid in source_ids})
        placeholders = ", ".join("?" for _ in unique_ids)
        with self.repository.database.read() as conn:
            rows = conn.execute(
                f"""
                SELECT source_id, artifact_type, language, outline_json
                FROM source_artifacts
                WHERE source_id IN ({placeholders})
                """,
                unique_ids,
            ).fetchall()
        outlines: dict[str, Any] = {}
        for row in rows:
            sid = str(row["source_id"])
            parsed = _loads_json(row["outline_json"], None)
            if isinstance(parsed, dict) and sid not in outlines:
                outlines[sid] = {
                    "artifact_type": row["artifact_type"],
                    "language": row["language"],
                    **parsed,
                }
        return outlines

    @staticmethod
    def _with_focus_override(profile: UserProfile, focus: str | None) -> UserProfile:
        cleaned = focus.strip() if focus else ""
        if not cleaned:
            return profile
        topics = list(profile.focus_topics)
        if cleaned.lower() not in {t.lower() for t in topics}:
            topics.append(cleaned)
        return profile.model_copy(update={"focus_topics": topics})

    @staticmethod
    def _score_items(
        items: Sequence[dict[str, Any]],
        profile: UserProfile,
        feedback: Sequence[Mapping[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[Any]]:
        scored: list[dict[str, Any]] = []
        breakdowns: list[Any] = []
        for item in items:
            breakdown = score_item(item, profile, feedback)
            enriched = dict(item)
            enriched["score"] = breakdown.total_score
            scored.append(enriched)
            breakdowns.append(breakdown)
        return scored, breakdowns

    @staticmethod
    def _get_source_row(conn: sqlite3.Connection, source_id: int) -> dict[str, Any] | None:
        row = conn.execute(
            """
            SELECT id, item_id, source_type, source_uid, external_id, url,
                   title, description, published_at, source_updated_at, metadata_json
            FROM sources WHERE id = ?
            """,
            (source_id,),
        ).fetchone()
        if row is None:
            return None
        source = dict(row)
        source["metadata"] = _loads_json(source.pop("metadata_json"), {})
        return source

    @staticmethod
    def _select_primary_artifact(artifacts: Sequence[dict[str, Any]]) -> dict[str, Any]:
        by_type = {row["artifact_type"]: row for row in artifacts}
        for kind in _OUTLINE_PRIORITY:
            if kind in by_type:
                return by_type[kind]
        return artifacts[0]

    @staticmethod
    def _segments_for_source_and_artifact(
        source: Mapping[str, Any],
        artifact: Mapping[str, Any],
    ) -> list[TranscriptSegment]:
        metadata = source.get("metadata") if isinstance(source.get("metadata"), Mapping) else {}
        if artifact.get("artifact_type") == "transcript":
            raw_segments = metadata.get("transcript_segments")
            if isinstance(raw_segments, Sequence) and not isinstance(raw_segments, (str, bytes)):
                segments: list[TranscriptSegment] = []
                for seg in raw_segments:
                    if isinstance(seg, Mapping) and str(seg.get("text", "")).strip():
                        start = max(0.0, float(seg.get("start", 0.0)))
                        duration = max(0.0, float(seg.get("duration", 0.0)))
                        speaker = str(seg["speaker"]).strip() if seg.get("speaker") else None
                        segments.append(
                            TranscriptSegment(
                                start=start,
                                duration=duration,
                                text=str(seg["text"]).strip(),
                                speaker=speaker,
                            )
                        )
                if segments:
                    return segments
        return _text_to_segments(str(artifact.get("content_text") or ""))

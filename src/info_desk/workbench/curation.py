"""Precision ranking, cross-source story clustering, dossier building, and export."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from info_desk.platform_utils import ensure_parent_directory
from info_desk.workbench.profile import UserProfile

ClusterRole = Literal["primary", "supporting", "analysis", "field_signal"]
SuggestedAction = Literal["Learn", "Test", "Watch", "Skip"]
BriefingPeriod = Literal["daily", "weekly", "topic"]
TrackLabel = Literal["A", "B", "C", "general"]

_HORIZON_SOURCE_TYPES = frozenset({
    "rss_entry",
    "podcast_episode",
    "youtube_video",
    "bilibili_video",
    "official_blog",
})

_ARXIV_ID_RE = re.compile(
    r"(?:arxiv\.org/(?:abs|pdf|html)/|arxiv:\s*)(\d{4}\.\d{4,5})(?:v\d+)?",
    re.IGNORECASE,
)
_BARE_ARXIV_RE = re.compile(r"^(\d{4}\.\d{4,5})(?:v\d+)?$")
_GITHUB_REPO_RE = re.compile(
    r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
_NON_SLUG_RE = re.compile(r"[^a-zA-Z0-9\u4e00-\u9fff_-]+")

_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "how", "in",
    "into", "is", "it", "its", "new", "of", "on", "or", "our", "paper", "release",
    "report", "review", "the", "to", "via", "with", "video", "podcast", "deep",
    "dive", "explained", "analysis", "official", "blog",
})

_SOURCE_TIERS: dict[str, int] = {
    "arxiv": 1,
    "hf_paper": 1,
    "hf_model": 1,
    "github_repo": 1,
    "official_blog": 1,
    "openreview": 1,
    "youtube_video": 2,
    "bilibili_video": 2,
    "podcast_episode": 2,
    "rss_entry": 2,
    "xhs_note": 3,
    "xhs_sidecar": 3,
    "reddit": 3,
    "community": 3,
    "aihot": 3,
}

_GITHUB_IGNORED_OWNERS = frozenset({"features", "topics", "explore", "orgs", "settings", "about"})


class ScoreBreakdown(BaseModel):
    """Deterministic, explainable ranking breakdown for one candidate item."""

    focus_match: float
    tier_weight: float
    evidence_quality: float
    resonance_bonus: float
    noise_penalty: float
    feedback_adjustment: float
    recency_adjustment: float = 0.0
    quality_adjustment: float = 0.0
    track: TrackLabel = "general"
    total_score: float
    reasons: list[str] = Field(default_factory=list)


class ClusterMember(BaseModel):
    """Membership entry linking an item to a StoryCluster with its assigned role."""

    item_id: int
    role: ClusterRole
    score: float = 0.0


class StoryCluster(BaseModel):
    """Soft cluster grouping heterogeneous sources covering the same story."""

    cluster_key: str
    title: str
    summary: str = ""
    signal_score: float = 0.0
    source_count: int = 0
    tier_mask: str = ""
    status: Literal["active", "archived"] = "active"
    members: list[ClusterMember] = Field(default_factory=list)
    shared_entities: list[str] = Field(default_factory=list)


class StoryDossier(BaseModel):
    """Agent-ready multi-perspective briefing dossier for one StoryCluster."""

    cluster_key: str
    title: str
    signal_score: float
    first_party_facts: list[dict[str, Any]] = Field(default_factory=list)
    deep_analysis: list[dict[str, Any]] = Field(default_factory=list)
    field_signals: list[dict[str, Any]] = Field(default_factory=list)
    cross_source_links: list[str] = Field(default_factory=list)
    suggested_action: SuggestedAction
    delta_notes: list[str] = Field(default_factory=list)
    artifact_outlines: dict[str, Any] = Field(default_factory=dict)


class BriefingRecord(BaseModel):
    """Structured briefing ready for SQLite persistence and Obsidian export."""

    title: str
    period: BriefingPeriod
    window_start: str | None = None
    window_end: str | None = None
    content_md: str
    tags: list[str] = Field(default_factory=list)
    source_count: int = 0
    item_decisions: dict[str, str] = Field(default_factory=dict)
    created_at: str | None = None


def _item_as_dict(item: Mapping[str, Any] | BaseModel) -> dict[str, Any]:
    if isinstance(item, BaseModel):
        return item.model_dump()
    return dict(item)


def _item_id(data: Mapping[str, Any]) -> int:
    raw = data.get("item_id")
    if raw is None:
        raw = data.get("id", 0)
    return int(raw)


def _item_sources(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = data.get("sources")
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return [dict(s) if isinstance(s, Mapping) else s.model_dump() for s in raw]
    if data.get("source_type"):
        return [dict(data)]
    return []


def _tier_for_source_type(source_type: str | None) -> int:
    if not source_type:
        return 3
    return _SOURCE_TIERS.get(source_type.strip().lower(), 3)


def _best_tier(data: Mapping[str, Any]) -> int:
    explicit = data.get("tier")
    if isinstance(explicit, int) and 1 <= explicit <= 3:
        return explicit
    sources = _item_sources(data)
    if not sources:
        return 3
    return min(_tier_for_source_type(str(s.get("source_type", ""))) for s in sources)


def _role_for_tier(tier: int) -> ClusterRole:
    if tier <= 1:
        return "primary"
    if tier == 2:
        return "analysis"
    return "field_signal"


def _term_matches(term: str, text_lower: str) -> bool:
    low = term.strip().lower()
    if not low:
        return False
    if low.isascii():
        return bool(re.search(rf"(?<![a-z0-9_]){re.escape(low)}(?![a-z0-9_])", text_lower))
    return low in text_lower


def _feedback_delta(signal: str) -> float:
    mapping = {
        "boost": 2.0,
        "learn": 1.2,
        "test": 1.5,
        "watch": 0.6,
        "skip": -1.5,
        "mute": -3.0,
    }
    return mapping.get(signal.strip().lower(), 0.0)


def _parse_iso_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _best_item_timestamp(data: Mapping[str, Any], sources: Sequence[Mapping[str, Any]]) -> datetime | None:
    candidates: list[datetime] = []
    for src in sources:
        for key in ("published_at", "source_updated_at"):
            dt = _parse_iso_dt(src.get(key))
            if dt is not None:
                candidates.append(dt)
    if candidates:
        return max(candidates)
    for key in ("published_at", "updated_at", "first_seen_at"):
        dt = _parse_iso_dt(data.get(key))
        if dt is not None:
            return dt
    return None


def _match_topic_list(
    topics: Sequence[str],
    title_lower: str,
    text_lower: str,
    *,
    title_weight: float,
    body_weight: float,
) -> tuple[float, list[str]]:
    score = 0.0
    matched: list[str] = []
    for topic in topics:
        if _term_matches(topic, title_lower):
            score += title_weight
            matched.append(topic)
        elif _term_matches(topic, text_lower):
            score += body_weight
            matched.append(topic)
    return score, matched


def score_item(
    item: Mapping[str, Any] | BaseModel,
    profile: UserProfile | None = None,
    feedback_history: Sequence[Mapping[str, Any]] | None = None,
    *,
    now: datetime | None = None,
) -> ScoreBreakdown:
    """Compute a deterministic, explainable precision score for one item."""
    data = _item_as_dict(item)
    active_profile = profile or UserProfile()
    title = str(data.get("title", ""))
    summary = str(data.get("summary") or data.get("description") or "")
    notes = str(data.get("notes") or "")
    raw_text = f"{title}\n{summary}\n{notes}"
    text_lower = raw_text.lower()
    title_lower = title.lower()
    reasons: list[str] = []
    sources = _item_sources(data)
    source_types = {str(s.get("source_type", "")).lower() for s in sources if s.get("source_type")}

    track: TrackLabel = "general"
    has_tracks = active_profile.has_tracks()
    if has_tracks:
        score_a, matched_a = _match_topic_list(
            active_profile.track_a_topics, title_lower, text_lower, title_weight=3.0, body_weight=1.5
        )
        score_b, matched_b = _match_topic_list(
            active_profile.track_b_topics, title_lower, text_lower, title_weight=2.0, body_weight=1.0
        )
        score_c, matched_c = _match_topic_list(
            active_profile.track_c_topics, title_lower, text_lower, title_weight=1.5, body_weight=0.8
        )
        score_f, matched_f = _match_topic_list(
            active_profile.focus_topics, title_lower, text_lower, title_weight=2.0, body_weight=1.0
        )
        focus_match = min(score_a + score_b + score_c + score_f, 7.5)
        if score_a > 0 and score_a >= score_b:
            track = "A"
        elif score_b > 0:
            track = "B"
        elif score_c > 0 or bool(source_types & _HORIZON_SOURCE_TYPES):
            track = "C"
        if matched_a:
            reasons.append(f"track A matched: {', '.join(matched_a[:5])}")
        if matched_b:
            reasons.append(f"track B matched: {', '.join(matched_b[:5])}")
        if matched_c:
            reasons.append(f"track C matched: {', '.join(matched_c[:5])}")
        if matched_f:
            reasons.append(f"focus_topics matched: {', '.join(matched_f[:5])}")
    else:
        focus_match, matched_topics = _match_topic_list(
            active_profile.focus_topics, title_lower, text_lower, title_weight=2.0, body_weight=1.0
        )
        focus_match = min(focus_match, 6.0)
        if matched_topics:
            reasons.append(f"focus_topics matched: {', '.join(matched_topics[:5])}")

    tier = _best_tier(data)
    tier_weight = {1: 2.5, 2: 1.5, 3: 0.5}[tier]
    reasons.append(f"source tier {tier} (+{tier_weight:.1f})")

    evidence_quality = 0.0
    if data.get("code_status") == "detected":
        evidence_quality += 1.5
        reasons.append("official or linked code detected (+1.5)")
    if source_types & {"arxiv", "openreview"}:
        evidence_quality += 0.8
        reasons.append("paper record present (+0.8)")
    if "github_repo" in source_types:
        evidence_quality += 0.7
        reasons.append("github repository present (+0.7)")
    if data.get("has_transcript") or data.get("transcript_status") == "fetched_subtitle":
        evidence_quality += 0.5
        reasons.append("transcript artifact available (+0.5)")
    for src in sources:
        meta = src.get("metadata") if isinstance(src.get("metadata"), Mapping) else {}
        fav_ratio = meta.get("fav_ratio")
        if isinstance(fav_ratio, (int, float)) and fav_ratio >= 0.05:
            evidence_quality += 0.6
            reasons.append(f"high fav_ratio={fav_ratio:.2f} (+0.6)")
            break
    evidence_quality = min(evidence_quality, 4.0)

    quality_adjustment = 0.0
    if source_types == {"github_repo"}:
        stars_values = [
            int(src["metadata"]["stargazers_count"])
            for src in sources
            if isinstance(src.get("metadata"), Mapping)
            and isinstance(src["metadata"].get("stargazers_count"), int)
            and not isinstance(src["metadata"].get("stargazers_count"), bool)
        ]
        if stars_values:
            max_stars = max(stars_values)
            if max_stars < 10:
                quality_adjustment -= 1.5
                reasons.append(f"low-star standalone repo ({max_stars} stars, -1.5)")
            elif max_stars >= 200:
                quality_adjustment += 0.5
                reasons.append(f"high-traction repo ({max_stars} stars, +0.5)")

    recency_adjustment = 0.0
    item_dt = _best_item_timestamp(data, sources)
    if item_dt is not None:
        ref_now = now or datetime.now(UTC)
        age_days = (ref_now - item_dt).total_seconds() / 86_400.0
        if age_days > 30.0:
            recency_adjustment = -1.2
            reasons.append(f"stale item ({int(age_days)}d old, -1.2)")
        elif age_days > 14.0:
            recency_adjustment = -0.5
            reasons.append(f"aging item ({int(age_days)}d old, -0.5)")

    resonance_bonus = 0.0
    matched_boosters: list[str] = []
    for booster in active_profile.signal_boosters:
        if _term_matches(booster, text_lower):
            resonance_bonus += 1.0
            matched_boosters.append(booster)
    if matched_boosters:
        reasons.append(f"signal_boosters matched: {', '.join(matched_boosters[:5])}")
    if len(source_types) >= 2:
        bonus = min(1.5, 0.5 * (len(source_types) - 1))
        resonance_bonus += bonus
        reasons.append(f"cross-source corroboration across {len(source_types)} types (+{bonus:.1f})")
    resonance_bonus = min(resonance_bonus, 4.0)

    noise_penalty = 0.0
    matched_noise: list[str] = []
    for noise in active_profile.noise_filters:
        if _term_matches(noise, text_lower):
            noise_penalty -= 2.5
            matched_noise.append(noise)
    noise_penalty = max(noise_penalty, -7.5)
    if matched_noise:
        reasons.append(f"noise_filters matched: {', '.join(matched_noise[:5])}")

    feedback_adjustment = 0.0
    current_id = _item_id(data)
    if feedback_history:
        for entry in feedback_history:
            if int(entry.get("item_id", -1)) == current_id:
                delta = _feedback_delta(str(entry.get("signal", "")))
                if delta:
                    feedback_adjustment += delta
                    reasons.append(f"feedback '{entry.get('signal')}' ({delta:+.1f})")
    feedback_adjustment = max(-5.0, min(5.0, feedback_adjustment))

    total = round(
        focus_match
        + tier_weight
        + evidence_quality
        + resonance_bonus
        + noise_penalty
        + feedback_adjustment
        + recency_adjustment
        + quality_adjustment,
        4,
    )
    return ScoreBreakdown(
        focus_match=round(focus_match, 4),
        tier_weight=round(tier_weight, 4),
        evidence_quality=round(evidence_quality, 4),
        resonance_bonus=round(resonance_bonus, 4),
        noise_penalty=round(noise_penalty, 4),
        feedback_adjustment=round(feedback_adjustment, 4),
        recency_adjustment=round(recency_adjustment, 4),
        quality_adjustment=round(quality_adjustment, 4),
        track=track,
        total_score=total,
        reasons=reasons,
    )


def select_quota_radar(
    ranked_pairs: Sequence[tuple[dict[str, Any], ScoreBreakdown]],
    *,
    limit: int,
    quotas: tuple[float, float, float] = (0.5, 0.3, 0.2),
) -> tuple[list[tuple[dict[str, Any], ScoreBreakdown]], dict[str, int]]:
    """Select up to `limit` items using A/B/C track quotas with highest-score backfill."""
    if limit <= 0 or not ranked_pairs:
        return [], {"A": 0, "B": 0, "C": 0, "general": 0}
    if limit < 3:
        chosen = list(ranked_pairs[:limit])
    else:
        _q_a, q_b, q_c = quotas
        slot_c = max(1, round(limit * q_c))
        slot_b = max(1, round(limit * q_b))
        slot_a = max(1, limit - slot_b - slot_c)
        target_slots = {"A": slot_a, "B": slot_b, "C": slot_c}

        by_track: dict[str, list[tuple[dict[str, Any], ScoreBreakdown]]] = {
            "A": [],
            "B": [],
            "C": [],
            "general": [],
        }
        for pair in ranked_pairs:
            by_track.setdefault(pair[1].track, []).append(pair)

        chosen = []
        chosen_ids: set[int] = set()
        for label in ("A", "B", "C"):
            for pair in by_track[label][: target_slots[label]]:
                iid = _item_id(pair[0])
                if iid not in chosen_ids:
                    chosen.append(pair)
                    chosen_ids.add(iid)

        if len(chosen) < limit:
            for pair in ranked_pairs:
                if len(chosen) >= limit:
                    break
                iid = _item_id(pair[0])
                if iid not in chosen_ids:
                    chosen.append(pair)
                    chosen_ids.add(iid)

    counts = {"A": 0, "B": 0, "C": 0, "general": 0}
    for _item, brk in chosen:
        counts[brk.track] = counts.get(brk.track, 0) + 1
    return chosen, counts


def _normalize_arxiv_id(value: str) -> str | None:
    stripped = value.strip()
    bare = _BARE_ARXIV_RE.match(stripped)
    if bare:
        return bare.group(1)
    match = _ARXIV_ID_RE.search(stripped)
    return match.group(1) if match else None


def _normalize_github_repo(value: str) -> str | None:
    match = _GITHUB_REPO_RE.search(value)
    if not match:
        return None
    owner = match.group(1).lower()
    repo = match.group(2).lower().removesuffix(".git")
    if owner in _GITHUB_IGNORED_OWNERS or not repo:
        return None
    return f"{owner}/{repo}"


def _extract_entities(data: Mapping[str, Any]) -> tuple[set[str], set[str]]:
    entities: set[str] = set()
    urls: set[str] = set()

    text_blobs = [
        str(data.get("title", "")),
        str(data.get("summary") or data.get("description") or ""),
    ]
    raw_links = data.get("extracted_links")
    if isinstance(raw_links, Sequence) and not isinstance(raw_links, (str, bytes)):
        for link in raw_links:
            if isinstance(link, Mapping):
                target_url = str(link.get("target_url") or link.get("url") or "").strip()
                target_ext = str(link.get("target_external_id", "")).strip()
                target_type = str(link.get("target_source_type", "")).lower()
                if target_url:
                    urls.add(target_url)
                    text_blobs.append(target_url)
                if target_type in {"arxiv", "hf_paper"} and target_ext:
                    aid = _normalize_arxiv_id(target_ext)
                    if aid:
                        entities.add(f"arxiv:{aid}")
                elif target_type == "github_repo" and "/" in target_ext:
                    entities.add(f"github:{target_ext.lower().removesuffix('.git')}")

    for src in _item_sources(data):
        stype = str(src.get("source_type", "")).lower()
        ext_id = str(src.get("external_id", "")).strip()
        url = str(src.get("url", "")).strip()
        if url:
            urls.add(url)
            text_blobs.append(url)
        if stype in {"arxiv", "hf_paper"} and ext_id:
            aid = _normalize_arxiv_id(ext_id)
            if aid:
                entities.add(f"arxiv:{aid}")
        elif stype == "github_repo" and "/" in ext_id:
            entities.add(f"github:{ext_id.lower().removesuffix('.git')}")
        src_desc = str(src.get("description", ""))
        if src_desc:
            text_blobs.append(src_desc)
        src_links = src.get("extracted_links")
        if isinstance(src_links, Sequence) and not isinstance(src_links, (str, bytes)):
            for link in src_links:
                if isinstance(link, Mapping):
                    target_url = str(link.get("target_url") or link.get("url") or "").strip()
                    if target_url:
                        urls.add(target_url)
                        text_blobs.append(target_url)

    combined = "\n".join(text_blobs)
    for match in _ARXIV_ID_RE.finditer(combined):
        entities.add(f"arxiv:{match.group(1)}")
    for match in _GITHUB_REPO_RE.finditer(combined):
        repo = _normalize_github_repo(match.group(0))
        if repo:
            entities.add(f"github:{repo}")

    return entities, urls


def _title_tokens(title: str) -> set[str]:
    tokens: set[str] = set()
    for word in _ASCII_TOKEN_RE.findall(title.lower()):
        norm = word.strip("._-")
        if len(norm) >= 2 and norm not in _STOPWORDS:
            tokens.add(norm)
    for run in _CJK_RUN_RE.findall(title):
        if len(run) == 2:
            tokens.add(run)
        elif len(run) >= 3:
            for idx in range(len(run) - 1):
                tokens.add(run[idx : idx + 2])
    return tokens


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    inter = len(left & right)
    if inter == 0:
        return 0.0
    return inter / len(left | right)


class _UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            if ra < rb:
                self.parent[rb] = ra
            else:
                self.parent[ra] = rb


def cluster_stories(
    items: Sequence[Mapping[str, Any] | BaseModel],
    *,
    similarity_threshold: float = 0.35,
) -> list[StoryCluster]:
    """Group heterogeneous items into multi-tier story clusters."""
    normalized = [_item_as_dict(item) for item in items]
    if not normalized:
        return []

    n = len(normalized)
    uf = _UnionFind(n)
    entities_list: list[set[str]] = []
    tokens_list: list[set[str]] = []
    entity_index: dict[str, int] = {}

    for idx, data in enumerate(normalized):
        entities, _urls = _extract_entities(data)
        entities_list.append(entities)
        tokens_list.append(_title_tokens(str(data.get("title", ""))))
        for ent in sorted(entities):
            if ent in entity_index:
                uf.union(entity_index[ent], idx)
            else:
                entity_index[ent] = idx

    for i in range(n):
        if not tokens_list[i]:
            continue
        for j in range(i + 1, n):
            if uf.find(i) == uf.find(j) or not tokens_list[j]:
                continue
            if _jaccard(tokens_list[i], tokens_list[j]) >= similarity_threshold:
                uf.union(i, j)

    groups: dict[int, list[int]] = {}
    for idx in range(n):
        groups.setdefault(uf.find(idx), []).append(idx)

    clusters: list[StoryCluster] = []
    for member_indices in groups.values():
        member_indices.sort(key=lambda idx: (_best_tier(normalized[idx]), _item_id(normalized[idx])))
        lead = normalized[member_indices[0]]
        tiers = sorted({_best_tier(normalized[idx]) for idx in member_indices})
        shared_entities = sorted({ent for idx in member_indices for ent in entities_list[idx]})

        seed = "|".join(shared_entities) if shared_entities else str(lead.get("title", "")).lower()
        cluster_key = "story_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]

        members: list[ClusterMember] = []
        base_score = 0.0
        for idx in member_indices:
            data = normalized[idx]
            tier = _best_tier(data)
            item_score = float(data.get("score") or {1: 2.5, 2: 1.5, 3: 0.5}[tier])
            base_score = max(base_score, item_score)
            members.append(
                ClusterMember(
                    item_id=_item_id(data),
                    role=_role_for_tier(tier),
                    score=round(item_score, 4),
                )
            )

        tier_bonus = 0.75 * max(0, len(tiers) - 1)
        source_bonus = 0.35 * min(max(0, len(members) - 1), 4)
        signal_score = round(base_score + tier_bonus + source_bonus, 4)

        clusters.append(
            StoryCluster(
                cluster_key=cluster_key,
                title=str(lead.get("title", "")).strip(),
                summary=str(lead.get("summary") or lead.get("description") or "").strip()[:800],
                signal_score=signal_score,
                source_count=len(members),
                tier_mask=",".join(str(t) for t in tiers),
                status="active",
                members=members,
                shared_entities=shared_entities,
            )
        )

    clusters.sort(key=lambda c: (-c.signal_score, c.cluster_key))
    return clusters


def _member_snapshot(data: Mapping[str, Any], member: ClusterMember) -> dict[str, Any]:
    sources = _item_sources(data)
    urls = [str(s.get("url", "")) for s in sources if s.get("url")]
    return {
        "item_id": member.item_id,
        "role": member.role,
        "score": member.score,
        "title": str(data.get("title", "")).strip(),
        "summary": str(data.get("summary") or data.get("description") or "").strip()[:1500],
        "source_types": sorted({str(s.get("source_type", "")) for s in sources if s.get("source_type")}),
        "urls": urls,
        "code_status": str(data.get("code_status", "unknown")),
    }


def build_story_dossier(
    cluster: StoryCluster,
    items: Sequence[Mapping[str, Any] | BaseModel],
    artifact_outlines: Mapping[str | int, Any] | None = None,
) -> StoryDossier:
    """Produce an Agent-ready multi-perspective StoryDossier."""
    by_id = {_item_id(d): d for d in (_item_as_dict(item) for item in items)}
    first_party: list[dict[str, Any]] = []
    deep_analysis: list[dict[str, Any]] = []
    field_signals: list[dict[str, Any]] = []
    cross_links: set[str] = set()
    matched_outlines: dict[str, Any] = {}
    has_code = False

    for member in cluster.members:
        data = by_id.get(member.item_id)
        if data is None:
            continue
        snap = _member_snapshot(data, member)
        if snap["code_status"] == "detected":
            has_code = True
        if member.role in {"primary", "supporting"}:
            first_party.append(snap)
        elif member.role == "analysis":
            deep_analysis.append(snap)
        else:
            field_signals.append(snap)

        entities, urls = _extract_entities(data)
        cross_links.update(urls)
        cross_links.update(entities)
        if "github_repo" in snap["source_types"]:
            has_code = True

        if artifact_outlines:
            if member.item_id in artifact_outlines:
                matched_outlines[str(member.item_id)] = artifact_outlines[member.item_id]
            elif str(member.item_id) in artifact_outlines:
                matched_outlines[str(member.item_id)] = artifact_outlines[str(member.item_id)]
            for src in _item_sources(data):
                sid = src.get("id") or src.get("source_id")
                if sid is not None and (sid in artifact_outlines or str(sid) in artifact_outlines):
                    val = artifact_outlines.get(sid, artifact_outlines.get(str(sid)))
                    matched_outlines[str(sid)] = val

    delta_notes: list[str] = []
    tiers_present = [t for t in cluster.tier_mask.split(",") if t]
    if cluster.source_count <= 1:
        delta_notes.append("Early signal: single source only; corroborate before treating as trend.")
    else:
        delta_notes.append(
            f"Multi-source coverage: {cluster.source_count} items across tiers [{cluster.tier_mask}]."
        )
    if not first_party:
        delta_notes.append("Missing first-party primary evidence (paper, repo, or official release).")
    if has_code:
        delta_notes.append("Code or repository detected; feasible to design a baseline comparison.")
    if len(tiers_present) >= 2:
        delta_notes.append("Cross-tier corroboration present between primary and commentary sources.")

    suggested_action: SuggestedAction
    if cluster.signal_score < 2.0:
        suggested_action = "Skip"
    elif first_party and has_code and cluster.signal_score >= 3.5:
        suggested_action = "Test"
    elif (first_party or deep_analysis) and cluster.signal_score >= 2.5:
        suggested_action = "Learn"
    else:
        suggested_action = "Watch"

    return StoryDossier(
        cluster_key=cluster.cluster_key,
        title=cluster.title,
        signal_score=cluster.signal_score,
        first_party_facts=first_party,
        deep_analysis=deep_analysis,
        field_signals=field_signals,
        cross_source_links=sorted(cross_links),
        suggested_action=suggested_action,
        delta_notes=delta_notes,
        artifact_outlines=matched_outlines,
    )


def _yaml_scalar(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _slugify(value: str) -> str:
    cleaned = _NON_SLUG_RE.sub("-", value.strip().lower()).strip("-_")
    return (cleaned[:80] or "briefing").strip("-_")


def export_briefing_markdown(
    briefing: BriefingRecord,
    output_dir: Path | str,
    *,
    filename: str | None = None,
) -> Path:
    """Export an Obsidian-compatible Markdown briefing safely inside output_dir."""
    root = Path(output_dir).expanduser().resolve()
    ensure_parent_directory(root)

    created = briefing.created_at or datetime.now(UTC).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )
    date_part = created[:10] if len(created) >= 10 else datetime.now(UTC).strftime("%Y-%m-%d")

    if filename is not None:
        candidate_name = filename.strip()
        if not candidate_name or "/" in candidate_name or "\\" in candidate_name:
            raise ValueError("filename must be a plain file name without directory separators")
        if ".." in candidate_name:
            raise ValueError("filename must not contain path traversal segments")
        if not candidate_name.endswith(".md"):
            candidate_name = f"{candidate_name}.md"
    else:
        candidate_name = f"{date_part}-{briefing.period}-{_slugify(briefing.title)}.md"

    target = (root / candidate_name).resolve()
    if not target.is_relative_to(root):
        raise ValueError("Refusing to write briefing outside output_dir")

    frontmatter = [
        "---",
        f"title: {_yaml_scalar(briefing.title)}",
        f"date: {_yaml_scalar(date_part)}",
        f"period: {_yaml_scalar(briefing.period)}",
        f"source_count: {int(briefing.source_count)}",
    ]
    if briefing.window_start:
        frontmatter.append(f"window_start: {_yaml_scalar(briefing.window_start)}")
    if briefing.window_end:
        frontmatter.append(f"window_end: {_yaml_scalar(briefing.window_end)}")
    if briefing.tags:
        frontmatter.append("tags:")
        for tag in briefing.tags:
            frontmatter.append(f"  - {_yaml_scalar(str(tag))}")
    else:
        frontmatter.append("tags: []")
    frontmatter.append("---")
    frontmatter.append("")

    body = briefing.content_md.rstrip() + "\n"
    target.write_text("\n".join(frontmatter) + "\n" + body, encoding="utf-8")
    return target

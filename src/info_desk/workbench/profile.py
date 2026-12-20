"""Personal customization loaders for profile.md and subscriptions.toml."""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator

SubscriptionKind = Literal["rss", "podcast", "youtube", "bilibili", "xhs_sidecar"]

_SUBSCRIPTION_KINDS: tuple[SubscriptionKind, ...] = (
    "rss",
    "podcast",
    "youtube",
    "bilibili",
    "xhs_sidecar",
)

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)

_SECTION_ALIASES: dict[str, str] = {
    "focus": "focus_topics",
    "focus topics": "focus_topics",
    "topics": "focus_topics",
    "关注": "focus_topics",
    "重点关注": "focus_topics",
    "研究方向": "focus_topics",
    "track a": "track_a_topics",
    "primary": "track_a_topics",
    "primary focus": "track_a_topics",
    "core": "track_a_topics",
    "主航道": "track_a_topics",
    "主攻方向": "track_a_topics",
    "核心主线": "track_a_topics",
    "track b": "track_b_topics",
    "adjacent": "track_b_topics",
    "transfer": "track_b_topics",
    "跨界方法": "track_b_topics",
    "相邻方向": "track_b_topics",
    "方法迁移": "track_b_topics",
    "track c": "track_c_topics",
    "horizon": "track_c_topics",
    "breadth": "track_c_topics",
    "广角视野": "track_c_topics",
    "视野拓展": "track_c_topics",
    "跨学科视野": "track_c_topics",
    "current context": "current_context",
    "context": "current_context",
    "active projects": "current_context",
    "当前上下文": "current_context",
    "当前课题": "current_context",
    "在研项目": "current_context",
    "review lens": "review_lens",
    "review questions": "review_lens",
    "questions": "review_lens",
    "审稿追问": "review_lens",
    "追问清单": "review_lens",
    "boost": "signal_boosters",
    "boosters": "signal_boosters",
    "signal boosters": "signal_boosters",
    "signals": "signal_boosters",
    "信号增强": "signal_boosters",
    "加分": "signal_boosters",
    "mute": "noise_filters",
    "muted": "noise_filters",
    "noise": "noise_filters",
    "noise filters": "noise_filters",
    "filter": "noise_filters",
    "filters": "noise_filters",
    "ignore": "noise_filters",
    "屏蔽": "noise_filters",
    "过滤": "noise_filters",
    "降噪": "noise_filters",
}

_HEADING_SPLIT_RE = re.compile(r"[:：—–\-|(（]")


def _resolve_section_alias(raw_heading: str) -> str | None:
    title = raw_heading.strip().lower()
    if title in _SECTION_ALIASES:
        return _SECTION_ALIASES[title]
    prefix = _HEADING_SPLIT_RE.split(title, maxsplit=1)[0].strip()
    return _SECTION_ALIASES.get(prefix)


class UserProfile(BaseModel):
    """Structured preferences parsed from profile.md."""

    focus_topics: list[str] = Field(default_factory=list)
    track_a_topics: list[str] = Field(default_factory=list)
    track_b_topics: list[str] = Field(default_factory=list)
    track_c_topics: list[str] = Field(default_factory=list)
    current_context: list[str] = Field(default_factory=list)
    review_lens: list[str] = Field(default_factory=list)
    signal_boosters: list[str] = Field(default_factory=list)
    noise_filters: list[str] = Field(default_factory=list)
    raw_markdown: str = ""

    def has_tracks(self) -> bool:
        return bool(self.track_a_topics or self.track_b_topics or self.track_c_topics)


class SubscriptionEntry(BaseModel):
    """One typed subscription entry inside subscriptions.toml."""

    kind: SubscriptionKind
    name: str
    tier: int = Field(default=2, ge=1, le=3)
    tags: list[str] = Field(default_factory=list)
    auto_transcribe: bool = False
    min_fav_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    language: str | None = None
    enabled: bool = True
    url: str | None = None
    channel_id: str | None = None
    mid: str | None = None
    media_id: str | None = None
    endpoint: str | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("subscription name must be non-empty")
        return cleaned

    @field_validator("tags")
    @classmethod
    def _clean_tags(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for tag in value:
            norm = tag.strip()
            if norm and norm.lower() not in seen:
                cleaned.append(norm)
                seen.add(norm.lower())
        return cleaned

    @field_validator("url", "endpoint")
    @classmethod
    def _validate_http_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return None
        parsed = urlparse(stripped)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("subscription URL/endpoint must use http or https with a host")
        return stripped


class SubscriptionsConfig(BaseModel):
    """Typed subscription lists across all supported personal intelligence channels."""

    rss: list[SubscriptionEntry] = Field(default_factory=list)
    podcast: list[SubscriptionEntry] = Field(default_factory=list)
    youtube: list[SubscriptionEntry] = Field(default_factory=list)
    bilibili: list[SubscriptionEntry] = Field(default_factory=list)
    xhs_sidecar: list[SubscriptionEntry] = Field(default_factory=list)

    def all_entries(self, *, enabled_only: bool = True) -> list[SubscriptionEntry]:
        entries: list[SubscriptionEntry] = []
        for kind in _SUBSCRIPTION_KINDS:
            for entry in getattr(self, kind):
                if not enabled_only or entry.enabled:
                    entries.append(entry)
        return entries

    def by_kind(
        self, kind: SubscriptionKind, *, enabled_only: bool = True
    ) -> list[SubscriptionEntry]:
        return [entry for entry in getattr(self, kind) if not enabled_only or entry.enabled]


def _default_home() -> Path:
    return Path(os.environ.get("INFO_DESK_HOME", "~/.information-desk")).expanduser()


def _resolve_config_file(home_or_path: Path | str | None, filename: str) -> Path:
    if home_or_path is None:
        return _default_home() / filename
    candidate = Path(home_or_path).expanduser()
    if candidate.is_file() or candidate.suffix.lower() in {".md", ".toml"}:
        return candidate
    return candidate / filename


def _strip_bullet_formatting(text: str) -> str:
    cleaned = text.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {"`", "*"}:
        cleaned = cleaned[1:-1].strip()
    return re.sub(r"\s+", " ", cleaned)


def parse_profile_markdown(markdown: str) -> UserProfile:
    """Parse Focus/Track, Current Context, Review Lens, Boost, and Mute sections."""
    stripped_comments = _HTML_COMMENT_RE.sub("", markdown)
    sections: dict[str, list[str]] = {
        "focus_topics": [],
        "track_a_topics": [],
        "track_b_topics": [],
        "track_c_topics": [],
        "current_context": [],
        "review_lens": [],
        "signal_boosters": [],
        "noise_filters": [],
    }
    seen: dict[str, set[str]] = {key: set() for key in sections}
    active_section: str | None = None

    for line in stripped_comments.splitlines():
        heading = _HEADING_RE.match(line)
        if heading:
            active_section = _resolve_section_alias(heading.group(1))
            continue
        if active_section is None:
            continue
        bullet = _BULLET_RE.match(line)
        if not bullet:
            continue
        item = _strip_bullet_formatting(bullet.group(1))
        if item and item.lower() not in seen[active_section]:
            sections[active_section].append(item)
            seen[active_section].add(item.lower())

    return UserProfile(
        focus_topics=sections["focus_topics"],
        track_a_topics=sections["track_a_topics"],
        track_b_topics=sections["track_b_topics"],
        track_c_topics=sections["track_c_topics"],
        current_context=sections["current_context"],
        review_lens=sections["review_lens"],
        signal_boosters=sections["signal_boosters"],
        noise_filters=sections["noise_filters"],
        raw_markdown=markdown,
    )


def load_user_profile(home_or_path: Path | str | None = None) -> UserProfile:
    """Load profile.md from INFO_DESK_HOME or an explicit path; missing returns defaults."""
    path = _resolve_config_file(home_or_path, "profile.md")
    if not path.exists():
        return UserProfile()
    return parse_profile_markdown(path.read_text(encoding="utf-8"))


def parse_subscriptions_toml(toml_text: str) -> SubscriptionsConfig:
    """Parse subscriptions.toml text into typed SubscriptionsConfig."""
    raw = tomllib.loads(toml_text)
    payload: dict[str, list[dict[str, Any]]] = {}
    for kind in _SUBSCRIPTION_KINDS:
        items = raw.get(kind, [])
        if not isinstance(items, list):
            raise TypeError(f"[{kind}] must be an array of tables ([[{kind}]])")
        typed_items: list[dict[str, Any]] = []
        for entry in items:
            if not isinstance(entry, dict):
                raise TypeError(f"each [[{kind}]] entry must be a TOML table")
            row = dict(entry)
            row["kind"] = kind
            typed_items.append(row)
        payload[kind] = typed_items
    return SubscriptionsConfig.model_validate(payload)


def load_subscriptions(home_or_path: Path | str | None = None) -> SubscriptionsConfig:
    """Load subscriptions.toml from INFO_DESK_HOME or an explicit path."""
    path = _resolve_config_file(home_or_path, "subscriptions.toml")
    if not path.exists():
        return SubscriptionsConfig()
    return parse_subscriptions_toml(path.read_text(encoding="utf-8"))


def render_default_profile_md() -> str:
    """Render a starter profile.md file users can edit directly."""
    return (
        "# Intelligence Profile\n\n"
        "<!-- Edit the bullet lists below to tune ranking and filtering locally. -->\n\n"
        "## Focus\n"
        "- Vision-Language-Action (VLA)\n"
        "- Embodied AI & robotics manipulation\n"
        "- Autonomous coding agents\n\n"
        "## Boost\n"
        "- open weights\n"
        "- official code\n"
        "- ablation study\n"
        "- hardware evaluation\n\n"
        "## Mute\n"
        "- giveaway\n"
        "- sponsored post\n"
        "- crypto airdrop\n"
    )


def render_default_subscriptions_toml() -> str:
    """Render a starter subscriptions.toml file covering all 5 channel types."""
    return (
        "# Personal Intelligence Desk subscriptions\n"
        "# Tier 1: first-party sources, Tier 2: deep analysis, Tier 3: field signals\n\n"
        "[[rss]]\n"
        'name = "Example Lab Blog"\n'
        "tier = 1\n"
        'url = "https://example.org/feed.xml"\n'
        'tags = ["research", "robotics"]\n'
        "auto_transcribe = false\n"
        'language = "en"\n'
        "enabled = false\n\n"
        "[[podcast]]\n"
        'name = "Example AI Podcast"\n'
        "tier = 2\n"
        'url = "https://example.org/podcast.rss"\n'
        'tags = ["podcast", "deep-dive"]\n'
        "auto_transcribe = true\n"
        'language = "en"\n'
        "enabled = false\n\n"
        "[[youtube]]\n"
        'name = "Example Research Channel"\n'
        "tier = 2\n"
        'channel_id = "UC0000000000000000000000"\n'
        'tags = ["video", "tutorial"]\n'
        "auto_transcribe = false\n"
        'language = "en"\n'
        "enabled = false\n\n"
        "[[bilibili]]\n"
        'name = "Example Bilibili Favorites"\n'
        "tier = 2\n"
        'media_id = "123456789"\n'
        "min_fav_ratio = 0.05\n"
        'tags = ["bilibili", "curated"]\n'
        "auto_transcribe = false\n"
        'language = "zh"\n'
        "enabled = false\n\n"
        "[[xhs_sidecar]]\n"
        'name = "Local XHS Sidecar"\n'
        "tier = 3\n"
        'endpoint = "http://127.0.0.1:8765"\n'
        'tags = ["field-signal", "community"]\n'
        "auto_transcribe = false\n"
        'language = "zh"\n'
        "enabled = false\n"
    )

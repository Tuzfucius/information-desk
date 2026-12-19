from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from info_desk.workbench.profile import (
    SubscriptionsConfig,
    UserProfile,
    load_subscriptions,
    load_user_profile,
    parse_profile_markdown,
    parse_subscriptions_toml,
    render_default_profile_md,
    render_default_subscriptions_toml,
)


def test_default_profile_round_trips() -> None:
    md = render_default_profile_md()
    profile = parse_profile_markdown(md)
    assert "Vision-Language-Action (VLA)" in profile.focus_topics
    assert "open weights" in profile.signal_boosters
    assert "giveaway" in profile.noise_filters
    assert profile.raw_markdown == md


def test_parse_profile_bilingual_headings_and_dedup() -> None:
    md = """
# My Desk
<!-- ## Mute
- ignored comment item
-->

## 重点关注
- 具身智能
- `VLA`
- vla
* *Diffusion Policy*

## Signal Boosters
1. official code
2. ablation study

## 过滤
- 抽奖
- Sponsored Post
"""
    profile = parse_profile_markdown(md)
    assert profile.focus_topics == ["具身智能", "VLA", "Diffusion Policy"]
    assert profile.signal_boosters == ["official code", "ablation study"]
    assert profile.noise_filters == ["抽奖", "Sponsored Post"]


def test_load_missing_files_returns_safe_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INFO_DESK_HOME", str(tmp_path / "nonexistent"))
    assert load_user_profile() == UserProfile()
    assert load_subscriptions() == SubscriptionsConfig()


def test_load_profile_and_subscriptions_from_home(tmp_path: Path) -> None:
    (tmp_path / "profile.md").write_text(render_default_profile_md(), encoding="utf-8")
    (tmp_path / "subscriptions.toml").write_text(
        render_default_subscriptions_toml(), encoding="utf-8"
    )
    profile = load_user_profile(tmp_path)
    subs = load_subscriptions(tmp_path)
    assert len(profile.focus_topics) >= 1
    assert len(subs.all_entries(enabled_only=False)) == 5
    assert subs.all_entries(enabled_only=True) == []


def test_parse_subscriptions_all_channels_and_filtering() -> None:
    toml_text = """
[[rss]]
name = "BAIR Blog"
tier = 1
url = "https://bair.berkeley.edu/blog/feed.xml"
tags = ["robotics", "Robotics", "research"]
enabled = true

[[podcast]]
name = "Latent Space"
tier = 2
url = "https://example.org/pod.xml"
auto_transcribe = true
enabled = false

[[youtube]]
name = "Yannic"
tier = 2
channel_id = "UCbfYPyITQ-7l4upoX8nvctg"
enabled = true

[[bilibili]]
name = "AI Favorites"
tier = 2
media_id = "999"
min_fav_ratio = 0.08
language = "zh"
enabled = true

[[xhs_sidecar]]
name = "XHS Local"
tier = 3
endpoint = "http://127.0.0.1:8765"
enabled = true
"""
    cfg = parse_subscriptions_toml(toml_text)
    assert len(cfg.all_entries(enabled_only=True)) == 4
    assert len(cfg.by_kind("podcast", enabled_only=True)) == 0
    assert len(cfg.by_kind("podcast", enabled_only=False)) == 1
    assert cfg.rss[0].tags == ["robotics", "research"]
    assert cfg.bilibili[0].min_fav_ratio == pytest.approx(0.08)


@pytest.mark.parametrize(
    "bad_toml",
    [
        '[[rss]]\nname = "   "\ntier = 1\n',
        '[[rss]]\nname = "Bad Tier"\ntier = 4\n',
        '[[bilibili]]\nname = "Bad Ratio"\nmin_fav_ratio = 1.5\n',
        '[[rss]]\nname = "Bad Scheme"\nurl = "file:///etc/passwd"\n',
        '[[xhs_sidecar]]\nname = "Bad Endpoint"\nendpoint = "javascript:alert(1)"\n',
        "rss = 'not a list'\n",
    ],
)
def test_parse_subscriptions_rejects_invalid_entries(bad_toml: str) -> None:
    with pytest.raises((TypeError, ValueError, ValidationError)):
        parse_subscriptions_toml(bad_toml)

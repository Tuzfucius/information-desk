from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from info_desk.domain import ItemView, SourceRef
from info_desk.workbench.curation import (
    BriefingRecord,
    _term_matches,
    build_story_dossier,
    cluster_stories,
    export_briefing_markdown,
    score_item,
)
from info_desk.workbench.profile import UserProfile


def _make_item_view() -> ItemView:
    now = datetime(2026, 12, 19, tzinfo=UTC)
    return ItemView(
        item_id=101,
        revision=1,
        title="OpenVLA: An Open-Source Vision-Language-Action Model",
        summary="Includes official code, open weights, and hardware evaluation on Franka.",
        category="robotics",
        triage_status="inbox",
        is_watched=False,
        code_status="detected",
        first_seen_at=now,
        updated_at=now,
        sources=[
            SourceRef(
                source_type="arxiv",
                source_uid="arxiv:2406.09246",
                external_id="2406.09246v2",
                url="https://arxiv.org/abs/2406.09246",
            ),
            SourceRef(
                source_type="github_repo",
                source_uid="github:openvla/openvla",
                external_id="openvla/openvla",
                url="https://github.com/openvla/openvla",
            ),
        ],
    )


def test_score_item_deterministic_breakdown_and_feedback() -> None:
    profile = UserProfile(
        focus_topics=["Vision-Language-Action", "具身智能"],
        signal_boosters=["open weights", "hardware evaluation"],
        noise_filters=["giveaway"],
    )
    item = _make_item_view()
    score = score_item(
        item,
        profile,
        feedback_history=[{"item_id": 101, "signal": "boost"}],
    )
    assert score.focus_match == pytest.approx(2.0)
    assert score.tier_weight == pytest.approx(2.5)
    assert score.evidence_quality >= 3.0
    assert score.resonance_bonus >= 2.5
    assert score.noise_penalty == 0.0
    assert score.feedback_adjustment == pytest.approx(2.0)
    assert score.total_score > 10.0
    assert any("focus_topics matched" in r for r in score.reasons)

    noisy_item = {
        "item_id": 102,
        "title": "Crypto giveaway post",
        "summary": "Win free tokens",
        "sources": [{"source_type": "xhs_note", "url": "https://xhs.example/1"}],
    }
    noisy_score = score_item(noisy_item, profile, [{"item_id": 102, "signal": "mute"}])
    assert noisy_score.noise_penalty < 0
    assert noisy_score.feedback_adjustment < 0
    assert noisy_score.total_score < 0


def test_cluster_stories_cross_source_ids_and_bilingual_titles() -> None:
    items = [
        {
            "item_id": 1,
            "title": "OpenVLA: Vision-Language-Action Model",
            "summary": "Paper introducing OpenVLA.",
            "code_status": "detected",
            "sources": [
                {
                    "id": 10,
                    "source_type": "arxiv",
                    "external_id": "2406.09246v2",
                    "url": "https://arxiv.org/abs/2406.09246",
                }
            ],
        },
        {
            "item_id": 2,
            "title": "Deep Dive into OpenVLA",
            "summary": "Explainer referencing https://arxiv.org/abs/2406.09246v1 and code.",
            "sources": [
                {
                    "id": 20,
                    "source_type": "youtube_video",
                    "external_id": "vid123",
                    "url": "https://www.youtube.com/watch?v=vid123",
                }
            ],
        },
        {
            "item_id": 3,
            "title": "小红书实测 OpenVLA 效果",
            "summary": "Repo: https://github.com/OpenVLA/openvla.git",
            "sources": [
                {
                    "id": 30,
                    "source_type": "xhs_note",
                    "external_id": "note1",
                    "url": "https://www.xiaohongshu.com/explore/note1",
                }
            ],
        },
        {
            "item_id": 4,
            "title": "openvla/openvla official release",
            "summary": "Weights and training code.",
            "code_status": "detected",
            "sources": [
                {
                    "id": 40,
                    "source_type": "github_repo",
                    "external_id": "openvla/openvla",
                    "url": "https://github.com/openvla/openvla",
                }
            ],
        },
        {
            "item_id": 5,
            "title": "Unrelated Compiler Optimization Benchmark",
            "summary": "LLVM loop unrolling study.",
            "sources": [
                {
                    "id": 50,
                    "source_type": "rss_entry",
                    "external_id": "blog-1",
                    "url": "https://example.org/llvm",
                }
            ],
        },
    ]

    clusters = cluster_stories(items, similarity_threshold=0.35)
    assert len(clusters) == 2

    main_cluster = clusters[0]
    assert main_cluster.source_count == 4
    assert main_cluster.tier_mask == "1,2,3"
    roles = {m.item_id: m.role for m in main_cluster.members}
    assert roles[1] == "primary"
    assert roles[4] == "primary"
    assert roles[2] == "analysis"
    assert roles[3] == "field_signal"
    assert "arxiv:2406.09246" in main_cluster.shared_entities
    assert "github:openvla/openvla" in main_cluster.shared_entities

    dossier = build_story_dossier(
        main_cluster,
        items,
        artifact_outlines={20: {"chapters": [{"timestamp_label": "00:00", "preview": "Intro"}]}},
    )
    assert len(dossier.first_party_facts) == 2
    assert len(dossier.deep_analysis) == 1
    assert len(dossier.field_signals) == 1
    assert dossier.suggested_action == "Test"
    assert "20" in dossier.artifact_outlines
    assert any("Cross-tier corroboration" in note for note in dossier.delta_notes)

    solo_cluster = clusters[1]
    solo_dossier = build_story_dossier(solo_cluster, items)
    assert solo_dossier.suggested_action == "Skip"
    assert any("Early signal" in note for note in solo_dossier.delta_notes)


def test_cluster_stories_extracted_links_with_url_key() -> None:
    items = [
        {
            "item_id": 1,
            "title": "Cool Robotics Paper",
            "sources": [
                {
                    "source_type": "arxiv",
                    "external_id": "2502.12345",
                    "url": "https://arxiv.org/abs/2502.12345",
                }
            ],
            "extracted_links": [
                {
                    "url": "https://github.com/cool-lab/cool-robot",
                    "relation_type": "related",
                    "evidence_level": "weak",
                }
            ],
        },
        {
            "item_id": 2,
            "title": "Podcast Episode About This Release",
            "sources": [
                {
                    "source_type": "podcast_episode",
                    "external_id": "ep-42",
                    "url": "https://example.org/ep-42",
                    "extracted_links": [
                        {
                            "url": "https://github.com/cool-lab/cool-robot.git",
                            "relation_type": "references",
                            "evidence_level": "weak",
                        }
                    ],
                }
            ],
        },
    ]
    clusters = cluster_stories(items, similarity_threshold=0.9)
    assert len(clusters) == 1
    assert clusters[0].source_count == 2
    assert "github:cool-lab/cool-robot" in clusters[0].shared_entities


def test_cluster_stories_chinese_title_similarity() -> None:
    items = [
        {
            "item_id": 1,
            "title": "具身智能机器人操作策略综述",
            "sources": [{"source_type": "arxiv", "external_id": "2501.00001", "url": "https://arxiv.org/abs/2501.00001"}],
        },
        {
            "item_id": 2,
            "title": "深度解读具身智能机器人操作策略",
            "sources": [{"source_type": "bilibili_video", "external_id": "BV1aa", "url": "https://www.bilibili.com/video/BV1aa"}],
        },
    ]
    clusters = cluster_stories(items, similarity_threshold=0.35)
    assert len(clusters) == 1
    assert clusters[0].source_count == 2


def test_export_briefing_markdown_frontmatter_and_safety(tmp_path: Path) -> None:
    briefing = BriefingRecord(
        title='Daily Brief: "VLA" & Robotics',
        period="daily",
        window_start="2026-12-18T00:00:00Z",
        window_end="2026-12-19T00:00:00Z",
        content_md="# Highlights\n\n- Item A\n",
        tags=["ai", "robotics"],
        source_count=5,
        created_at="2026-12-19T08:00:00Z",
    )
    out = export_briefing_markdown(briefing, tmp_path / "vault")
    assert out.exists()
    assert out.resolve().is_relative_to((tmp_path / "vault").resolve())
    text = out.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    assert 'title: "Daily Brief: \\"VLA\\" & Robotics"' in text
    assert 'period: "daily"' in text
    assert "source_count: 5" in text
    assert '  - "robotics"' in text
    assert "# Highlights" in text

    with pytest.raises(ValueError):
        export_briefing_markdown(briefing, tmp_path / "vault", filename="../escape.md")
    with pytest.raises(ValueError):
        export_briefing_markdown(briefing, tmp_path / "vault", filename="sub/dir.md")


def test_term_matches_ascii_word_boundaries_and_cjk() -> None:
    for false_pos in ("limit", "submit", "commit", "permit"):
        assert _term_matches("MIT", false_pos) is False
    assert _term_matches("MIT", "mit license") is True
    assert _term_matches("MIT", "released under (mit)") is True

    assert _term_matches("eval", "retrieval pipeline") is False
    assert _term_matches("eval", "evaluate accuracy") is False
    assert _term_matches("eval", "swe-bench eval results") is True

    assert _term_matches("TAMP", "timestamp mismatch") is False
    assert _term_matches("TAMP", "tamper detection") is False
    assert _term_matches("TAMP", "tamp planner benchmark") is True

    assert _term_matches("Sim-to-Real", "zero-shot sim-to-real transfer") is True
    assert _term_matches("Sim-to-Real", "mysim-to-realx") is False
    assert _term_matches("Apache-2.0", "license: apache-2.0.") is True
    assert _term_matches("具身智能", "具身智能机器人操作策略") is True
    assert _term_matches("   ", "anything") is False

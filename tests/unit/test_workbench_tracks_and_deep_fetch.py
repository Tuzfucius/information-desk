"""Tests for three-track profile parsing, quota radar ranking, and Stage-2 deep_fetch."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from info_desk.config import Settings
from info_desk.storage.repository import Repository
from info_desk.storage.sqlite import Database
from info_desk.workbench.curation import score_item, select_quota_radar
from info_desk.workbench.deep_fetch import extract_structured_html_text
from info_desk.workbench.profile import parse_profile_markdown
from info_desk.workbench.service import WorkbenchService


def _make_workbench(tmp_path: Path, handler: object) -> tuple[WorkbenchService, Repository, httpx.AsyncClient]:
    settings = Settings(home=tmp_path)
    db = Database(settings.database_path())
    repo = Repository(db)
    repo.initialize()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]
    wb = WorkbenchService(settings, repo, http_client=client)
    return wb, repo, client


def test_parse_three_track_profile_with_context_and_review_lens() -> None:
    md = """
# Personal Radar

## Track A：主航道深挖（机器人装配）
- Robotic assembly
- Voxel assembly
- CP-SAT

## Track B: 跨界方法迁移
- World Model
- Neuro-Symbolic Planning

## Track C — 广角视野
- First Principles
- Systems Engineering

## Current Context
- Focusing on modular robotic assembly planner and single-GPU evaluation

## Review Lens
- Does this overlap with our geometric deadlock planner?
- Can this be reproduced on a single GPU or bimanual robot arm?

## Boost
- official code

## Mute
- crypto
"""
    profile = parse_profile_markdown(md)
    assert profile.has_tracks() is True
    assert profile.track_a_topics == ["Robotic assembly", "Voxel assembly", "CP-SAT"]
    assert profile.track_b_topics == ["World Model", "Neuro-Symbolic Planning"]
    assert profile.track_c_topics == ["First Principles", "Systems Engineering"]
    assert len(profile.current_context) == 1
    assert len(profile.review_lens) == 2
    assert profile.signal_boosters == ["official code"]
    assert profile.noise_filters == ["crypto"]


def test_track_scoring_low_star_filter_recency_and_quota_selection() -> None:
    profile = parse_profile_markdown(
        """
## Track A
- robotic assembly
- cp-sat

## Track B
- world model
- ai agent

## Track C
- systems engineering
"""
    )
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    fresh = (now - timedelta(days=2)).isoformat()
    stale = (now - timedelta(days=45)).isoformat()

    item_a = {
        "item_id": 1,
        "title": "Robotic Assembly with CP-SAT Deadlock Certificates",
        "summary": "Physical brick assembly.",
        "sources": [{"source_type": "arxiv", "published_at": fresh}],
    }
    item_b_low_star = {
        "item_id": 2,
        "title": "Toy AI Agent Wrapper",
        "summary": "Minimal world model wrapper.",
        "sources": [
            {
                "source_type": "github_repo",
                "published_at": fresh,
                "metadata": {"stargazers_count": 2},
            }
        ],
    }
    item_b_stale = {
        "item_id": 3,
        "title": "Old World Model Repo",
        "summary": "Legacy codebase.",
        "sources": [
            {
                "source_type": "github_repo",
                "published_at": stale,
                "metadata": {"stargazers_count": 50},
            }
        ],
    }
    item_c = {
        "item_id": 4,
        "title": "Minimalist Systems Engineering in Practice",
        "summary": "Long-form architectural essay.",
        "sources": [{"source_type": "rss_entry", "published_at": fresh}],
    }

    brk_a = score_item(item_a, profile, now=now)
    brk_low = score_item(item_b_low_star, profile, now=now)
    brk_stale = score_item(item_b_stale, profile, now=now)
    brk_c = score_item(item_c, profile, now=now)

    assert brk_a.track == "A"
    assert brk_low.track == "B"
    assert brk_low.quality_adjustment == -1.5
    assert brk_stale.recency_adjustment == -1.2
    assert brk_c.track == "C"
    assert brk_a.total_score > brk_low.total_score

    # Verify 50/30/20 quota keeps Track C visible even when Track A/B dominate raw scores
    candidates = []
    for idx in range(1, 7):
        it = {
            "item_id": 100 + idx,
            "title": f"Robotic Assembly Paper {idx}",
            "sources": [{"source_type": "arxiv", "published_at": fresh}],
        }
        candidates.append((it, score_item(it, profile, now=now)))
    for idx in range(1, 5):
        it = {
            "item_id": 200 + idx,
            "title": f"World Model Agent {idx}",
            "sources": [{"source_type": "arxiv", "published_at": fresh}],
        }
        candidates.append((it, score_item(it, profile, now=now)))
    for idx in range(1, 3):
        it = {
            "item_id": 300 + idx,
            "title": f"Systems Engineering Essay {idx}",
            "sources": [{"source_type": "rss_entry", "published_at": fresh}],
        }
        candidates.append((it, score_item(it, profile, now=now)))

    candidates.sort(key=lambda p: (-p[1].total_score, -p[0]["item_id"]))
    selected, summary = select_quota_radar(candidates, limit=10)
    assert len(selected) == 10
    assert summary == {"A": 5, "B": 3, "C": 2, "general": 0}


def test_extract_structured_html_text_strips_scripts_and_keeps_headings() -> None:
    raw = """
    <html><head><style>.x{color:red}</style><script>alert(1)</script></head>
    <body>
      <nav>Navigation Menu Links Here</nav>
      <article>
        <h1>Main Paper Title</h1>
        <h2>1. Introduction</h2>
        <p>This paragraph explains the robotic assembly deadlock certificate in full detail.</p>
        <h2>2. Experiments</h2>
        <p>We evaluate across 100 external assembly benchmarks with single-GPU latency metrics.</p>
      </article>
    </body></html>
    """
    text = extract_structured_html_text(raw)
    assert "alert(1)" not in text
    assert "Navigation Menu" not in text
    assert "# Main Paper Title" in text
    assert "## 1. Introduction" in text
    assert "100 external assembly benchmarks" in text


@pytest.mark.asyncio
async def test_deep_fetch_arxiv_github_and_rss_offline(tmp_path: Path) -> None:
    long_readme = "# Awesome Assembler\n\n" + ("Detailed architecture notes. " * 250)
    readme_b64 = base64.b64encode(long_readme.encode("utf-8")).decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://arxiv.org/html/2612.12345":
            body = (
                "<html><body><h1>Voxel Deadlock Certs</h1>"
                "<h2>Method</h2><p>" + ("Formal geometric constraints for robotic assembly. " * 20) + "</p>"
                "</body></html>"
            )
            return httpx.Response(200, text=body, headers={"content-type": "text/html"})
        if url == "https://arxiv.org/html/2612.99999":
            return httpx.Response(404, text="not found")
        if url.startswith("https://export.arxiv.org/api/query"):
            atom = """<?xml version="1.0" encoding="UTF-8"?>
            <feed xmlns="http://www.w3.org/2005/Atom">
              <entry>
                <title>Fallback Paper Title</title>
                <summary>Full un-truncated abstract explaining every mechanism clearly.</summary>
                <author><name>Alice Researcher</name></author>
              </entry>
            </feed>"""
            return httpx.Response(200, text=atom, headers={"content-type": "application/atom+xml"})
        if url.startswith("https://api.github.com/repos/org/assembler/contents?"):
            return httpx.Response(
                200,
                json=[
                    {"name": "src", "type": "dir", "path": "src"},
                    {"name": "README.md", "type": "file", "path": "README.md"},
                ],
            )
        if url == "https://api.github.com/repos/org/assembler/contents/README.md":
            return httpx.Response(200, json={"encoding": "base64", "content": readme_b64})
        if url == "https://api.github.com/repos/org/assembler/releases/latest":
            return httpx.Response(200, json={"tag_name": "v1.2.0", "body": "Added bimanual arm driver."})
        if url == "https://example.org/essay":
            essay_html = (
                "<html><body><h1>Systems Essay</h1>"
                "<p>" + ("Deep architectural reflection on hardware-software co-design. " * 15) + "</p>"
                "</body></html>"
            )
            return httpx.Response(200, text=essay_html, headers={"content-type": "text/html"})
        return httpx.Response(404)

    wb, repo, client = _make_workbench(tmp_path, handler)
    now = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    try:
        with repo.transaction() as conn:
            items_data = [
                ("Voxel Paper", "arxiv", "2612.12345", "https://arxiv.org/abs/2612.12345"),
                ("Fallback Paper", "arxiv", "2612.99999", "https://arxiv.org/abs/2612.99999"),
                ("Assembler Repo", "github_repo", "org/assembler", "https://github.com/org/assembler"),
                ("Systems Essay", "rss_entry", "essay-1", "https://example.org/essay"),
            ]
            item_ids = []
            for title, stype, ext, url in items_data:
                cur = conn.execute(
                    """
                    INSERT INTO items (title, summary, triage_status, first_seen_at, last_seen_at, updated_at)
                    VALUES (?, ?, 'inbox', ?, ?, ?)
                    """,
                    (title, "short", now, now, now),
                )
                iid = int(cur.lastrowid)
                item_ids.append(iid)
                conn.execute(
                    """
                    INSERT INTO sources (
                        item_id, feed, source_type, source_uid, external_id, url, title,
                        description, metadata_json, first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (iid, stype, stype, ext, ext, url, title, "short", json.dumps({"default_branch": "main"}), now, now),
                )

        res = await wb.deep_fetch(item_ids=item_ids)
        assert res["status"] == "success"
        assert res["fetched"] == 4
        assert res["failed"] == 0

        # Verify full README > 4000 chars and outline persisted
        outline_gh = wb.get_artifact_outline(3)
        assert outline_gh["generator"] == "github_deep_fetch"
        chunks_gh = wb.query_artifact_chunks(3, query="bimanual")
        assert any("bimanual" in c["text"] for c in chunks_gh["chunks"])

        outline_fb = wb.get_artifact_outline(2)
        assert outline_fb["generator"] == "arxiv_full_abstract"

        # Second run should hit cache cleanly
        res2 = await wb.deep_fetch(item_ids=item_ids)
        assert res2["cached"] == 4
        assert res2["fetched"] == 0
    finally:
        await client.aclose()

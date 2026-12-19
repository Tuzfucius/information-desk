from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from info_desk.sources.base import AdapterError
from info_desk.sources.registry import AdapterRegistration, AdapterRegistry
from info_desk.sources.rss_feed import RssFeedAdapter

PODCAST_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
     xmlns:content="http://purl.org/rss/1.0/modules/content/"
     xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>AI Systems Podcast</title>
    <link>https://podcast.example.org</link>
    <item>
      <guid isPermaLink="false">ep-001</guid>
      <title>Episode 1: Scaling Agents</title>
      <link>https://podcast.example.org/ep/1?utm_source=rss&amp;fbclid=abc&amp;ref=feed</link>
      <pubDate>Thu, 01 Jan 2026 12:00:00 GMT</pubDate>
      <itunes:author>Host Alice</itunes:author>
      <itunes:duration>01:02:03</itunes:duration>
      <itunes:summary>Deep dive into agent loops.</itunes:summary>
      <content:encoded><![CDATA[
        <p>Notes with <a href="https://arxiv.org/abs/2501.12345">paper</a>
        and code at https://github.com/example/agents.</p>
        <p>Model weights: https://huggingface.co/example/agent-7b</p>
        <script>alert("ignore me")</script>
      ]]></content:encoded>
      <enclosure url="https://cdn.example.org/ep1.mp3" type="audio/mpeg" length="123456"/>
    </item>
    <item>
      <guid isPermaLink="true">https://podcast.example.org/post/2?utm_medium=email</guid>
      <title>Written Companion Post</title>
      <link>https://podcast.example.org/post/2?utm_campaign=launch</link>
      <pubDate>Fri, 02 Jan 2026 08:00:00 GMT</pubDate>
      <dc:creator>Bob</dc:creator>
      <description>Short essay with https://github.com/example/notes.</description>
    </item>
    <item>
      <guid isPermaLink="false">ep-000</guid>
      <title>Old Episode Outside Window</title>
      <link>https://podcast.example.org/ep/0</link>
      <pubDate>Mon, 01 Dec 2025 12:00:00 GMT</pubDate>
      <enclosure url="https://cdn.example.org/ep0.m4a" type="" length="999"/>
    </item>
  </channel>
</rss>"""

ATOM_FEED = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Research Blog</title>
  <author><name>Lab Team</name></author>
  <entry>
    <id>tag:blog.example.org,2026:1</id>
    <title>New Inference Kernel</title>
    <link rel="alternate" href="https://blog.example.org/kernel/?utm_source=atom&amp;keep=1"/>
    <published>2026-01-02T10:00:00Z</published>
    <updated>2026-01-02T11:00:00Z</updated>
    <summary type="html">&lt;p&gt;See https://arxiv.org/abs/2601.00009.&lt;/p&gt;</summary>
  </entry>
  <entry>
    <id>tag:blog.example.org,2026:2</id>
    <title>Audio Summary</title>
    <link rel="alternate" href="https://blog.example.org/audio-summary"/>
    <link rel="enclosure" href="https://cdn.example.org/summary.ogg" type="audio/ogg"/>
    <summary>Quick recap without timestamp.</summary>
  </entry>
</feed>"""


def _make_client(handler) -> httpx.AsyncClient:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client.max_retries = 0  # type: ignore[attr-defined]
    return client


def test_rss_capabilities_and_registry_registration() -> None:
    adapter = RssFeedAdapter(_make_client(lambda req: httpx.Response(200, request=req)))
    caps = adapter.capabilities
    assert caps.source_types == ("rss_entry", "podcast_episode")
    assert caps.discovery_mode == "poll"
    assert caps.window_filtering == "client"
    assert caps.supports_inspect is True
    assert caps.supports_time_coverage is False
    assert caps.title_priorities == {"rss_entry": 50, "podcast_episode": 70}

    registry = AdapterRegistry([AdapterRegistration("team_rss", adapter, caps)])
    assert registry.feed_for_source_type("podcast_episode") == "team_rss"
    assert registry.feed_for_source_type("rss_entry") == "team_rss"


@pytest.mark.asyncio
async def test_rss_discover_parses_podcast_and_blog_entries_with_window_filter() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=PODCAST_RSS,
            headers={"Content-Type": "application/rss+xml"},
            request=request,
        )

    async with _make_client(handler) as client:
        adapter = RssFeedAdapter(client)
        page = await adapter.discover(
            {"feed_url": "https://podcast.example.org/feed.xml", "source_name": "ai_sys"},
            (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 3, tzinfo=UTC)),
        )

    assert page.page_complete is True
    assert page.next_page_token is None
    assert page.warnings == []
    assert len(page.records) == 2

    podcast = page.records[0]
    assert podcast.source_type == "podcast_episode"
    assert podcast.url == "https://podcast.example.org/ep/1"
    assert podcast.published_at == "2026-01-01T12:00:00Z"
    assert podcast.metadata["audio_url"] == "https://cdn.example.org/ep1.mp3"
    assert podcast.metadata["duration_sec"] == 3723
    assert podcast.metadata["transcript_status"] == "needs_asr"
    assert podcast.metadata["feed_title"] == "AI Systems Podcast"
    assert podcast.metadata["author"] == "Host Alice"
    assert podcast.metadata["source_name"] == "ai_sys"
    assert "alert" not in podcast.metadata["full_text"]
    link_urls = {link["url"] for link in podcast.extracted_links}
    assert link_urls == {
        "https://arxiv.org/abs/2501.12345",
        "https://github.com/example/agents",
        "https://huggingface.co/example/agent-7b",
    }
    assert all(
        link["evidence_level"] == "weak" and link["relation_type"] == "references"
        for link in podcast.extracted_links
    )

    blog = page.records[1]
    assert blog.source_type == "rss_entry"
    assert blog.url == "https://podcast.example.org/post/2"
    assert blog.metadata["author"] == "Bob"
    assert "audio_url" not in blog.metadata


@pytest.mark.asyncio
async def test_rss_atom_feed_and_missing_timestamp_warning() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=ATOM_FEED, request=request)

    async with _make_client(handler) as client:
        adapter = RssFeedAdapter(client)
        page = await adapter.discover(
            {"feed_url": "https://blog.example.org/atom.xml"},
            (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 5, tzinfo=UTC)),
        )

    assert len(page.records) == 2
    assert "RSS_PUBLISHED_TIME_MISSING" in page.warnings
    assert page.records[0].source_type == "rss_entry"
    assert page.records[0].url == "https://blog.example.org/kernel?keep=1"
    assert page.records[0].extracted_links[0]["url"] == "https://arxiv.org/abs/2601.00009"
    assert page.records[1].source_type == "podcast_episode"
    assert page.records[1].metadata["audio_url"] == "https://cdn.example.org/summary.ogg"


def test_rss_normalize_uid_stability_and_text_truncation() -> None:
    adapter = RssFeedAdapter(_make_client(lambda req: httpx.Response(200, request=req)))
    long_body = "word " * 5000  # 25,000 chars
    first = adapter.normalize(
        {
            "url": "https://example.org/post/?utm_source=x&fbclid=1&b=2&a=1",
            "title": "Test",
            "content": long_body,
            "audio_url": "https://cdn.example.org/show.wav",
            "duration": "12:30",
        }
    )
    second = adapter.normalize(
        {
            "url": "https://example.org/post?a=1&b=2&ref=tw",
            "title": "Test",
            "content": "short",
        }
    )
    assert first.source_uid == second.source_uid
    assert len(first.description) <= 800
    assert len(first.metadata["full_text"]) == 20_000
    assert first.source_type == "podcast_episode"
    assert first.metadata["duration_sec"] == 750


def test_rss_normalize_rejects_missing_identity() -> None:
    adapter = RssFeedAdapter(_make_client(lambda req: httpx.Response(200, request=req)))
    with pytest.raises(AdapterError) as raised:
        adapter.normalize({"title": "No URL or GUID"})
    assert raised.value.code == "UPSTREAM_UNAVAILABLE"


@pytest.mark.asyncio
async def test_rss_discover_empty_and_error_cases() -> None:
    empty_xml = """<?xml version="1.0"?><rss version="2.0"><channel><title>Empty</title></channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/empty.xml":
            return httpx.Response(200, text=empty_xml, request=request)
        if path == "/bad.xml":
            return httpx.Response(200, text="<not-xml", request=request)
        if path == "/wrong-root.xml":
            return httpx.Response(200, text="<html/>", request=request)
        if path == "/429.xml":
            return httpx.Response(429, headers={"Retry-After": "12"}, request=request)
        if path == "/403.xml":
            return httpx.Response(403, request=request)
        return httpx.Response(404, request=request)

    window = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC))
    async with _make_client(handler) as client:
        adapter = RssFeedAdapter(client)

        empty = await adapter.discover({"feed_url": "https://ex.org/empty.xml"}, window)
        assert empty.records == []
        assert empty.page_complete is True

        with pytest.raises(AdapterError) as bad_target:
            await adapter.discover({"feed_url": "http://ex.org/feed.xml"}, window)
        assert bad_target.value.code == "INVALID_TARGET"

        with pytest.raises(AdapterError) as bad_cursor:
            await adapter.discover({"feed_url": "https://ex.org/empty.xml"}, window, page_token="2")
        assert bad_cursor.value.code == "INVALID_CURSOR"

        for path, code in (
            ("/bad.xml", "UPSTREAM_UNAVAILABLE"),
            ("/wrong-root.xml", "UPSTREAM_UNAVAILABLE"),
            ("/429.xml", "RATE_LIMITED"),
            ("/403.xml", "UPSTREAM_FORBIDDEN"),
            ("/404.xml", "NOT_FOUND"),
        ):
            with pytest.raises(AdapterError) as exc:
                await adapter.discover({"feed_url": f"https://ex.org{path}"}, window)
            assert exc.value.code == code
            if path == "/429.xml":
                assert exc.value.retry_after_seconds == 12.0


@pytest.mark.asyncio
async def test_rss_inspect_article_html_and_feed_xml() -> None:
    article_body = "A" * 4500
    html_page = f"""<!doctype html>
    <html>
      <head>
        <title>Deep Technical Article</title>
        <meta name="description" content="Summary text"/>
        <meta property="article:published_time" content="2026-01-02T09:00:00Z"/>
        <style>body {{ color: black; }}</style>
      </head>
      <body>
        <article>
          <p>Read <a href="https://arxiv.org/abs/2601.11111">the paper</a>
          and https://github.com/example/repo.</p>
          <p>{article_body}</p>
        </article>
        <script>console.log("skip")</script>
      </body>
    </html>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".xml"):
            return httpx.Response(
                200,
                text=PODCAST_RSS,
                headers={"Content-Type": "application/rss+xml"},
                request=request,
            )
        return httpx.Response(
            200,
            text=html_page,
            headers={"Content-Type": "text/html; charset=utf-8"},
            request=request,
        )

    async with _make_client(handler) as client:
        adapter = RssFeedAdapter(client)
        article = await adapter.inspect("https://blog.example.org/post?utm_source=x")
        feed = await adapter.inspect("https://podcast.example.org/feed.xml")

    assert article.source.title == "Deep Technical Article"
    assert article.source.url == "https://blog.example.org/post"
    assert article.source.published_at == "2026-01-02T09:00:00Z"
    assert article.content_excerpt is not None
    assert len(article.content_excerpt) == 4000
    assert "skip" not in article.content_excerpt
    assert "color: black" not in article.content_excerpt
    assert {link["url"] for link in article.extracted_links} == {
        "https://arxiv.org/abs/2601.11111",
        "https://github.com/example/repo",
    }

    assert feed.source.title == "AI Systems Podcast"
    assert "feed_xml" in feed.signals
    assert feed.source.metadata["entry_count"] == 3
    assert feed.content_excerpt is not None


@pytest.mark.asyncio
async def test_rss_multiple_enclosures_and_unsafe_enclosure_schemes() -> None:
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Mixed Enclosures</title>
        <item>
          <guid>ep-multi</guid>
          <title>Image Before Audio</title>
          <link>https://podcast.example.org/ep/multi</link>
          <pubDate>Thu, 01 Jan 2026 12:00:00 GMT</pubDate>
          <enclosure url="https://cdn.example.org/cover.jpg" type="image/jpeg" length="100"/>
          <enclosure url="https://cdn.example.org/ep-multi.mp3" type="audio/mpeg" length="500"/>
        </item>
        <item>
          <guid>ep-unsafe</guid>
          <title>Unsafe Audio Scheme</title>
          <link>https://podcast.example.org/ep/unsafe</link>
          <pubDate>Thu, 01 Jan 2026 13:00:00 GMT</pubDate>
          <enclosure url="javascript:alert(1).mp3" type="audio/mpeg" length="10"/>
        </item>
      </channel>
    </rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=xml, request=request)

    async with _make_client(handler) as client:
        page = await RssFeedAdapter(client).discover(
            {"feed_url": "https://podcast.example.org/mixed.xml"},
            (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)),
        )

    assert len(page.records) == 2
    assert page.records[0].source_type == "podcast_episode"
    assert page.records[0].metadata["audio_url"] == "https://cdn.example.org/ep-multi.mp3"
    assert page.records[1].source_type == "rss_entry"
    assert "audio_url" not in page.records[1].metadata

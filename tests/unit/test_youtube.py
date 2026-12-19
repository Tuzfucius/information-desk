from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest

from info_desk.sources.base import AdapterError
from info_desk.sources.registry import AdapterRegistration, AdapterRegistry
from info_desk.sources.youtube import YouTubeAdapter, matches_youtube_url

CHANNEL_ID = "UC1234567890abcdefghij"
VIDEO_ID = "dQw4w9WgXcQ"
VIDEO_ID_2 = "abc123DEF_9"

YOUTUBE_ATOM = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015"
      xmlns:media="http://search.yahoo.com/mrss/"
      xmlns="http://www.w3.org/2005/Atom">
  <title>AI Research Channel</title>
  <entry>
    <id>yt:video:{VIDEO_ID}</id>
    <yt:videoId>{VIDEO_ID}</yt:videoId>
    <yt:channelId>{CHANNEL_ID}</yt:channelId>
    <title>New World Model Talk</title>
    <author><name>Research Lab</name></author>
    <published>2026-01-02T14:00:00+00:00</published>
    <updated>2026-01-02T15:00:00+00:00</updated>
    <media:group>
      <media:description>Paper https://arxiv.org/abs/2601.00042 and code https://github.com/example/wm plus https://huggingface.co/example/wm-v1.</media:description>
      <media:thumbnail url="https://i.ytimg.com/vi/{VIDEO_ID}/hqdefault.jpg"/>
      <media:community>
        <media:statistics views="42000"/>
      </media:community>
    </media:group>
  </entry>
  <entry>
    <id>yt:video:{VIDEO_ID_2}</id>
    <yt:videoId>{VIDEO_ID_2}</yt:videoId>
    <yt:channelId>{CHANNEL_ID}</yt:channelId>
    <title>Older Talk</title>
    <author><name>Research Lab</name></author>
    <published>2025-12-01T14:00:00+00:00</published>
    <media:group>
      <media:description>Archive video.</media:description>
    </media:group>
  </entry>
</feed>"""

TIMEDTEXT_XML = """<?xml version="1.0" encoding="utf-8"?>
<transcript>
  <text start="0.0" dur="2.5">Welcome &amp; hello everyone.</text>
  <text start="2.5" dur="3.0">Today we discuss agents.</text>
  <text start="5.5" dur="1.0">   </text>
</transcript>"""

TIMEDTEXT_JSON3 = json.dumps(
    {
        "events": [
            {"tStartMs": 0, "dDurationMs": 2400, "segs": [{"utf8": "你好"}, {"utf8": "世界"}]},
            {"tStartMs": 2400, "dDurationMs": 3100, "segs": [{"utf8": "今天聊多智能体"}]},
        ]
    }
)

TIMEDTEXT_SRV3 = """<?xml version="1.0" encoding="utf-8"?>
<timedtext format="3"><body>
  <p t="1000" d="2500"><s>First </s><s>line</s></p>
  <p t="3500" d="1500"><s>Second line</s></p>
</body></timedtext>"""


def _make_client(handler) -> httpx.AsyncClient:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client.max_retries = 0  # type: ignore[attr-defined]
    return client


def _watch_html(player: dict) -> str:
    return (
        "<html><head><title>Fallback Title - YouTube</title></head>"
        f"<body><script>var ytInitialPlayerResponse = {json.dumps(player)};</script></body></html>"
    )


def test_youtube_capabilities_and_target_matching() -> None:
    adapter = YouTubeAdapter(_make_client(lambda req: httpx.Response(200, request=req)))
    caps = adapter.capabilities
    assert caps.source_types == ("youtube_video",)
    assert caps.discovery_mode == "poll"
    assert caps.window_filtering == "client"
    assert caps.request_hosts == ("www.youtube.com", "youtube.com", "youtu.be")
    assert caps.min_request_interval_seconds == 1.0
    assert caps.title_priorities == {"youtube_video": 75}

    registry = AdapterRegistry([AdapterRegistration("youtube", adapter, caps)])
    assert registry.feed_for_source_type("youtube_video") == "youtube"

    assert matches_youtube_url(VIDEO_ID) is True
    assert matches_youtube_url(f"https://www.youtube.com/watch?v={VIDEO_ID}") is True
    assert matches_youtube_url(f"https://youtu.be/{VIDEO_ID}") is True
    assert matches_youtube_url(f"https://www.youtube.com/shorts/{VIDEO_ID}") is True
    assert matches_youtube_url(f"http://www.youtube.com/watch?v={VIDEO_ID}") is False
    assert matches_youtube_url(f"https://user:pass@www.youtube.com/watch?v={VIDEO_ID}") is False
    assert matches_youtube_url("https://evil.example.org/watch?v=dQw4w9WgXcQ") is False
    assert matches_youtube_url("too-short") is False


@pytest.mark.asyncio
async def test_youtube_discover_channel_atom_feed_filters_window_and_extracts_links() -> None:
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(200, text=YOUTUBE_ATOM, request=request)

    async with _make_client(handler) as client:
        adapter = YouTubeAdapter(client)
        page = await adapter.discover(
            {"channel_id": CHANNEL_ID},
            (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 3, tzinfo=UTC)),
        )

    assert str(seen_requests[0].url) == f"https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL_ID}"
    assert page.page_complete is True
    assert len(page.records) == 1
    video = page.records[0]
    assert video.source_uid == VIDEO_ID
    assert video.url == f"https://www.youtube.com/watch?v={VIDEO_ID}"
    assert video.metadata["author"] == "Research Lab"
    assert video.metadata["views"] == 42000
    assert video.metadata["transcript_status"] == "needs_asr"
    assert {link["url"] for link in video.extracted_links} == {
        "https://arxiv.org/abs/2601.00042",
        "https://github.com/example/wm",
        "https://huggingface.co/example/wm-v1",
    }


@pytest.mark.asyncio
async def test_youtube_discover_error_and_empty_cases() -> None:
    empty_feed = '<feed xmlns="http://www.w3.org/2005/Atom"><title>Empty</title></feed>'

    def handler(request: httpx.Request) -> httpx.Response:
        cid = request.url.params.get("channel_id", "")
        if cid.endswith("429"):
            return httpx.Response(429, headers={"Retry-After": "5"}, request=request)
        if cid.endswith("404"):
            return httpx.Response(404, request=request)
        if cid.endswith("BAD"):
            return httpx.Response(200, text="<broken", request=request)
        return httpx.Response(200, text=empty_feed, request=request)

    window = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 3, tzinfo=UTC))
    async with _make_client(handler) as client:
        adapter = YouTubeAdapter(client)

        empty = await adapter.discover({"channel_id": CHANNEL_ID}, window)
        assert empty.records == []
        assert empty.page_complete is True

        with pytest.raises(AdapterError) as bad_cid:
            await adapter.discover({"channel_id": "invalid"}, window)
        assert bad_cid.value.code == "INVALID_TARGET"

        with pytest.raises(AdapterError) as bad_cursor:
            await adapter.discover({"channel_id": CHANNEL_ID}, window, page_token="1")
        assert bad_cursor.value.code == "INVALID_CURSOR"

        for suffix, expected in (("429", "RATE_LIMITED"), ("404", "NOT_FOUND"), ("BAD", "UPSTREAM_UNAVAILABLE")):
            with pytest.raises(AdapterError) as exc:
                await adapter.discover({"channel_id": f"UC000000000000{suffix}"}, window)
            assert exc.value.code == expected


@pytest.mark.asyncio
async def test_youtube_inspect_extracts_preferred_manual_subtitle_json3() -> None:
    player = {
        "videoDetails": {
            "videoId": VIDEO_ID,
            "title": "Agentic RL Deep Dive",
            "author": "Lab Talk",
            "channelId": CHANNEL_ID,
            "shortDescription": "Repo: https://github.com/example/agent-rl",
            "lengthSeconds": "900",
            "viewCount": "1234",
        },
        "microformat": {"playerMicroformatRenderer": {"publishDate": "2026-01-02"}},
        "captions": {
            "playerCaptionsTracklistRenderer": {
                "captionTracks": [
                    {
                        "languageCode": "en",
                        "kind": "asr",
                        "baseUrl": "https://www.youtube.com/api/timedtext?v=x&lang=en&fmt=xml",
                    },
                    {
                        "languageCode": "zh-Hans",
                        "baseUrl": "https://www.youtube.com/api/timedtext?v=x&lang=zh-Hans&fmt=json3",
                    },
                ]
            }
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/watch":
            return httpx.Response(200, text=_watch_html(player), request=request)
        if "zh-Hans" in str(request.url):
            return httpx.Response(200, text=TIMEDTEXT_JSON3, request=request)
        return httpx.Response(500, request=request)

    async with _make_client(handler) as client:
        adapter = YouTubeAdapter(client)
        inspection = await adapter.inspect(f"https://youtu.be/{VIDEO_ID}")

    assert inspection.source.title == "Agentic RL Deep Dive"
    assert inspection.source.metadata["transcript_status"] == "fetched_subtitle"
    assert inspection.source.metadata["subtitle_language"] == "zh-Hans"
    assert inspection.source.metadata["subtitle_is_auto"] is False
    assert inspection.source.metadata["transcript_segments"] == [
        {"start": 0.0, "duration": 2.4, "text": "你好世界"},
        {"start": 2.4, "duration": 3.1, "text": "今天聊多智能体"},
    ]
    assert "subtitle_fetched" in inspection.signals
    assert inspection.content_excerpt == "你好世界 今天聊多智能体"
    assert inspection.source.extracted_links[0]["url"] == "https://github.com/example/agent-rl"


@pytest.mark.asyncio
@pytest.mark.parametrize("subtitle_body", [TIMEDTEXT_XML, TIMEDTEXT_SRV3])
async def test_youtube_inspect_parses_xml_and_srv3_timedtext(subtitle_body: str) -> None:
    player = {
        "videoDetails": {"videoId": VIDEO_ID, "title": "XML Subtitle Test"},
        "captions": {
            "playerCaptionsTracklistRenderer": {
                "captionTracks": [
                    {
                        "languageCode": "en",
                        "kind": "asr",
                        "baseUrl": "https://www.youtube.com/api/timedtext?v=x&lang=en",
                    }
                ]
            }
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/watch":
            return httpx.Response(200, text=_watch_html(player), request=request)
        return httpx.Response(200, text=subtitle_body, request=request)

    async with _make_client(handler) as client:
        inspection = await YouTubeAdapter(client).inspect(VIDEO_ID)

    assert inspection.source.metadata["transcript_status"] == "fetched_subtitle"
    assert inspection.source.metadata["subtitle_is_auto"] is True
    assert len(inspection.source.metadata["transcript_segments"]) == 2
    assert inspection.content_excerpt is not None


@pytest.mark.asyncio
async def test_youtube_inspect_fallbacks_when_no_captions_or_disallowed_subtitle_host() -> None:
    no_caption_player = {
        "videoDetails": {
            "videoId": VIDEO_ID,
            "title": "No Captions Video",
            "shortDescription": "Fallback description text.",
        }
    }
    bad_host_player = {
        "videoDetails": {"videoId": VIDEO_ID, "title": "Bad Sub Host"},
        "captions": {
            "playerCaptionsTracklistRenderer": {
                "captionTracks": [
                    {"languageCode": "en", "baseUrl": "https://evil.example.org/timedtext"}
                ]
            }
        },
    }
    unavailable_player = {"playabilityStatus": {"status": "ERROR", "reason": "Video unavailable"}}

    def handler(request: httpx.Request) -> httpx.Response:
        if VIDEO_ID in str(request.url):
            return httpx.Response(200, text=_watch_html(no_caption_player), request=request)
        if VIDEO_ID_2 in str(request.url):
            return httpx.Response(200, text=_watch_html(bad_host_player), request=request)
        if "ZZZZZZZZZZZ" in str(request.url):
            return httpx.Response(200, text=_watch_html(unavailable_player), request=request)
        return httpx.Response(200, text="<html><title>Plain Page - YouTube</title></html>", request=request)

    async with _make_client(handler) as client:
        adapter = YouTubeAdapter(client)

        no_cap = await adapter.inspect(f"https://www.youtube.com/shorts/{VIDEO_ID}")
        assert no_cap.source.metadata["transcript_status"] == "needs_asr"
        assert no_cap.content_excerpt == "Fallback description text."
        assert any("caption" in lim.lower() for lim in no_cap.limitations)

        bad_host = await adapter.inspect(VIDEO_ID_2)
        assert bad_host.source.metadata["transcript_status"] == "needs_asr"
        assert any("disallowed" in lim.lower() for lim in bad_host.limitations)

        plain = await adapter.inspect("12345678901")
        assert plain.source.title == "Plain Page"
        assert plain.source.metadata["transcript_status"] == "needs_asr"

        with pytest.raises(AdapterError) as missing:
            await adapter.inspect("ZZZZZZZZZZZ")
        assert missing.value.code == "NOT_FOUND"

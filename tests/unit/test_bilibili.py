from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from info_desk.sources.base import AdapterError
from info_desk.sources.bilibili import BilibiliAdapter, matches_bilibili_url
from info_desk.sources.registry import AdapterRegistration, AdapterRegistry

BVID = "BV1ab411c7mD"
BVID_2 = "BV1xy411z9kQ"
SECRET_COOKIE = "super-secret-sessdata-token"

VIEW_PAYLOAD = {
    "code": 0,
    "message": "0",
    "data": {
        "bvid": BVID,
        "aid": 123456,
        "cid": 789012,
        "title": "大模型推理优化实战",
        "desc": "论文 https://arxiv.org/abs/2601.00077 代码 https://github.com/example/infer 权重 https://huggingface.co/example/infer-8b",
        "pubdate": 1767312000,  # 2026-01-02T00:00:00Z
        "duration": 645,
        "tname": "人工智能",
        "pic": "http://i0.hdslb.com/bfs/archive/test.jpg",
        "owner": {"mid": 4242, "name": "AI工程师"},
        "stat": {"view": 10000, "like": 800, "favorite": 1200, "coin": 300},
    },
}

PLAYER_V2_PAYLOAD = {
    "code": 0,
    "message": "0",
    "data": {
        "subtitle": {
            "subtitles": [
                {
                    "lan": "en-US",
                    "subtitle_url": "//aisubtitle.hdslb.com/bfs/ai_subtitle/en.json",
                },
                {
                    "lan": "ai-zh",
                    "subtitle_url": "//aisubtitle.hdslb.com/bfs/ai_subtitle/zh.json",
                },
            ]
        }
    },
}

SUBTITLE_JSON = {
    "body": [
        {"from": 0.0, "to": 2.5, "content": "大家好，欢迎来到本期视频"},
        {"from": 2.5, "to": 6.0, "content": "今天拆解推理优化"},
        {"from": 6.0, "to": 7.0, "content": "   "},
    ]
}

FAV_LIST_PAYLOAD = {
    "code": 0,
    "data": {
        "has_more": True,
        "medias": [
            {
                "id": 123456,
                "bvid": BVID,
                "title": "收藏视频一",
                "intro": "参考 https://github.com/example/fav",
                "pubtime": 1767312000,  # 2026-01-02T00:00:00Z
                "duration": 300,
                "upper": {"mid": 4242, "name": "UP主A"},
                "cnt_info": {"play": 5000, "collect": 250, "thumb_up": 100, "coin": 50},
            },
            {
                "id": 999999,
                "bvid": BVID_2,
                "title": "旧视频",
                "intro": "",
                "pubtime": 1764547200,  # 2025-12-01T00:00:00Z
                "duration": 120,
            },
        ],
    },
}

SPACE_SEARCH_PAYLOAD = {
    "code": 0,
    "data": {
        "list": {
            "vlist": [
                {
                    "aid": 555,
                    "bvid": BVID,
                    "title": "空间投稿视频",
                    "description": "论文 https://arxiv.org/abs/2601.00088",
                    "created": 1767312000,
                    "author": "UP主B",
                    "play": 2000,
                    "length": "12:34",
                }
            ]
        },
        "page": {"pn": 1, "ps": 20, "count": 45},
    },
}


def _make_client(handler) -> httpx.AsyncClient:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client.max_retries = 0  # type: ignore[attr-defined]
    return client


def test_bilibili_capabilities_and_target_matching() -> None:
    adapter = BilibiliAdapter(_make_client(lambda req: httpx.Response(200, request=req)))
    caps = adapter.capabilities
    assert caps.source_types == ("bilibili_video",)
    assert caps.discovery_mode == "poll"
    assert caps.window_filtering == "client"
    assert caps.request_hosts == ("api.bilibili.com", "www.bilibili.com", "aisubtitle.hdslb.com")
    assert caps.min_request_interval_seconds == 2.0
    assert caps.title_priorities == {"bilibili_video": 75}

    registry = AdapterRegistry([AdapterRegistration("bilibili", adapter, caps)])
    assert registry.feed_for_source_type("bilibili_video") == "bilibili"

    assert matches_bilibili_url(BVID) is True
    assert matches_bilibili_url(f"https://www.bilibili.com/video/{BVID}/") is True
    assert matches_bilibili_url(f"https://bilibili.com/video/{BVID}?p=1") is True
    assert matches_bilibili_url(f"http://www.bilibili.com/video/{BVID}") is False
    assert matches_bilibili_url(f"https://user:pass@www.bilibili.com/video/{BVID}") is False
    assert matches_bilibili_url("https://www.bilibili.com/bangumi/play/ss123") is False
    assert matches_bilibili_url("not-a-bv-id") is False


@pytest.mark.asyncio
async def test_bilibili_inspect_without_cookie_computes_fav_ratio_and_falls_back() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=VIEW_PAYLOAD, request=request)

    async with _make_client(handler) as client:
        inspection = await BilibiliAdapter(client).inspect(f"https://www.bilibili.com/video/{BVID}")

    assert len(requests) == 1
    assert "cookie" not in {k.lower() for k in requests[0].headers}
    src = inspection.source
    assert src.source_uid == BVID
    assert src.metadata["fav_ratio"] == 0.12
    assert src.metadata["transcript_status"] == "needs_asr"
    assert src.metadata["thumbnail_url"] == "https://i0.hdslb.com/bfs/archive/test.jpg"
    assert {link["url"] for link in src.extracted_links} == {
        "https://arxiv.org/abs/2601.00077",
        "https://github.com/example/infer",
        "https://huggingface.co/example/infer-8b",
    }
    assert any("BILIBILI_SESSDATA" in lim for lim in inspection.limitations)


@pytest.mark.asyncio
async def test_bilibili_inspect_with_cookie_fetches_subtitle_without_leaking_cookie() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/x/web-interface/view":
            return httpx.Response(200, json=VIEW_PAYLOAD, request=request)
        if request.url.path == "/x/player/v2":
            return httpx.Response(200, json=PLAYER_V2_PAYLOAD, request=request)
        if request.url.host == "aisubtitle.hdslb.com":
            return httpx.Response(200, json=SUBTITLE_JSON, request=request)
        return httpx.Response(404, request=request)

    async with _make_client(handler) as client:
        adapter = BilibiliAdapter(client, sessdata=SECRET_COOKIE)
        inspection = await adapter.inspect(BVID)

    player_req = next(r for r in requests if r.url.path == "/x/player/v2")
    sub_req = next(r for r in requests if r.url.host == "aisubtitle.hdslb.com")
    assert player_req.headers.get("cookie") == f"SESSDATA={SECRET_COOKIE}"
    assert "cookie" not in {k.lower() for k in sub_req.headers}
    assert str(sub_req.url) == "https://aisubtitle.hdslb.com/bfs/ai_subtitle/zh.json"

    assert inspection.source.metadata["transcript_status"] == "fetched_subtitle"
    assert inspection.source.metadata["subtitle_language"] == "ai-zh"
    assert inspection.source.metadata["transcript_segments"] == [
        {"start": 0.0, "duration": 2.5, "text": "大家好，欢迎来到本期视频"},
        {"start": 2.5, "duration": 3.5, "text": "今天拆解推理优化"},
    ]
    assert "subtitle_fetched" in inspection.signals
    assert inspection.content_excerpt == "大家好，欢迎来到本期视频 今天拆解推理优化"


@pytest.mark.asyncio
async def test_bilibili_subtitle_failure_does_not_expose_secret_cookie() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/web-interface/view":
            return httpx.Response(200, json=VIEW_PAYLOAD, request=request)
        return httpx.Response(412, text=f"blocked {SECRET_COOKIE}", request=request)

    async with _make_client(handler) as client:
        adapter = BilibiliAdapter(client, sessdata=SECRET_COOKIE)
        inspection = await adapter.inspect(BVID)

    assert inspection.source.metadata["transcript_status"] == "needs_asr"
    assert all(SECRET_COOKIE not in lim for lim in inspection.limitations)
    assert any("UPSTREAM_FORBIDDEN" in lim for lim in inspection.limitations)


@pytest.mark.asyncio
async def test_bilibili_discover_favorites_and_space_feeds() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/x/v3/fav/resource/list":
            return httpx.Response(200, json=FAV_LIST_PAYLOAD, request=request)
        if request.url.path == "/x/space/wbi/arc/search":
            return httpx.Response(200, json=SPACE_SEARCH_PAYLOAD, request=request)
        return httpx.Response(404, request=request)

    window = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 3, tzinfo=UTC))
    async with _make_client(handler) as client:
        adapter = BilibiliAdapter(client, page_size=20)
        fav = await adapter.discover({"media_id": "123456"}, window)
        space = await adapter.discover({"mid": "4242"}, window)

    assert len(fav.records) == 1
    assert fav.records[0].source_uid == BVID
    assert fav.records[0].metadata["fav_ratio"] == 0.05
    assert fav.next_page_token == "2"
    assert fav.page_complete is False

    assert len(space.records) == 1
    assert space.records[0].metadata["duration_sec"] == 754
    assert space.next_page_token == "2"
    assert space.page_complete is False


@pytest.mark.asyncio
async def test_bilibili_error_classification_412_429_and_api_codes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        mid = request.url.params.get("mid", "")
        if mid == "412":
            return httpx.Response(412, request=request)
        if mid == "429":
            return httpx.Response(429, headers={"Retry-After": "30"}, request=request)
        if mid == "352":
            return httpx.Response(200, json={"code": -352, "message": "risk"}, request=request)
        if mid == "509":
            return httpx.Response(200, json={"code": -509, "message": "limit"}, request=request)
        if mid == "404":
            return httpx.Response(200, json={"code": -404, "message": "missing"}, request=request)
        return httpx.Response(200, text="not-json", request=request)

    window = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 3, tzinfo=UTC))
    async with _make_client(handler) as client:
        adapter = BilibiliAdapter(client)

        with pytest.raises(AdapterError) as missing_q:
            await adapter.discover({}, window)
        assert missing_q.value.code == "INVALID_TARGET"

        with pytest.raises(AdapterError) as bad_mid:
            await adapter.discover({"mid": "abc"}, window)
        assert bad_mid.value.code == "INVALID_TARGET"

        with pytest.raises(AdapterError) as bad_cursor:
            await adapter.discover({"mid": "1"}, window, page_token="0")
        assert bad_cursor.value.code == "INVALID_CURSOR"

        for mid, expected in (
            ("412", "UPSTREAM_FORBIDDEN"),
            ("429", "RATE_LIMITED"),
            ("352", "UPSTREAM_FORBIDDEN"),
            ("509", "RATE_LIMITED"),
            ("404", "NOT_FOUND"),
            ("999", "UPSTREAM_UNAVAILABLE"),
        ):
            with pytest.raises(AdapterError) as exc:
                await adapter.discover({"mid": mid}, window)
            assert exc.value.code == expected
            if mid == "429":
                assert exc.value.retry_after_seconds == 30.0


def test_bilibili_rejects_unsafe_thumbnail_url_schemes() -> None:
    adapter = BilibiliAdapter(_make_client(lambda req: httpx.Response(200, request=req)))
    for bad_pic in ("javascript:alert(1)", "file:///etc/passwd", "https://u:p@i0.hdslb.com/a.jpg"):
        src = adapter.normalize({"bvid": BVID, "title": "T", "pic": bad_pic})
        assert "thumbnail_url" not in src.metadata
    proto_rel = adapter.normalize({"bvid": BVID, "title": "T", "pic": "//i0.hdslb.com/a.jpg"})
    assert proto_rel.metadata["thumbnail_url"] == "https://i0.hdslb.com/a.jpg"

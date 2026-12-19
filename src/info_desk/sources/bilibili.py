"""Bilibili video, favorites, space feed, and official/AI subtitle adapter."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

import httpx

from .base import (
    AdapterError,
    CandidateSource,
    PageResult,
    SourceCapabilities,
    SourceInspection,
    bounded_get,
    clean_text,
    now_utc,
    parse_window_token,
    utc_iso,
)

API_BASE = "https://api.bilibili.com"
BILIBILI_HOSTS = frozenset({"www.bilibili.com", "bilibili.com"})
SUBTITLE_HOSTS = frozenset({"aisubtitle.hdslb.com"})
BVID_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
DIGITS_RE = re.compile(r"^\d+$")
LINK_RE = re.compile(
    r"https?://(?:www\.)?(?:arxiv\.org|github\.com|huggingface\.co)/[^\s<>\]\)\"'{}]+",
    re.IGNORECASE,
)

EXCERPT_LIMIT = 4_000
DESCRIPTION_LIMIT = 800
MAX_EXTRACTED_LINKS = 50
DEFAULT_PAGE_SIZE = 20

_SUBTITLE_LANG_PRIORITY = (
    "zh-cn",
    "zh-hans",
    "zh-hant",
    "zh-tw",
    "zh-hk",
    "ai-zh",
    "en-us",
    "en",
    "ai-en",
)


def matches_bilibili_url(target: str) -> bool:
    """Return True if target is a bare BV ID or supported Bilibili HTTPS video URL."""
    stripped = target.strip()
    if not stripped:
        return False
    try:
        _extract_bvid(stripped)
        return True
    except AdapterError:
        return False


class BilibiliAdapter:
    """Adapter for Bilibili videos, favorites lists, UP space feeds, and L1 subtitles."""

    capabilities = SourceCapabilities(
        source_types=("bilibili_video",),
        discovery_mode="poll",
        window_resolution_seconds=None,
        window_filtering="client",
        durable_cursor=False,
        supports_inspect=True,
        target_matcher=matches_bilibili_url,
        request_hosts=("api.bilibili.com", "www.bilibili.com", "aisubtitle.hdslb.com"),
        min_request_interval_seconds=2.0,
        watch_interval_hours=6,
        title_priorities={"bilibili_video": 75},
    )

    def __init__(
        self,
        client: httpx.AsyncClient,
        sessdata: str | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
    ):
        self.client = client
        cleaned = sessdata.strip() if sessdata else ""
        self._sessdata = cleaned or None
        self.page_size = max(1, min(page_size, 50))

    def normalize(self, raw: dict[str, Any]) -> CandidateSource:
        bvid = _extract_bvid(str(raw.get("bvid") or raw.get("id") or ""))
        url = f"https://www.bilibili.com/video/{bvid}"
        raw_desc = str(raw.get("desc") or raw.get("description") or raw.get("intro") or "")
        description = clean_text(raw_desc, DESCRIPTION_LIMIT)
        title = clean_text(raw.get("title"), 800) or bvid

        owner = raw.get("owner") if isinstance(raw.get("owner"), dict) else {}
        upper = raw.get("upper") if isinstance(raw.get("upper"), dict) else {}
        stat = raw.get("stat") if isinstance(raw.get("stat"), dict) else {}
        cnt_info = raw.get("cnt_info") if isinstance(raw.get("cnt_info"), dict) else {}

        view = _to_int(stat.get("view") if "view" in stat else cnt_info.get("play", raw.get("play")))
        like = _to_int(stat.get("like") if "like" in stat else cnt_info.get("thumb_up"))
        favorite = _to_int(
            stat.get("favorite") if "favorite" in stat else cnt_info.get("collect")
        )
        coin = _to_int(stat.get("coin") if "coin" in stat else cnt_info.get("coin"))
        fav_ratio = (
            round(favorite / max(view or 0, 1), 6) if favorite is not None else None
        )

        published_raw = (
            raw.get("pubdate")
            or raw.get("pubtime")
            or raw.get("created")
            or raw.get("ctime")
        )
        published_at = _parse_timestamp_or_iso(published_raw)
        duration_sec = _parse_duration_sec(raw.get("duration") or raw.get("length"))

        metadata: dict[str, Any] = {
            "bvid": bvid,
            "aid": _to_int(raw.get("aid") or raw.get("id")),
            "cid": _to_int(raw.get("cid")),
            "owner_name": clean_text(
                owner.get("name") or upper.get("name") or raw.get("author"), 200
            )
            or None,
            "owner_mid": _to_int(
                owner.get("mid") or upper.get("mid") or raw.get("mid")
            ),
            "duration_sec": duration_sec,
            "view": view,
            "like": like,
            "favorite": favorite,
            "coin": coin,
            "fav_ratio": fav_ratio,
            "transcript_status": raw.get("transcript_status") or "needs_asr",
        }
        if raw.get("pic") or raw.get("cover"):
            thumb = _normalize_https_url(str(raw.get("pic") or raw.get("cover")))
            if thumb:
                metadata["thumbnail_url"] = thumb
        if raw.get("tname"):
            metadata["category"] = clean_text(raw["tname"], 100)
        if raw.get("transcript_segments") is not None:
            metadata["transcript_segments"] = raw["transcript_segments"]
        if raw.get("subtitle_language") is not None:
            metadata["subtitle_language"] = raw["subtitle_language"]

        extracted_links = _extract_links(raw_desc, origin="bilibili_description")
        return CandidateSource(
            source_type="bilibili_video",
            source_uid=bvid,
            external_id=bvid,
            url=url,
            title=title,
            description=description,
            published_at=published_at,
            source_updated_at=published_at,
            metadata=metadata,
            extracted_links=extracted_links,
        )

    async def discover(
        self,
        query: dict[str, Any],
        window: tuple[datetime, datetime],
        page_token: str | None = None,
    ) -> PageResult:
        page = parse_window_token(page_token, default=1)
        if page < 1:
            raise AdapterError("INVALID_CURSOR", "Invalid Bilibili page token.")

        media_id = str(query.get("media_id") or "").strip()
        mid = str(query.get("mid") or "").strip()
        if media_id:
            return await self._discover_favorites(media_id, window, page)
        if mid:
            return await self._discover_space(mid, window, page)
        raise AdapterError(
            "INVALID_TARGET", "Bilibili discovery requires either 'media_id' or 'mid'."
        )

    async def _discover_favorites(
        self,
        media_id: str,
        window: tuple[datetime, datetime],
        page: int,
    ) -> PageResult:
        if not DIGITS_RE.fullmatch(media_id):
            raise AdapterError("INVALID_TARGET", "Invalid Bilibili favorites media_id.")
        response = await bounded_get(
            self.client,
            f"{API_BASE}/x/v3/fav/resource/list",
            params={
                "media_id": media_id,
                "pn": page,
                "ps": self.page_size,
                "platform": "web",
            },
            headers=self._api_headers(include_auth=True),
        )
        _check_http_status(response, "favorites list fetch")
        payload = _parse_json_object(response, "favorites list fetch")
        data = _check_api_code(payload, "favorites list fetch")

        medias = data.get("medias") if isinstance(data, dict) else None
        if not isinstance(medias, list):
            medias = []
        candidates: list[CandidateSource] = []
        warnings: list[str] = []
        for item in medias:
            if not isinstance(item, dict) or not item.get("bvid"):
                continue
            candidates.append(self.normalize(item))

        if any(record.published_at is None for record in candidates):
            warnings.append("BILIBILI_PUBLISHED_TIME_MISSING")

        window_start, window_end = _as_utc(window[0]), _as_utc(window[1])
        records = [
            record
            for record in candidates
            if record.published_at is None
            or _in_window(record.published_at, window_start, window_end)
        ]
        has_more = bool(data.get("has_more")) if isinstance(data, dict) else False
        return PageResult(
            records=records,
            next_page_token=str(page + 1) if has_more else None,
            page_complete=not has_more,
            source_response_incomplete=False,
            warnings=warnings,
        )

    async def _discover_space(
        self,
        mid: str,
        window: tuple[datetime, datetime],
        page: int,
    ) -> PageResult:
        if not DIGITS_RE.fullmatch(mid):
            raise AdapterError("INVALID_TARGET", "Invalid Bilibili user mid.")
        response = await bounded_get(
            self.client,
            f"{API_BASE}/x/space/wbi/arc/search",
            params={
                "mid": mid,
                "pn": page,
                "ps": self.page_size,
                "order": "pubdate",
            },
            headers=self._api_headers(include_auth=True),
        )
        _check_http_status(response, "space archive search")
        payload = _parse_json_object(response, "space archive search")
        data = _check_api_code(payload, "space archive search")

        list_block = data.get("list") if isinstance(data, dict) else None
        vlist = list_block.get("vlist") if isinstance(list_block, dict) else None
        if not isinstance(vlist, list):
            vlist = []
        candidates: list[CandidateSource] = []
        warnings: list[str] = []
        for item in vlist:
            if not isinstance(item, dict) or not item.get("bvid"):
                continue
            candidates.append(self.normalize(item))

        if any(record.published_at is None for record in candidates):
            warnings.append("BILIBILI_PUBLISHED_TIME_MISSING")

        window_start, window_end = _as_utc(window[0]), _as_utc(window[1])
        records = [
            record
            for record in candidates
            if record.published_at is None
            or _in_window(record.published_at, window_start, window_end)
        ]
        page_info = data.get("page") if isinstance(data, dict) else None
        total = _to_int(page_info.get("count")) if isinstance(page_info, dict) else None
        has_more = total is not None and (page * self.page_size) < total and bool(vlist)
        if total is None and vlist:
            warnings.append("BILIBILI_TOTAL_MISSING")
        return PageResult(
            records=records,
            next_page_token=str(page + 1) if has_more else None,
            page_complete=not has_more,
            source_response_incomplete=total is None and bool(vlist),
            warnings=warnings,
        )

    async def inspect(self, target: str) -> SourceInspection:
        bvid = _extract_bvid(target)
        response = await bounded_get(
            self.client,
            f"{API_BASE}/x/web-interface/view",
            params={"bvid": bvid},
            headers=self._api_headers(include_auth=False),
        )
        _check_http_status(response, "video view fetch")
        payload = _parse_json_object(response, "video view fetch")
        data = _check_api_code(payload, "video view fetch")
        if not isinstance(data, dict) or not data.get("bvid"):
            raise AdapterError("NOT_FOUND", "Bilibili video was not found.")

        raw = dict(data)
        raw["transcript_status"] = "needs_asr"
        limitations: list[str] = []
        signals: list[str] = []
        segments: list[dict[str, Any]] = []

        aid = _to_int(data.get("aid"))
        cid = _to_int(data.get("cid"))
        if not self._sessdata:
            limitations.append(
                "No BILIBILI_SESSDATA configured; skipping official/AI subtitle fetch."
            )
        elif aid and cid:
            segments, sub_lang, sub_limitations = await self._fetch_subtitles(aid, cid)
            limitations.extend(sub_limitations)
            if segments:
                raw["transcript_segments"] = segments
                raw["transcript_status"] = "fetched_subtitle"
                raw["subtitle_language"] = sub_lang
                signals.append("subtitle_fetched")
        else:
            limitations.append("Bilibili video metadata lacked aid/cid for subtitle lookup.")

        source = self.normalize(raw)
        if segments:
            excerpt = " ".join(seg["text"] for seg in segments)[:EXCERPT_LIMIT]
        else:
            raw_desc = str(data.get("desc") or "")
            excerpt = raw_desc[:EXCERPT_LIMIT] or None

        return SourceInspection(
            source=source,
            checked_at=now_utc(),
            signals=signals,
            extracted_links=source.extracted_links,
            content_excerpt=excerpt,
            limitations=limitations,
        )

    async def _fetch_subtitles(
        self,
        aid: int,
        cid: int,
    ) -> tuple[list[dict[str, Any]], str | None, list[str]]:
        try:
            response = await bounded_get(
                self.client,
                f"{API_BASE}/x/player/v2",
                params={"aid": aid, "cid": cid},
                headers=self._api_headers(include_auth=True),
            )
            _check_http_status(response, "player subtitle lookup")
            payload = _parse_json_object(response, "player subtitle lookup")
            data = _check_api_code(payload, "player subtitle lookup")
        except AdapterError as exc:
            return [], None, [f"Bilibili subtitle lookup unavailable ({exc.code})."]
        except httpx.HTTPError:
            return [], None, ["Bilibili subtitle lookup request failed."]

        subtitle_block = data.get("subtitle") if isinstance(data, dict) else None
        tracks = subtitle_block.get("subtitles") if isinstance(subtitle_block, dict) else None
        if not isinstance(tracks, list) or not tracks:
            return [], None, ["No Bilibili subtitles were available for this video."]

        valid_tracks = [
            track
            for track in tracks
            if isinstance(track, dict) and str(track.get("subtitle_url") or "").strip()
        ]
        if not valid_tracks:
            return [], None, ["No usable Bilibili subtitle URLs were available."]

        chosen = _select_subtitle_track(valid_tracks)
        subtitle_url = _normalize_subtitle_url(str(chosen["subtitle_url"]))
        if not subtitle_url:
            return [], None, ["Bilibili subtitle URL host was disallowed."]

        try:
            sub_response = await bounded_get(
                self.client,
                subtitle_url,
                headers={"Referer": "https://www.bilibili.com/"},
            )
            if sub_response.status_code >= 400:
                return [], None, [f"Bilibili subtitle JSON fetch returned HTTP {sub_response.status_code}."]
            sub_payload = sub_response.json()
        except (AdapterError, httpx.HTTPError, ValueError):
            return [], None, ["Bilibili subtitle JSON could not be fetched or parsed."]

        segments = _parse_subtitle_body(sub_payload)
        if not segments:
            return [], None, ["Bilibili subtitle track contained no segments."]
        lang = str(chosen.get("lan") or "").strip() or None
        return segments, lang, []

    def _api_headers(self, *, include_auth: bool) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "Referer": "https://www.bilibili.com/",
        }
        if include_auth and self._sessdata:
            headers["Cookie"] = f"SESSDATA={self._sessdata}"
        return headers


def _extract_bvid(target: str) -> str:
    stripped = target.strip()
    if not stripped:
        raise AdapterError("INVALID_TARGET", "Bilibili video target is empty.")
    if "://" not in stripped:
        match = BVID_RE.fullmatch(stripped)
        if match:
            return match.group(1)
        raise AdapterError("INVALID_TARGET", "Invalid Bilibili BV identifier.")
    parsed = urlparse(stripped)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in BILIBILI_HOSTS
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise AdapterError(
            "INVALID_TARGET", "Only official Bilibili HTTPS video URLs and BV IDs are supported."
        )
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or parts[0] != "video":
        raise AdapterError("INVALID_TARGET", "Target is not a Bilibili video URL.")
    match = BVID_RE.fullmatch(parts[1])
    if not match:
        raise AdapterError("INVALID_TARGET", "Invalid Bilibili BV identifier in URL.")
    return match.group(1)


def _select_subtitle_track(tracks: list[dict[str, Any]]) -> dict[str, Any]:
    def _rank(track: dict[str, Any]) -> int:
        lang = str(track.get("lan") or "").lower()
        try:
            return _SUBTITLE_LANG_PRIORITY.index(lang)
        except ValueError:
            return len(_SUBTITLE_LANG_PRIORITY)

    return min(tracks, key=_rank)


def _normalize_subtitle_url(raw: str) -> str | None:
    url = _normalize_https_url(raw)
    if not url:
        return None
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in SUBTITLE_HOSTS or parsed.port is not None:
        return None
    return url


def _normalize_https_url(raw: str) -> str | None:
    stripped = raw.strip()
    if not stripped:
        return None
    if stripped.startswith("//"):
        candidate = f"https:{stripped}"
    elif stripped.startswith("http://"):
        candidate = f"https://{stripped.removeprefix('http://')}"
    else:
        candidate = stripped
    parsed = urlparse(candidate)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return candidate


def _parse_subtitle_body(payload: Any) -> list[dict[str, Any]]:
    body = payload.get("body") if isinstance(payload, dict) else None
    if not isinstance(body, list):
        return []
    segments: list[dict[str, Any]] = []
    for item in body:
        if not isinstance(item, dict):
            continue
        text = str(item.get("content") or "").strip()
        if not text:
            continue
        start = _to_float(item.get("from"))
        end = _to_float(item.get("to"))
        if start is None or end is None:
            continue
        segments.append(
            {
                "start": round(start, 3),
                "duration": round(max(0.0, end - start), 3),
                "text": text,
            }
        )
    return segments


def _extract_links(text: str, *, origin: str) -> list[dict[str, Any]]:
    seen: set[str] = set()
    links: list[dict[str, Any]] = []
    for match in LINK_RE.findall(text):
        url = match.rstrip(".,;:!?)'\"}")
        if url in seen:
            continue
        seen.add(url)
        links.append(
            {
                "url": url,
                "relation_type": "references",
                "evidence_level": "weak",
                "evidence_origin": origin,
            }
        )
        if len(links) >= MAX_EXTRACTED_LINKS:
            break
    return links


def _check_http_status(response: httpx.Response, context: str) -> None:
    status = response.status_code
    if status < 400:
        return
    if status == 429:
        raise AdapterError(
            "RATE_LIMITED",
            f"Bilibili rate limited request during {context}.",
            retry_after_seconds=_retry_after_seconds(response),
        )
    if status == 412:
        raise AdapterError(
            "UPSTREAM_FORBIDDEN",
            f"Bilibili blocked the request (HTTP 412 risk control) during {context}.",
        )
    if status in {401, 403}:
        raise AdapterError("UPSTREAM_FORBIDDEN", f"Bilibili denied access during {context}.")
    if status == 404:
        raise AdapterError("NOT_FOUND", f"Bilibili resource was not found during {context}.")
    raise AdapterError(
        "UPSTREAM_UNAVAILABLE", f"Bilibili returned HTTP {status} during {context}."
    )


def _parse_json_object(response: httpx.Response, context: str) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise AdapterError(
            "UPSTREAM_UNAVAILABLE", f"Bilibili returned invalid JSON during {context}."
        ) from exc
    if not isinstance(payload, dict):
        raise AdapterError(
            "UPSTREAM_UNAVAILABLE", f"Bilibili returned unexpected payload during {context}."
        )
    return payload


def _check_api_code(payload: dict[str, Any], context: str) -> Any:
    code = _to_int(payload.get("code"))
    if code == 0:
        return payload.get("data")
    if code in {-404, 62002, 62004, 62012}:
        raise AdapterError("NOT_FOUND", f"Bilibili resource was not found during {context}.")
    if code in {-412, -352, -101, -403}:
        raise AdapterError(
            "UPSTREAM_FORBIDDEN",
            f"Bilibili denied or risk-controlled request (code {code}) during {context}.",
        )
    if code in {-509, -429}:
        raise AdapterError(
            "RATE_LIMITED", f"Bilibili rate limited request (code {code}) during {context}."
        )
    raise AdapterError(
        "UPSTREAM_UNAVAILABLE", f"Bilibili API error (code {code}) during {context}."
    )


def _retry_after_seconds(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return max(0.0, dt.timestamp() - datetime.now(UTC).timestamp())
        except (TypeError, ValueError, OverflowError):
            return None


def _parse_timestamp_or_iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(float(value), tz=UTC).isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        )
    text = str(value).strip()
    if text.isdigit() and int(text) > 0:
        return datetime.fromtimestamp(int(text), tz=UTC).isoformat(timespec="seconds").replace(
            "+00:00", "Z"
        )
    return utc_iso(value)


def _parse_duration_sec(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return max(0, int(value))
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    parts = text.split(":")
    if all(part.isdigit() for part in parts) and len(parts) in {2, 3}:
        nums = [int(part) for part in parts]
        if len(nums) == 2:
            return nums[0] * 60 + nums[1]
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    return None


def _to_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _in_window(value: str, start: datetime, end: datetime) -> bool:
    parsed = datetime.fromisoformat(value)
    return start <= _as_utc(parsed) < end

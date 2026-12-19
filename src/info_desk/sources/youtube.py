"""YouTube channel Atom feed and video/subtitle adapter."""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qs, urlparse
from xml.etree import ElementTree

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
    utc_iso,
)

ATOM = "{http://www.w3.org/2005/Atom}"
YT = "{http://www.youtube.com/xml/schemas/2015}"
MEDIA = "{http://search.yahoo.com/mrss/}"

YOUTUBE_HOSTS = frozenset({"www.youtube.com", "youtube.com", "youtu.be"})
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
CHANNEL_ID_RE = re.compile(r"^UC[A-Za-z0-9_-]{10,40}$")
LINK_RE = re.compile(
    r"https?://(?:www\.)?(?:arxiv\.org|github\.com|huggingface\.co)/[^\s<>\]\)\"'{}]+",
    re.IGNORECASE,
)
PLAYER_RESPONSE_MARKER_RE = re.compile(
    r'(?:var\s+ytInitialPlayerResponse|window\[\s*["\']ytInitialPlayerResponse["\']\s*\]'
    r'|ytInitialPlayerResponse)\s*=\s*',
)
TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
META_DESC_RE = re.compile(
    r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']*)["\']',
    re.IGNORECASE,
)

EXCERPT_LIMIT = 4_000
DESCRIPTION_LIMIT = 800
MAX_EXTRACTED_LINKS = 50


def matches_youtube_url(target: str) -> bool:
    """Return True if target is a bare 11-char video ID or supported YouTube HTTPS URL."""
    stripped = target.strip()
    if not stripped:
        return False
    if "://" not in stripped:
        return bool(VIDEO_ID_RE.fullmatch(stripped))
    try:
        _extract_video_id(stripped)
        return True
    except AdapterError:
        return False


class YouTubeAdapter:
    """Adapter for YouTube channel Atom feeds and watch-page subtitle extraction."""

    feed_endpoint = "https://www.youtube.com/feeds/videos.xml"
    capabilities = SourceCapabilities(
        source_types=("youtube_video",),
        discovery_mode="poll",
        window_resolution_seconds=None,
        window_filtering="client",
        durable_cursor=False,
        supports_inspect=True,
        target_matcher=matches_youtube_url,
        request_hosts=("www.youtube.com", "youtube.com", "youtu.be"),
        min_request_interval_seconds=1.0,
        watch_interval_hours=6,
        title_priorities={"youtube_video": 75},
    )

    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    def normalize(self, raw: dict[str, Any]) -> CandidateSource:
        raw_id = str(raw.get("video_id") or raw.get("id") or "").strip()
        video_id = _extract_video_id(raw_id)
        url = f"https://www.youtube.com/watch?v={video_id}"
        raw_description = str(raw.get("description") or "")
        description = clean_text(raw_description, DESCRIPTION_LIMIT)
        title = clean_text(raw.get("title"), 800) or video_id

        metadata: dict[str, Any] = {
            "video_id": video_id,
            "transcript_status": raw.get("transcript_status") or "needs_asr",
        }
        for key in (
            "channel_id",
            "author",
            "thumbnail_url",
            "views",
            "duration_sec",
            "subtitle_language",
            "subtitle_is_auto",
            "transcript_segments",
        ):
            if raw.get(key) is not None:
                metadata[key] = raw[key]

        extracted_links = _extract_links(raw_description, origin="youtube_description")
        return CandidateSource(
            source_type="youtube_video",
            source_uid=video_id,
            external_id=video_id,
            url=url,
            title=title,
            description=description,
            published_at=utc_iso(raw.get("published_at") or raw.get("published")),
            source_updated_at=utc_iso(raw.get("source_updated_at") or raw.get("updated")),
            metadata=metadata,
            extracted_links=extracted_links,
        )

    async def discover(
        self,
        query: dict[str, Any],
        window: tuple[datetime, datetime],
        page_token: str | None = None,
    ) -> PageResult:
        if page_token is not None:
            raise AdapterError(
                "INVALID_CURSOR", "YouTube channel Atom feeds do not support cursor pagination."
            )
        channel_id = _validate_channel_id(str(query.get("channel_id") or ""))
        response = await bounded_get(
            self.client,
            self.feed_endpoint,
            params={"channel_id": channel_id},
        )
        _check_http_status(response, "YouTube channel feed fetch")

        entries = _parse_channel_feed(response.content, fallback_channel_id=channel_id)
        candidates = [self.normalize(entry) for entry in entries]

        warnings: list[str] = []
        if any(record.published_at is None for record in candidates):
            warnings.append("YOUTUBE_PUBLISHED_TIME_MISSING")

        window_start, window_end = _as_utc(window[0]), _as_utc(window[1])
        records = [
            record
            for record in candidates
            if record.published_at is None
            or _in_window(record.published_at, window_start, window_end)
        ]

        return PageResult(
            records=records,
            next_page_token=None,
            page_complete=True,
            source_response_incomplete=False,
            warnings=warnings,
        )

    async def inspect(self, target: str) -> SourceInspection:
        video_id = _extract_video_id(target)
        watch_url = f"https://www.youtube.com/watch?v={video_id}"
        response = await bounded_get(self.client, watch_url)
        _check_http_status(response, "YouTube video inspection")

        page_html = response.text
        player = _extract_player_response(page_html)
        limitations: list[str] = []
        signals: list[str] = []

        raw: dict[str, Any] = {"video_id": video_id, "transcript_status": "needs_asr"}
        if player:
            _populate_from_player_response(raw, player)
            playability = player.get("playabilityStatus")
            if isinstance(playability, dict) and playability.get("status") == "ERROR":
                if not raw.get("title"):
                    raise AdapterError("NOT_FOUND", "YouTube video is unavailable.")
                limitations.append(
                    f"YouTube playability status: {clean_text(playability.get('reason'), 200) or 'ERROR'}."
                )
        else:
            limitations.append("ytInitialPlayerResponse was not present in the watch page HTML.")

        if not raw.get("title"):
            title_match = TITLE_TAG_RE.search(page_html)
            if title_match:
                cleaned = html.unescape(title_match.group(1)).strip()
                cleaned = re.sub(r"\s*-\s*YouTube$", "", cleaned)
                raw["title"] = cleaned
        if not raw.get("description"):
            desc_match = META_DESC_RE.search(page_html)
            if desc_match:
                raw["description"] = html.unescape(desc_match.group(1)).strip()

        tracks = _caption_tracks(player) if player else []
        transcript_segments: list[dict[str, Any]] = []
        if tracks:
            chosen = _select_caption_track(tracks)
            base_url = str(chosen.get("baseUrl") or "").strip()
            lang = chosen.get("languageCode")
            is_auto = chosen.get("kind") == "asr"
            if base_url and _is_allowed_subtitle_url(base_url):
                try:
                    sub_response = await bounded_get(self.client, base_url)
                    if sub_response.status_code < 400:
                        transcript_segments = _parse_timedtext(sub_response.content)
                        if transcript_segments:
                            raw["transcript_segments"] = transcript_segments
                            raw["transcript_status"] = "fetched_subtitle"
                            raw["subtitle_language"] = lang
                            raw["subtitle_is_auto"] = is_auto
                            signals.append("subtitle_fetched")
                        else:
                            limitations.append("YouTube subtitle track returned no segments.")
                    else:
                        limitations.append(
                            f"YouTube subtitle fetch returned HTTP {sub_response.status_code}."
                        )
                except (AdapterError, httpx.HTTPError):
                    limitations.append("YouTube subtitle fetch failed.")
            else:
                limitations.append("YouTube subtitle track URL was missing or disallowed.")
        else:
            limitations.append("No YouTube caption tracks were available; ASR fallback needed.")

        source = self.normalize(raw)
        if transcript_segments:
            excerpt = " ".join(seg["text"] for seg in transcript_segments)[:EXCERPT_LIMIT]
        else:
            raw_desc = str(raw.get("description") or "")
            excerpt = raw_desc[:EXCERPT_LIMIT] or None

        return SourceInspection(
            source=source,
            checked_at=now_utc(),
            signals=signals,
            extracted_links=source.extracted_links,
            content_excerpt=excerpt,
            limitations=limitations,
        )


def _extract_video_id(target: str) -> str:
    stripped = target.strip()
    if not stripped:
        raise AdapterError("INVALID_TARGET", "YouTube video target is empty.")
    if "://" not in stripped:
        if VIDEO_ID_RE.fullmatch(stripped):
            return stripped
        raise AdapterError("INVALID_TARGET", "Invalid YouTube video identifier.")
    parsed = urlparse(stripped)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in YOUTUBE_HOSTS
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise AdapterError(
            "INVALID_TARGET", "Only official YouTube HTTPS URLs and video IDs are supported."
        )
    candidate: str | None = None
    if parsed.hostname == "youtu.be":
        parts = [part for part in parsed.path.split("/") if part]
        candidate = parts[0] if parts else None
    elif parsed.path == "/watch":
        values = parse_qs(parsed.query).get("v") or []
        candidate = values[0] if values else None
    else:
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2 and parts[0] in {"shorts", "embed", "live"}:
            candidate = parts[1]
    if not candidate or not VIDEO_ID_RE.fullmatch(candidate):
        raise AdapterError("INVALID_TARGET", "Could not extract a valid 11-character YouTube video ID.")
    return candidate


def _validate_channel_id(raw: str) -> str:
    stripped = raw.strip()
    if not CHANNEL_ID_RE.fullmatch(stripped):
        raise AdapterError("INVALID_TARGET", "Invalid YouTube channel_id.")
    return stripped


def _parse_channel_feed(
    content: bytes,
    *,
    fallback_channel_id: str,
) -> list[dict[str, Any]]:
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError as exc:
        raise AdapterError("UPSTREAM_UNAVAILABLE", "YouTube returned invalid Atom XML.") from exc

    entries: list[dict[str, Any]] = []
    for entry in root.findall(f"{ATOM}entry"):
        video_id = (entry.findtext(f"{YT}videoId") or "").strip()
        if not video_id:
            raw_id = (entry.findtext(f"{ATOM}id") or "").strip()
            if raw_id.startswith("yt:video:"):
                video_id = raw_id.removeprefix("yt:video:")
        if not video_id or not VIDEO_ID_RE.fullmatch(video_id):
            continue

        group = entry.find(f"{MEDIA}group")
        description = ""
        thumbnail_url: str | None = None
        views: int | None = None
        if group is not None:
            description = group.findtext(f"{MEDIA}description") or ""
            thumb = group.find(f"{MEDIA}thumbnail")
            if thumb is not None:
                thumbnail_url = thumb.attrib.get("url") or None
            community = group.find(f"{MEDIA}community")
            if community is not None:
                stats = community.find(f"{MEDIA}statistics")
                if stats is not None:
                    views = _to_int(stats.attrib.get("views"))

        author_node = entry.find(f"{ATOM}author")
        author = author_node.findtext(f"{ATOM}name") if author_node is not None else None
        channel_id = (entry.findtext(f"{YT}channelId") or fallback_channel_id).strip()

        entries.append(
            {
                "video_id": video_id,
                "channel_id": channel_id,
                "title": entry.findtext(f"{ATOM}title") or "",
                "author": clean_text(author, 200) or None,
                "description": description,
                "published": entry.findtext(f"{ATOM}published"),
                "updated": entry.findtext(f"{ATOM}updated"),
                "thumbnail_url": thumbnail_url,
                "views": views,
            }
        )
    return entries


def _extract_player_response(page_html: str) -> dict[str, Any] | None:
    match = PLAYER_RESPONSE_MARKER_RE.search(page_html)
    if not match:
        return None
    start = page_html.find("{", match.end())
    if start == -1:
        return None
    decoder = json.JSONDecoder()
    try:
        payload, _end = decoder.raw_decode(page_html, start)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _populate_from_player_response(raw: dict[str, Any], player: dict[str, Any]) -> None:
    details = player.get("videoDetails")
    if isinstance(details, dict):
        if details.get("title"):
            raw["title"] = details["title"]
        if details.get("shortDescription"):
            raw["description"] = details["shortDescription"]
        if details.get("author"):
            raw["author"] = details["author"]
        if details.get("channelId"):
            raw["channel_id"] = details["channelId"]
        raw["duration_sec"] = _to_int(details.get("lengthSeconds"))
        raw["views"] = _to_int(details.get("viewCount"))
        thumbnail = details.get("thumbnail")
        if isinstance(thumbnail, dict):
            thumbs = thumbnail.get("thumbnails")
            if isinstance(thumbs, list) and thumbs and isinstance(thumbs[-1], dict):
                raw["thumbnail_url"] = thumbs[-1].get("url")
    micro = player.get("microformat")
    if isinstance(micro, dict):
        renderer = micro.get("playerMicroformatRenderer")
        if isinstance(renderer, dict):
            published = renderer.get("publishDate") or renderer.get("uploadDate")
            if published:
                raw["published"] = published


def _caption_tracks(player: dict[str, Any]) -> list[dict[str, Any]]:
    captions = player.get("captions")
    if not isinstance(captions, dict):
        return []
    renderer = captions.get("playerCaptionsTracklistRenderer")
    if not isinstance(renderer, dict):
        return []
    tracks = renderer.get("captionTracks")
    if not isinstance(tracks, list):
        return []
    return [track for track in tracks if isinstance(track, dict)]


def _select_caption_track(tracks: list[dict[str, Any]]) -> dict[str, Any]:
    def _rank(track: dict[str, Any]) -> tuple[int, int]:
        lang = str(track.get("languageCode") or "").lower()
        is_auto = track.get("kind") == "asr"
        is_zh = lang == "zh" or lang.startswith("zh-")
        is_en = lang == "en" or lang.startswith("en-")
        if not is_auto and is_zh:
            return (0, 0)
        if not is_auto and is_en:
            return (1, 0)
        if is_auto and is_zh:
            return (2, 0)
        if is_auto and is_en:
            return (3, 0)
        if not is_auto:
            return (4, 0)
        return (5, 0)

    return min(tracks, key=_rank)


def _is_allowed_subtitle_url(url: str) -> bool:
    parsed = urlparse(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname in {"www.youtube.com", "youtube.com"}
        and parsed.port is None
    )


def _parse_timedtext(content: bytes) -> list[dict[str, Any]]:
    stripped = content.lstrip()
    if not stripped:
        return []
    if stripped.startswith(b"{"):
        return _parse_timedtext_json3(stripped)
    return _parse_timedtext_xml(stripped)


def _parse_timedtext_json3(content: bytes) -> list[dict[str, Any]]:
    try:
        payload = json.loads(content)
    except json.JSONDecodeError:
        return []
    events = payload.get("events") if isinstance(payload, dict) else None
    if not isinstance(events, list):
        return []
    segments: list[dict[str, Any]] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        segs = event.get("segs")
        if not isinstance(segs, list):
            continue
        text = "".join(str(seg.get("utf8") or "") for seg in segs if isinstance(seg, dict))
        text = re.sub(r"\s+", " ", html.unescape(text)).strip()
        if not text:
            continue
        start_ms = _to_float(event.get("tStartMs")) or 0.0
        dur_ms = max(0.0, _to_float(event.get("dDurationMs")) or 0.0)
        segments.append(
            {
                "start": round(start_ms / 1000.0, 3),
                "duration": round(dur_ms / 1000.0, 3),
                "text": text,
            }
        )
    return segments


def _parse_timedtext_xml(content: bytes) -> list[dict[str, Any]]:
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError:
        return []
    segments: list[dict[str, Any]] = []
    # Classic timedtext format: <transcript><text start="0.0" dur="2.5">...</text></transcript>
    for node in root.findall(".//text"):
        raw_text = "".join(node.itertext())
        text = re.sub(r"\s+", " ", html.unescape(raw_text)).strip()
        if not text:
            continue
        start = _to_float(node.attrib.get("start")) or 0.0
        dur = max(0.0, _to_float(node.attrib.get("dur")) or 0.0)
        segments.append({"start": round(start, 3), "duration": round(dur, 3), "text": text})
    if segments:
        return segments
    # srv3 timedtext format: <timedtext><body><p t="0" d="2500"><s>...</s></p></body></timedtext>
    for node in root.findall(".//p"):
        raw_text = "".join(node.itertext())
        text = re.sub(r"\s+", " ", html.unescape(raw_text)).strip()
        if not text:
            continue
        start_ms = _to_float(node.attrib.get("t")) or 0.0
        dur_ms = max(0.0, _to_float(node.attrib.get("d")) or 0.0)
        segments.append(
            {
                "start": round(start_ms / 1000.0, 3),
                "duration": round(dur_ms / 1000.0, 3),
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
            f"YouTube rate limited request during {context}.",
            retry_after_seconds=_retry_after_seconds(response),
        )
    if status in {401, 403}:
        raise AdapterError("UPSTREAM_FORBIDDEN", f"YouTube denied access during {context}.")
    if status == 404:
        raise AdapterError("NOT_FOUND", f"YouTube resource was not found during {context}.")
    raise AdapterError(
        "UPSTREAM_UNAVAILABLE", f"YouTube returned HTTP {status} during {context}."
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

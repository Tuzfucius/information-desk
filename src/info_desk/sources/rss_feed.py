"""RSS 2.0, Atom 1.0, and Podcast RSS feed adapter."""

from __future__ import annotations

import hashlib
import html
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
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

CONTENT_ENCODED = "{http://purl.org/rss/1.0/modules/content/}encoded"
DC_CREATOR = "{http://purl.org/dc/elements/1.1/}creator"
DC_DATE = "{http://purl.org/dc/elements/1.1/}date"
ITUNES_DURATION = "{http://www.itunes.com/dtds/podcast-1.0.dtd}duration"
ITUNES_AUTHOR = "{http://www.itunes.com/dtds/podcast-1.0.dtd}author"
ITUNES_SUMMARY = "{http://www.itunes.com/dtds/podcast-1.0.dtd}summary"
ITUNES_SUBTITLE = "{http://www.itunes.com/dtds/podcast-1.0.dtd}subtitle"
ATOM_NS = "{http://www.w3.org/2005/Atom}"

FULL_TEXT_LIMIT = 20_000
EXCERPT_LIMIT = 4_000
DESCRIPTION_LIMIT = 800
MAX_EXTRACTED_LINKS = 50

AUDIO_EXTENSIONS = (".mp3", ".m4a", ".wav", ".ogg", ".aac", ".opus", ".flac")
TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "igshid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
        "ref_url",
        "spm",
    }
)
LINK_RE = re.compile(
    r"https?://(?:www\.)?(?:arxiv\.org|github\.com|huggingface\.co)/[^\s<>\]\)\"'{}]+",
    re.IGNORECASE,
)


class _TextAndLinkExtractor(HTMLParser):
    """Strip HTML tags to readable text while collecting anchor href URLs."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript"})
    _BLOCK_TAGS = frozenset(
        {
            "address",
            "article",
            "blockquote",
            "br",
            "div",
            "h1",
            "h2",
            "h3",
            "h4",
            "h5",
            "h6",
            "hr",
            "li",
            "p",
            "pre",
            "section",
            "tr",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []
        self.hrefs: list[str] = []
        self.title: str | None = None
        self._in_title = False
        self._title_parts: list[str] = []
        self.meta: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if lower == "title" and self._skip_depth == 0:
            self._in_title = True
        if lower in self._BLOCK_TAGS and self._skip_depth == 0:
            self._parts.append(" ")
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if lower == "a":
            href = attr_map.get("href", "").strip()
            if href:
                self.hrefs.append(href)
        elif lower == "meta":
            key = (attr_map.get("property") or attr_map.get("name") or "").lower()
            content = attr_map.get("content", "").strip()
            if key and content and key not in self.meta:
                self.meta[key] = content

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if lower == "title" and self._in_title:
            self._in_title = False
            candidate = re.sub(r"\s+", " ", "".join(self._title_parts)).strip()
            if candidate and not self.title:
                self.title = candidate
        if lower in self._BLOCK_TAGS and self._skip_depth == 0:
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self._title_parts.append(data)
        self._parts.append(data)

    def get_text(self) -> str:
        joined = html.unescape("".join(self._parts))
        return re.sub(r"\s+", " ", joined).strip()


class RssFeedAdapter:
    """Adapter for RSS 2.0, Atom 1.0, Substack/blog feeds, and Podcast RSS."""

    capabilities = SourceCapabilities(
        source_types=("rss_entry", "podcast_episode"),
        discovery_mode="poll",
        window_resolution_seconds=None,
        window_filtering="client",
        durable_cursor=False,
        supports_inspect=True,
        request_hosts=(),
        min_request_interval_seconds=0.5,
        watch_interval_hours=6,
        title_priorities={"rss_entry": 50, "podcast_episode": 70},
    )

    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    def normalize(self, raw: dict[str, Any]) -> CandidateSource:
        feed_url = _canonical_url(str(raw["feed_url"])) if raw.get("feed_url") else ""
        feed_title = clean_text(raw.get("feed_title"), 300) or None
        source_name = clean_text(raw.get("source_name"), 200) or None
        raw_link = str(raw.get("url") or raw.get("link") or "").strip()
        canonical_link = _canonical_url(raw_link) if raw_link else ""
        raw_guid = str(raw.get("guid") or raw.get("id") or "").strip()

        if not canonical_link and not raw_guid:
            raise AdapterError("UPSTREAM_UNAVAILABLE", "Feed entry has no URL or identifier.")

        source_uid = _stable_uid(raw_guid, canonical_link, feed_url)
        external_id = raw_guid or canonical_link
        url = canonical_link or (
            _canonical_url(raw_guid) if _looks_like_http_url(raw_guid) else feed_url
        )

        raw_content = str(raw.get("content") or raw.get("description") or raw.get("summary") or "")
        raw_summary = str(raw.get("summary") or raw.get("description") or "")
        full_text, content_hrefs = _extract_html_text_and_hrefs(raw_content)
        if not full_text and raw_summary:
            full_text, summary_hrefs = _extract_html_text_and_hrefs(raw_summary)
            content_hrefs.extend(summary_hrefs)

        description = clean_text(full_text, DESCRIPTION_LIMIT)
        title = clean_text(raw.get("title"), 800) or url or external_id
        published_at = _parse_datetime(raw.get("published_at") or raw.get("published"))
        updated_at = _parse_datetime(raw.get("source_updated_at") or raw.get("updated"))

        audio_url = str(raw.get("audio_url") or "").strip() or None
        audio_type = str(raw.get("audio_type") or "").strip() or None
        duration_sec = _parse_duration_sec(raw.get("duration_sec") or raw.get("duration"))
        author = clean_text(raw.get("author"), 200) or None

        is_podcast = bool(audio_url and _is_audio_enclosure(audio_url, audio_type))
        source_type = "podcast_episode" if is_podcast else "rss_entry"

        metadata: dict[str, Any] = {
            "feed_title": feed_title,
            "full_text": full_text[:FULL_TEXT_LIMIT],
        }
        if feed_url:
            metadata["feed_url"] = feed_url
        if source_name:
            metadata["source_name"] = source_name
        if author:
            metadata["author"] = author
        if raw_guid:
            metadata["guid"] = raw_guid
        if is_podcast:
            metadata["audio_url"] = audio_url
            if audio_type:
                metadata["audio_type"] = audio_type
            metadata["duration_sec"] = duration_sec
            metadata["transcript_status"] = "needs_asr"

        extracted_links = _extract_links(
            raw_content,
            raw_summary,
            full_text,
            *content_hrefs,
            origin="rss_content",
        )

        return CandidateSource(
            source_type=source_type,
            source_uid=source_uid,
            external_id=external_id,
            url=url,
            title=title,
            description=description,
            published_at=published_at,
            source_updated_at=updated_at,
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
            raise AdapterError("INVALID_CURSOR", "RSS feeds do not support cursor pagination.")
        raw_feed_url = str(query.get("feed_url") or "").strip()
        feed_url = _validate_target_url(raw_feed_url)
        source_name = str(query.get("source_name") or "").strip() or None

        response = await bounded_get(
            self.client,
            feed_url,
            headers={
                "Accept": (
                    "application/rss+xml, application/atom+xml, "
                    "application/xml, text/xml;q=0.9"
                )
            },
        )
        _check_http_status(response, "RSS feed fetch")

        feed_title, entries = _parse_feed_xml(
            response.content, feed_url=feed_url, source_name=source_name
        )
        candidates = [self.normalize(entry) for entry in entries]

        warnings: list[str] = []
        if any(record.published_at is None for record in candidates):
            warnings.append("RSS_PUBLISHED_TIME_MISSING")

        window_start, window_end = _as_utc(window[0]), _as_utc(window[1])
        records = [
            record
            for record in candidates
            if record.published_at is None
            or _in_window(record.published_at, window_start, window_end)
        ]

        if not feed_title:
            warnings.append("RSS_FEED_TITLE_MISSING")

        return PageResult(
            records=records,
            next_page_token=None,
            page_complete=True,
            source_response_incomplete=False,
            warnings=warnings,
        )

    async def inspect(self, target: str) -> SourceInspection:
        target_url = _validate_target_url(target)
        response = await bounded_get(
            self.client,
            target_url,
            headers={
                "Accept": (
                    "text/html, application/rss+xml, application/atom+xml, "
                    "application/xml, text/xml;q=0.8"
                )
            },
        )
        _check_http_status(response, "RSS/article inspection")

        content_type = response.headers.get("Content-Type", "").lower()
        body_bytes = response.content
        is_xml = any(
            marker in content_type for marker in ("xml", "rss", "atom")
        ) or body_bytes.lstrip().startswith((b"<?xml", b"<rss", b"<feed"))

        if is_xml:
            try:
                return self._inspect_feed(target_url, body_bytes)
            except AdapterError:
                if "html" not in content_type:
                    raise

        return self._inspect_article(target_url, response.text)

    def _inspect_feed(self, target_url: str, body: bytes) -> SourceInspection:
        feed_title, entries = _parse_feed_xml(body, feed_url=target_url, source_name=None)
        canonical = _canonical_url(target_url)
        normalized_entries = [self.normalize(entry) for entry in entries]

        excerpt_parts: list[str] = []
        links: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for entry in normalized_entries:
            line = f"{entry.title}: {entry.description}" if entry.description else entry.title
            excerpt_parts.append(line)
            for link in entry.extracted_links:
                if link["url"] not in seen_urls and len(links) < MAX_EXTRACTED_LINKS:
                    seen_urls.add(link["url"])
                    links.append(link)

        excerpt = "\n".join(excerpt_parts)[:EXCERPT_LIMIT] or None
        source_uid = _stable_uid("", canonical, canonical)
        source = CandidateSource(
            source_type="rss_entry",
            source_uid=source_uid,
            external_id=canonical,
            url=canonical,
            title=feed_title or canonical,
            description=clean_text(excerpt or "", DESCRIPTION_LIMIT),
            metadata={
                "feed_title": feed_title,
                "feed_url": canonical,
                "entry_count": len(normalized_entries),
                "full_text": (excerpt or "")[:FULL_TEXT_LIMIT],
            },
            extracted_links=links,
        )
        limitations = ["RSS feed inspection summarizes feed entries without fetching article bodies."]
        return SourceInspection(
            source=source,
            checked_at=now_utc(),
            signals=["feed_xml"],
            extracted_links=links,
            content_excerpt=excerpt,
            limitations=limitations,
        )

    def _inspect_article(self, target_url: str, html_body: str) -> SourceInspection:
        parser = _TextAndLinkExtractor()
        parser.feed(html_body)
        parser.close()
        text = parser.get_text()
        canonical = _canonical_url(target_url)
        title = (
            clean_text(
                parser.meta.get("og:title")
                or parser.meta.get("twitter:title")
                or parser.title
                or canonical,
                800,
            )
            or canonical
        )
        raw_desc = parser.meta.get("og:description") or parser.meta.get("description") or text
        description = clean_text(raw_desc, DESCRIPTION_LIMIT)
        published_at = _parse_datetime(
            parser.meta.get("article:published_time")
            or parser.meta.get("pubdate")
            or parser.meta.get("date")
        )
        links = _extract_links(html_body, text, *parser.hrefs, origin="rss_article")
        source_uid = _stable_uid("", canonical, "")
        source = CandidateSource(
            source_type="rss_entry",
            source_uid=source_uid,
            external_id=canonical,
            url=canonical,
            title=title,
            description=description,
            published_at=published_at,
            metadata={
                "full_text": text[:FULL_TEXT_LIMIT],
            },
            extracted_links=links,
        )
        excerpt = text[:EXCERPT_LIMIT] or None
        limitations: list[str] = []
        if not excerpt:
            limitations.append("Article HTML yielded no readable text.")
        return SourceInspection(
            source=source,
            checked_at=now_utc(),
            extracted_links=links,
            content_excerpt=excerpt,
            limitations=limitations,
        )


def _parse_feed_xml(
    content: bytes,
    *,
    feed_url: str,
    source_name: str | None,
) -> tuple[str | None, list[dict[str, Any]]]:
    try:
        root = ElementTree.fromstring(content)
    except ElementTree.ParseError as exc:
        raise AdapterError("UPSTREAM_UNAVAILABLE", "Feed returned invalid XML.") from exc

    root_name = _local_name(root.tag).lower()
    if root_name == "rss":
        channel = _find_child(root, "channel")
        if channel is None:
            raise AdapterError("UPSTREAM_UNAVAILABLE", "RSS feed is missing <channel>.")
        return _parse_rss_channel(channel, feed_url=feed_url, source_name=source_name)
    if root_name == "feed":
        return _parse_atom_feed(root, feed_url=feed_url, source_name=source_name)
    raise AdapterError("UPSTREAM_UNAVAILABLE", f"Unsupported feed root element: <{root_name}>.")


def _parse_rss_channel(
    channel: ElementTree.Element,
    *,
    feed_url: str,
    source_name: str | None,
) -> tuple[str | None, list[dict[str, Any]]]:
    feed_title = clean_text(_child_text(channel, "title"), 300) or None
    entries: list[dict[str, Any]] = []
    for item in _iter_children(channel, "item"):
        audio_url: str | None = None
        audio_type: str | None = None
        for enclosure in _iter_children(item, "enclosure"):
            enc_url = (enclosure.attrib.get("url") or "").strip()
            enc_type = (enclosure.attrib.get("type") or "").strip()
            if enc_url and _is_audio_enclosure(enc_url, enc_type):
                audio_url = enc_url
                audio_type = enc_type or None
                break

        content_encoded = item.findtext(CONTENT_ENCODED) or ""
        description = _child_text(item, "description") or ""
        itunes_summary = item.findtext(ITUNES_SUMMARY) or item.findtext(ITUNES_SUBTITLE) or ""
        content = content_encoded or description or itunes_summary
        author = (
            item.findtext(ITUNES_AUTHOR)
            or item.findtext(DC_CREATOR)
            or _child_text(item, "author")
        )
        duration = item.findtext(ITUNES_DURATION)
        published = _child_text(item, "pubDate") or item.findtext(DC_DATE)

        entries.append(
            {
                "guid": _child_text(item, "guid"),
                "url": _child_text(item, "link"),
                "title": _child_text(item, "title"),
                "description": description or itunes_summary,
                "summary": itunes_summary or description,
                "content": content,
                "published": published,
                "author": author,
                "audio_url": audio_url,
                "audio_type": audio_type,
                "duration": duration,
                "feed_title": feed_title,
                "feed_url": feed_url,
                "source_name": source_name,
            }
        )
    return feed_title, entries


def _parse_atom_feed(
    feed: ElementTree.Element,
    *,
    feed_url: str,
    source_name: str | None,
) -> tuple[str | None, list[dict[str, Any]]]:
    feed_title = clean_text(_child_text(feed, "title"), 300) or None
    feed_author = _atom_author(feed)
    entries: list[dict[str, Any]] = []
    for entry in _iter_children(feed, "entry"):
        alternate_url = ""
        fallback_url = ""
        audio_url: str | None = None
        audio_type: str | None = None
        for link in _iter_children(entry, "link"):
            href = (link.attrib.get("href") or "").strip()
            rel = (link.attrib.get("rel") or "alternate").lower()
            ltype = (link.attrib.get("type") or "").strip()
            if not href:
                continue
            if rel == "enclosure" and _is_audio_enclosure(href, ltype):
                audio_url = href
                audio_type = ltype or None
            elif rel == "alternate" and not alternate_url:
                alternate_url = href
            elif not fallback_url and rel not in {"self", "hub", "replies", "enclosure"}:
                fallback_url = href
        link_url = alternate_url or fallback_url

        content = _child_text(entry, "content") or ""
        summary = _child_text(entry, "summary") or ""
        published = _child_text(entry, "published") or _child_text(entry, "updated")
        updated = _child_text(entry, "updated")
        author = _atom_author(entry) or feed_author
        duration = entry.findtext(ITUNES_DURATION)

        entries.append(
            {
                "id": _child_text(entry, "id"),
                "url": link_url,
                "title": _child_text(entry, "title"),
                "description": summary or content,
                "summary": summary,
                "content": content or summary,
                "published": published,
                "updated": updated,
                "author": author,
                "audio_url": audio_url,
                "audio_type": audio_type,
                "duration": duration,
                "feed_title": feed_title,
                "feed_url": feed_url,
                "source_name": source_name,
            }
        )
    return feed_title, entries


def _atom_author(node: ElementTree.Element) -> str | None:
    author_el = _find_child(node, "author")
    if author_el is None:
        return None
    name = _child_text(author_el, "name")
    return name or (author_el.text or "").strip() or None


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _find_child(node: ElementTree.Element, local: str) -> ElementTree.Element | None:
    for child in node:
        if _local_name(child.tag) == local:
            return child
    return None


def _iter_children(node: ElementTree.Element, local: str) -> list[ElementTree.Element]:
    return [child for child in node if _local_name(child.tag) == local]


def _child_text(node: ElementTree.Element, local: str) -> str:
    child = _find_child(node, local)
    if child is None:
        return ""
    if list(child):
        return "".join(child.itertext()).strip()
    return (child.text or "").strip()


def _validate_target_url(raw: str) -> str:
    url = raw.strip()
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise AdapterError("INVALID_TARGET", "Only valid HTTPS feed and article URLs are supported.")
    return url


def _looks_like_http_url(value: str) -> bool:
    parsed = urlparse(value.strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname)


def _canonical_url(url: str) -> str:
    stripped = url.strip()
    if not stripped:
        return ""
    parsed = urlparse(stripped)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return stripped
    scheme = parsed.scheme.lower()
    host = parsed.hostname.lower()
    port = parsed.port
    netloc = host
    if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    path = parsed.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    filtered_query = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in TRACKING_PARAMS
    ]
    filtered_query.sort()
    query = urlencode(filtered_query, doseq=True)
    return urlunparse((scheme, netloc, path, "", query, ""))


def _stable_uid(guid: str, canonical_link: str, feed_url: str) -> str:
    if guid:
        if _looks_like_http_url(guid):
            seed = _canonical_url(guid)
        else:
            seed = f"{feed_url}#{guid}" if feed_url else f"guid:{guid}"
    else:
        seed = canonical_link
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _is_audio_enclosure(url: str, mime_type: str | None) -> bool:
    if not _looks_like_http_url(url):
        return False
    if mime_type and mime_type.lower().startswith("audio/"):
        return True
    path = urlparse(url).path.lower()
    return path.endswith(AUDIO_EXTENSIONS)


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
    try:
        return max(0, int(float(text)))
    except ValueError:
        return None


def _parse_datetime(value: Any) -> str | None:
    if value is None:
        return None
    iso = utc_iso(value)
    if iso is not None:
        return iso
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _extract_html_text_and_hrefs(raw: str) -> tuple[str, list[str]]:
    if not raw:
        return "", []
    if "<" not in raw and "&" not in raw:
        return re.sub(r"\s+", " ", raw).strip(), []
    parser = _TextAndLinkExtractor()
    parser.feed(raw)
    parser.close()
    return parser.get_text(), parser.hrefs


def _extract_links(*chunks: str, origin: str) -> list[dict[str, Any]]:
    seen: set[str] = set()
    links: list[dict[str, Any]] = []
    for chunk in chunks:
        if not chunk:
            continue
        for match in LINK_RE.findall(chunk):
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
                return links
    return links


def _check_http_status(response: httpx.Response, context: str) -> None:
    status = response.status_code
    if status < 400:
        return
    if status == 429:
        retry_after = _retry_after_seconds(response)
        raise AdapterError(
            "RATE_LIMITED",
            f"Rate limited during {context}.",
            retry_after_seconds=retry_after,
        )
    if status in {401, 403}:
        raise AdapterError("UPSTREAM_FORBIDDEN", f"Access denied during {context}.")
    if status == 404:
        raise AdapterError("NOT_FOUND", f"Requested resource was not found during {context}.")
    raise AdapterError("UPSTREAM_UNAVAILABLE", f"Upstream returned HTTP {status} during {context}.")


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


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _in_window(value: str, start: datetime, end: datetime) -> bool:
    parsed = datetime.fromisoformat(value)
    return start <= _as_utc(parsed) < end

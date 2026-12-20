"""Stage-2 deep-fetch helpers for first-party papers, repositories, and web articles."""

from __future__ import annotations

import base64
import html
import re
from collections.abc import Mapping
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, urlparse
from xml.etree import ElementTree

import httpx

from info_desk.sources.base import bounded_get

ARXIV_ID_RE = re.compile(r"(\d{4}\.\d{4,5})(?:v\d+)?", re.IGNORECASE)
GITHUB_REPO_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")
MAX_DEEP_TEXT_CHARS = 36_000
MAX_README_CHARS = 24_000
MAX_HTML_BYTES = 4_000_000
ATOM_NS = "{http://www.w3.org/2005/Atom}"


class _StructuredHtmlExtractor(HTMLParser):
    """Lightweight stdlib HTML-to-sectioned-text extractor (no third-party deps)."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "nav", "footer", "header", "svg", "aside"})
    _HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4"})
    _BLOCK_TAGS = frozenset({"p", "li", "pre", "blockquote", "section", "article", "tr", "div"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_heading: str | None = None
        self._buf: list[str] = []
        self.blocks: list[str] = []

    def _flush(self) -> None:
        raw = re.sub(r"\s+", " ", "".join(self._buf)).strip()
        self._buf.clear()
        if not raw:
            return
        if self._in_heading:
            level = int(self._in_heading[1])
            self.blocks.append(f"{'#' * level} {raw}")
        elif len(raw) >= 20 or raw.startswith("#"):
            self.blocks.append(raw)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if low in self._HEADING_TAGS:
            self._flush()
            self._in_heading = low
        elif low in self._BLOCK_TAGS:
            self._flush()

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if low in self._HEADING_TAGS:
            self._flush()
            self._in_heading = None
        elif low in self._BLOCK_TAGS:
            self._flush()

    def handle_data(self, data: str) -> None:
        if not self._skip_depth and data:
            self._buf.append(data)

    def finish(self) -> str:
        self._flush()
        return "\n\n".join(self.blocks)


def extract_structured_html_text(raw_html: str, *, max_chars: int = MAX_DEEP_TEXT_CHARS) -> str:
    """Convert HTML into clean Markdown-headed text blocks bounded by max_chars."""
    parser = _StructuredHtmlExtractor()
    parser.feed(raw_html)
    parser.close()
    text = html.unescape(parser.finish()).strip()
    if len(text) > max_chars:
        return text[:max_chars].rstrip() + "\n\n[truncated]"
    return text


def _is_safe_https_url(url: str) -> bool:
    parsed = urlparse(url.strip())
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
    )


def _extract_arxiv_id(source: Mapping[str, Any]) -> str | None:
    for candidate in (source.get("external_id"), source.get("source_uid"), source.get("url")):
        if isinstance(candidate, str):
            match = ARXIV_ID_RE.search(candidate)
            if match:
                return match.group(1)
    return None


def _extract_github_owner_repo(source: Mapping[str, Any]) -> tuple[str, str] | None:
    ext = str(source.get("external_id") or "").strip()
    match = GITHUB_REPO_RE.match(ext)
    if match:
        return match.group(1), match.group(2).removesuffix(".git")
    url = str(source.get("url") or "").strip()
    parsed = urlparse(url)
    if parsed.scheme == "https" and parsed.hostname in {"github.com", "www.github.com"}:
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if len(parts) >= 2:
            return parts[0], parts[1].removesuffix(".git")
    return None


async def fetch_arxiv_deep_text(
    client: httpx.AsyncClient,
    source: Mapping[str, Any],
) -> tuple[str, str, list[str]] | None:
    """Fetch arXiv HTML full text (with full Atom abstract fallback)."""
    arxiv_id = _extract_arxiv_id(source)
    if not arxiv_id:
        return None
    warnings: list[str] = []

    html_url = f"https://arxiv.org/html/{arxiv_id}"
    try:
        resp = await bounded_get(client, html_url, max_bytes=MAX_HTML_BYTES)
        if resp.status_code == 200 and "html" in resp.headers.get("content-type", "text/html").lower():
            extracted = extract_structured_html_text(resp.text, max_chars=MAX_DEEP_TEXT_CHARS)
            if len(extracted) >= 400:
                return extracted, "arxiv_html", warnings
            warnings.append("ARXIV_HTML_TOO_SHORT")
        else:
            warnings.append(f"ARXIV_HTML_HTTP_{resp.status_code}")
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"ARXIV_HTML_FAILED:{type(exc).__name__}")

    # Fallback: fetch full un-truncated Atom abstract + metadata from official arXiv API.
    api_resp = await bounded_get(
        client,
        "https://export.arxiv.org/api/query",
        params={"id_list": arxiv_id, "max_results": 1},
    )
    if api_resp.status_code != 200:
        warnings.append(f"ARXIV_API_HTTP_{api_resp.status_code}")
        return None
    try:
        root = ElementTree.fromstring(api_resp.content)
    except ElementTree.ParseError:
        warnings.append("ARXIV_API_PARSE_ERROR")
        return None
    entry = root.find(f"{ATOM_NS}entry")
    if entry is None:
        return None
    title = re.sub(r"\s+", " ", entry.findtext(f"{ATOM_NS}title", "")).strip()
    summary = re.sub(r"\s+", " ", entry.findtext(f"{ATOM_NS}summary", "")).strip()
    authors = [
        re.sub(r"\s+", " ", node.findtext(f"{ATOM_NS}name", "")).strip()
        for node in entry.findall(f"{ATOM_NS}author")
    ]
    if not summary:
        return None
    blocks = [f"# {title or arxiv_id}"]
    if authors:
        blocks.append(f"Authors: {', '.join(authors[:15])}")
    blocks.append("## Abstract\n\n" + summary)
    return "\n\n".join(blocks), "arxiv_full_abstract", warnings


async def fetch_github_deep_text(
    client: httpx.AsyncClient,
    source: Mapping[str, Any],
    *,
    github_token: str | None = None,
) -> tuple[str, str, list[str]] | None:
    """Fetch full README, root directory tree, and latest release for a GitHub repo."""
    owner_repo = _extract_github_owner_repo(source)
    if owner_repo is None:
        return None
    owner, repo = owner_repo
    repo_path = f"{quote(owner, safe='')}/{quote(repo, safe='')}"
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    warnings: list[str] = []
    sections: list[str] = [f"# {owner}/{repo}"]
    desc = str(source.get("description") or "").strip()
    if desc:
        sections.append(desc)

    meta = source.get("metadata") if isinstance(source.get("metadata"), Mapping) else {}
    ref = str(meta.get("default_branch") or "HEAD")

    # 1. Root directory tree
    readme_entry: dict[str, Any] | None = None
    try:
        contents_resp = await bounded_get(
            client,
            f"https://api.github.com/repos/{repo_path}/contents",
            headers=headers,
            params={"ref": ref},
            max_bytes=MAX_HTML_BYTES,
        )
        if contents_resp.status_code == 200:
            payload = contents_resp.json()
            if isinstance(payload, list):
                tree_lines = [
                    f"- {entry.get('name')} ({entry.get('type', 'file')})"
                    for entry in payload[:80]
                    if isinstance(entry, dict) and entry.get("name")
                ]
                if tree_lines:
                    sections.append("## Root Directory\n\n" + "\n".join(tree_lines))
                readme_entry = next(
                    (
                        entry
                        for entry in payload
                        if isinstance(entry, dict)
                        and str(entry.get("name", "")).lower().startswith("readme")
                    ),
                    None,
                )
        else:
            warnings.append(f"GITHUB_CONTENTS_HTTP_{contents_resp.status_code}")
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"GITHUB_CONTENTS_FAILED:{type(exc).__name__}")

    # 2. Full README (up to MAX_README_CHARS)
    readme_text = ""
    readme_endpoint = (
        f"https://api.github.com/repos/{repo_path}/contents/{quote(str(readme_entry.get('path') or 'README.md'), safe='/')}"
        if readme_entry
        else f"https://api.github.com/repos/{repo_path}/readme"
    )
    try:
        readme_resp = await bounded_get(
            client, readme_endpoint, headers=headers, max_bytes=MAX_HTML_BYTES
        )
        if readme_resp.status_code == 200:
            rpayload = readme_resp.json()
            if isinstance(rpayload, dict) and rpayload.get("encoding") == "base64" and rpayload.get("content"):
                decoded = base64.b64decode(rpayload["content"], validate=False).decode(
                    "utf-8", errors="replace"
                ).strip()
                if len(decoded) > MAX_README_CHARS:
                    decoded = decoded[:MAX_README_CHARS].rstrip() + "\n\n[truncated]"
                    warnings.append("README_TRUNCATED")
                readme_text = decoded
        else:
            warnings.append(f"GITHUB_README_HTTP_{readme_resp.status_code}")
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"GITHUB_README_FAILED:{type(exc).__name__}")

    # 3. Latest release notes (best effort)
    try:
        rel_resp = await bounded_get(
            client,
            f"https://api.github.com/repos/{repo_path}/releases/latest",
            headers=headers,
            max_bytes=1_000_000,
        )
        if rel_resp.status_code == 200:
            rel = rel_resp.json()
            if isinstance(rel, dict):
                tag = str(rel.get("tag_name") or "").strip()
                rname = str(rel.get("name") or "").strip()
                rbody = str(rel.get("body") or "").strip()[:3000]
                if tag or rbody:
                    sections.append(f"## Latest Release ({tag or rname})\n\n{rbody}")
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"GITHUB_RELEASE_FAILED:{type(exc).__name__}")

    if readme_text:
        sections.append("## README\n\n" + readme_text)

    if len(sections) <= 1 and not readme_text:
        return None
    return "\n\n".join(sections), "github_deep_fetch", warnings


async def fetch_article_deep_text(
    client: httpx.AsyncClient,
    source: Mapping[str, Any],
) -> tuple[str, str, list[str]] | None:
    """Fetch readable HTML article text for an RSS or official blog source."""
    url = str(source.get("url") or "").strip()
    if not _is_safe_https_url(url):
        return None
    warnings: list[str] = []
    resp = await bounded_get(client, url, max_bytes=MAX_HTML_BYTES)
    if resp.status_code != 200:
        warnings.append(f"ARTICLE_HTTP_{resp.status_code}")
        return None
    ctype = resp.headers.get("content-type", "text/html").lower()
    if "html" not in ctype and "text/plain" not in ctype:
        warnings.append("ARTICLE_UNSUPPORTED_CONTENT_TYPE")
        return None
    text = (
        extract_structured_html_text(resp.text, max_chars=MAX_DEEP_TEXT_CHARS)
        if "html" in ctype
        else resp.text.strip()[:MAX_DEEP_TEXT_CHARS]
    )
    if len(text) < 200:
        warnings.append("ARTICLE_TEXT_TOO_SHORT")
        return None
    return text, "web_article_html", warnings

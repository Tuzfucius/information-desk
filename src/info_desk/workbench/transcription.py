"""Pluggable media enrichment, subtitle passthrough, ASR, and OCR pipelines."""

from __future__ import annotations

import asyncio
import inspect
import re
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from info_desk.workbench.artifacts import (
    ArtifactFormat,
    ArtifactOutline,
    ArtifactRepository,
    ArtifactType,
    EnrichmentStage,
    TranscriptSegment,
    build_artifact_outline,
)

TrustLevel = Literal["first_party", "untrusted_external"]
AsrEngine = Literal["faster_whisper", "funasr"]


class EnrichmentError(RuntimeError):
    """Structured error raised by transcription/OCR enrichment backends."""

    def __init__(self, code: str, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class EnrichmentResult(BaseModel):
    """Normalized artifact produced by an enrichment backend."""

    artifact_type: ArtifactType
    format: ArtifactFormat
    content_text: str
    segments: list[TranscriptSegment] = Field(default_factory=list)
    outline: ArtifactOutline | None = None
    generator: str
    language: str | None = None
    warnings: list[str] = Field(default_factory=list)
    trust: TrustLevel = "untrusted_external"


def _normalize_segments(
    raw_segments: Sequence[TranscriptSegment | Mapping[str, Any]],
) -> list[TranscriptSegment]:
    segments: list[TranscriptSegment] = []
    for item in raw_segments:
        if isinstance(item, TranscriptSegment):
            seg = item
        elif isinstance(item, Mapping):
            text = str(item.get("text", "")).strip()
            if not text:
                continue
            start = max(0.0, float(item.get("start", 0.0)))
            if "duration" in item and item["duration"] is not None:
                duration = max(0.0, float(item["duration"]))
            elif "end" in item and item["end"] is not None:
                duration = max(0.0, float(item["end"]) - start)
            else:
                duration = 0.0
            speaker_raw = item.get("speaker")
            speaker = str(speaker_raw).strip() if speaker_raw else None
            seg = TranscriptSegment(start=start, duration=duration, text=text, speaker=speaker)
        else:
            continue
        cleaned = re.sub(r"\s+", " ", seg.text).strip()
        if cleaned:
            segments.append(
                TranscriptSegment(
                    start=seg.start,
                    duration=seg.duration,
                    text=cleaned,
                    speaker=seg.speaker,
                )
            )
    segments.sort(key=lambda s: (s.start, s.end))
    return segments


def _validate_http_url(url: str) -> str:
    stripped = url.strip()
    parsed = urlparse(stripped)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise EnrichmentError("INVALID_MEDIA_URL", "Media URL must use http or https with a host.")
    return stripped


class SubtitlePassThroughBackend:
    """L1 zero-compute converter turning adapter-fetched subtitles into artifacts."""

    def extract(
        self,
        metadata: Mapping[str, Any],
        *,
        title: str = "",
        language: str | None = None,
    ) -> EnrichmentResult | None:
        raw_segments = metadata.get("transcript_segments")
        if not isinstance(raw_segments, Sequence) or isinstance(raw_segments, (str, bytes)):
            return None
        segments = _normalize_segments(raw_segments)
        if not segments:
            return None
        content_text = "\n".join(
            f"{seg.speaker}: {seg.text}" if seg.speaker else seg.text for seg in segments
        )
        outline = build_artifact_outline(segments, title=title)
        detected_lang = language or (
            str(metadata["transcript_language"]).strip()
            if metadata.get("transcript_language")
            else None
        )
        return EnrichmentResult(
            artifact_type="transcript",
            format="json_segments",
            content_text=content_text,
            segments=segments,
            outline=outline,
            generator="subtitle_passthrough",
            language=detected_lang,
            warnings=[],
            trust="untrusted_external",
        )


AudioFetcher = Callable[[str, Path], Path]
LocalTranscriber = Callable[
    [Path, str | None], Sequence[TranscriptSegment | Mapping[str, Any]]
]


class LocalAsrBackend:
    """L2 local ASR backend with lazy yt-dlp + faster-whisper/funasr imports."""

    def __init__(
        self,
        *,
        engine: AsrEngine = "faster_whisper",
        model_size: str = "small",
        language: str | None = None,
        audio_fetcher: AudioFetcher | None = None,
        transcriber: LocalTranscriber | None = None,
    ):
        if engine not in {"faster_whisper", "funasr"}:
            raise ValueError(f"Unsupported ASR engine: {engine}")
        self.engine = engine
        self.model_size = model_size
        self.language = language
        self._audio_fetcher = audio_fetcher
        self._transcriber = transcriber

    def _default_audio_fetcher(self, url: str, work_dir: Path) -> Path:
        safe_url = _validate_http_url(url)
        try:
            import yt_dlp  # type: ignore[import-not-found]
        except ImportError as exc:
            raise EnrichmentError(
                "ASR_DEPENDENCY_MISSING",
                "Optional dependency 'yt-dlp' is not installed for audio fetching.",
            ) from exc

        output_template = str(work_dir / "audio.%(ext)s")
        options = {
            "format": "bestaudio/best",
            "outtmpl": output_template,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
        }
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(safe_url, download=True)
            filename = ydl.prepare_filename(info)
        audio_path = Path(filename)
        if not audio_path.exists():
            matches = list(work_dir.glob("audio.*"))
            if not matches:
                raise EnrichmentError(
                    "ASR_AUDIO_FETCH_FAILED",
                    "Audio fetcher did not produce an audio file.",
                    retryable=True,
                )
            audio_path = matches[0]
        return audio_path

    def _default_transcriber(
        self, audio_path: Path, language: str | None
    ) -> list[TranscriptSegment]:
        if self.engine == "faster_whisper":
            try:
                from faster_whisper import WhisperModel  # type: ignore[import-not-found]
            except ImportError as exc:
                raise EnrichmentError(
                    "ASR_DEPENDENCY_MISSING",
                    "Optional dependency 'faster-whisper' is not installed.",
                ) from exc
            model = WhisperModel(self.model_size)
            raw_segments, _info = model.transcribe(str(audio_path), language=language)
            return [
                TranscriptSegment(
                    start=max(0.0, float(seg.start)),
                    duration=max(0.0, float(seg.end) - float(seg.start)),
                    text=str(seg.text).strip(),
                )
                for seg in raw_segments
                if str(seg.text).strip()
            ]

        try:
            from funasr import AutoModel  # type: ignore[import-not-found]
        except ImportError as exc:
            raise EnrichmentError(
                "ASR_DEPENDENCY_MISSING",
                "Optional dependency 'funasr' is not installed.",
            ) from exc
        model_id = self.model_size if self.model_size != "small" else "iic/SenseVoiceSmall"
        model = AutoModel(model=model_id)
        output = model.generate(input=str(audio_path), language=language or "auto")
        texts: list[TranscriptSegment] = []
        cursor = 0.0
        for entry in output or []:
            text = str(entry.get("text", "")).strip()
            if not text:
                continue
            texts.append(TranscriptSegment(start=cursor, duration=0.0, text=text))
            cursor += 1.0
        return texts

    def transcribe_file(
        self,
        audio_path: Path | str,
        *,
        title: str = "",
        language: str | None = None,
    ) -> EnrichmentResult:
        path = Path(audio_path)
        lang = language or self.language
        runner = self._transcriber or self._default_transcriber
        raw_segments = runner(path, lang)
        segments = _normalize_segments(raw_segments)
        warnings: list[str] = []
        if not segments:
            warnings.append("ASR produced no speech segments.")
        content_text = "\n".join(
            f"{seg.speaker}: {seg.text}" if seg.speaker else seg.text for seg in segments
        )
        outline = build_artifact_outline(segments, title=title)
        return EnrichmentResult(
            artifact_type="transcript",
            format="json_segments",
            content_text=content_text,
            segments=segments,
            outline=outline,
            generator=f"local_asr:{self.engine}",
            language=lang,
            warnings=warnings,
            trust="untrusted_external",
        )

    def transcribe_url(
        self,
        url: str,
        *,
        title: str = "",
        language: str | None = None,
    ) -> EnrichmentResult:
        safe_url = _validate_http_url(url)
        fetcher = self._audio_fetcher or self._default_audio_fetcher
        with tempfile.TemporaryDirectory(prefix="info_desk_asr_") as tmp:
            audio_path = fetcher(safe_url, Path(tmp))
            return self.transcribe_file(audio_path, title=title, language=language)


def _transcription_endpoint(base_url: str) -> str:
    stripped = base_url.strip().rstrip("/")
    parsed = urlparse(stripped)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise EnrichmentError(
            "ASR_CONFIG_INVALID",
            "ASR base_url must use http or https with a valid host.",
        )
    if stripped.endswith("/audio/transcriptions"):
        return stripped
    if stripped.endswith("/v1"):
        return f"{stripped}/audio/transcriptions"
    return f"{stripped}/v1/audio/transcriptions"


class OpenAICompatibleAsrBackend:
    """L2 cloud fallback posting audio bytes to /v1/audio/transcriptions."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        model: str = "whisper-1",
        timeout_sec: float = 60.0,
        client: httpx.AsyncClient | None = None,
    ):
        self._api_key = api_key.strip()
        self.base_url = base_url
        self.model = model
        self.timeout_sec = timeout_sec
        self._client = client

    async def transcribe_bytes(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "audio.mp3",
        content_type: str = "audio/mpeg",
        title: str = "",
        language: str | None = None,
    ) -> EnrichmentResult:
        if not self._api_key:
            raise EnrichmentError(
                "ASR_CONFIG_MISSING",
                "API key is required for OpenAI-compatible ASR transcription.",
            )
        if not audio_bytes:
            raise EnrichmentError("ASR_EMPTY_AUDIO", "Audio payload is empty.")

        endpoint = _transcription_endpoint(self.base_url)
        data: dict[str, str] = {"model": self.model, "response_format": "verbose_json"}
        if language:
            data["language"] = language
        files = {"file": (filename, audio_bytes, content_type)}
        headers = {"Authorization": f"Bearer {self._api_key}"}

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self.timeout_sec)
        try:
            response = await client.post(endpoint, headers=headers, data=data, files=files)
        except httpx.TimeoutException as exc:
            raise EnrichmentError(
                "ASR_TIMEOUT",
                "OpenAI-compatible ASR request timed out.",
                retryable=True,
            ) from exc
        except httpx.NetworkError as exc:
            raise EnrichmentError(
                "ASR_NETWORK_ERROR",
                "OpenAI-compatible ASR request failed due to a network error.",
                retryable=True,
            ) from exc
        finally:
            if owns_client:
                await client.aclose()

        if response.status_code >= 400:
            retryable = response.status_code in {429, 500, 502, 503, 504}
            raise EnrichmentError(
                "ASR_HTTP_ERROR",
                f"ASR endpoint returned HTTP {response.status_code}.",
                retryable=retryable,
            )

        warnings: list[str] = []
        segments: list[TranscriptSegment] = []
        detected_lang = language
        content_text = ""

        ctype = response.headers.get("content-type", "").lower()
        if "json" in ctype or response.text.lstrip().startswith("{"):
            try:
                payload = response.json()
            except ValueError as exc:
                raise EnrichmentError(
                    "ASR_INVALID_RESPONSE",
                    "ASR endpoint returned malformed JSON.",
                ) from exc
            detected_lang = payload.get("language") or language
            raw_segments = payload.get("segments")
            if isinstance(raw_segments, list) and raw_segments:
                segments = _normalize_segments(raw_segments)
            full_text = str(payload.get("text", "")).strip()
            if segments:
                content_text = "\n".join(seg.text for seg in segments)
            elif full_text:
                content_text = full_text
                segments = [TranscriptSegment(start=0.0, duration=0.0, text=full_text)]
            else:
                warnings.append("ASR response JSON contained no text or segments.")
        else:
            content_text = response.text.strip()
            if content_text:
                segments = [TranscriptSegment(start=0.0, duration=0.0, text=content_text)]

        outline = build_artifact_outline(segments, title=title)
        return EnrichmentResult(
            artifact_type="transcript",
            format="json_segments",
            content_text=content_text,
            segments=segments,
            outline=outline,
            generator=f"openai_compatible_asr:{self.model}",
            language=detected_lang,
            warnings=warnings,
            trust="untrusted_external",
        )


OcrRunner = Callable[[str | Path | bytes], Sequence[str] | str]


class XiaohongshuNoteNormalizer:
    """Combines XHS note body, multi-image OCR, and top comments into Markdown."""

    def __init__(self, *, ocr_runner: OcrRunner | None = None):
        self._ocr_runner = ocr_runner
        self._rapid_ocr_instance: Any = None

    def _default_ocr_runner(self, image: str | Path | bytes) -> list[str]:
        if self._rapid_ocr_instance is None:
            try:
                from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]
            except ImportError as exc:
                raise EnrichmentError(
                    "OCR_DEPENDENCY_MISSING",
                    "Optional dependency 'rapidocr-onnxruntime' is not installed.",
                ) from exc
            self._rapid_ocr_instance = RapidOCR()
        result, _elapsed = self._rapid_ocr_instance(image)
        lines: list[str] = []
        for entry in result or []:
            if isinstance(entry, (list, tuple)) and len(entry) >= 2:
                text = str(entry[1]).strip()
                if text:
                    lines.append(text)
        return lines

    def normalize_note(
        self,
        note: Mapping[str, Any],
        *,
        image_sources: Sequence[str | Path | bytes] = (),
        max_comments: int = 10,
        skip_ocr_if_missing: bool = True,
    ) -> EnrichmentResult:
        title = str(note.get("title", "")).strip() or "Untitled Xiaohongshu Note"
        author = str(note.get("author", "")).strip()
        raw_url = str(note.get("url", "")).strip()
        parsed_url = urlparse(raw_url)
        safe_url = raw_url if parsed_url.scheme in {"http", "https"} and parsed_url.netloc else ""
        body = str(note.get("body") or note.get("desc") or note.get("content") or "").strip()
        comments_raw = note.get("comments", [])

        warnings: list[str] = []
        ocr_blocks: list[tuple[int, str]] = []
        runner = self._ocr_runner or self._default_ocr_runner

        for idx, image in enumerate(image_sources, start=1):
            try:
                ocr_out = runner(image)
            except EnrichmentError as exc:
                if exc.code == "OCR_DEPENDENCY_MISSING" and skip_ocr_if_missing:
                    warnings.append(str(exc))
                    break
                raise
            if isinstance(ocr_out, str):
                text = ocr_out.strip()
            else:
                text = "\n".join(str(line).strip() for line in ocr_out if str(line).strip())
            if text:
                ocr_blocks.append((idx, text))

        lines = [
            "<!-- trust: untrusted_external -->",
            f"# {title}",
            "",
        ]
        if author:
            lines.append(f"- Author: {author}")
        if safe_url:
            lines.append(f"- Source URL: {safe_url}")
        lines.append("- Trust Level: untrusted_external")
        lines.append("")

        if body:
            lines.extend(["## Note Body", "", body, ""])

        if ocr_blocks:
            lines.extend(["## Image OCR", ""])
            for idx, text in ocr_blocks:
                lines.extend([f"### Image {idx}", "", text, ""])

        comments: list[str] = []
        if isinstance(comments_raw, Sequence) and not isinstance(comments_raw, (str, bytes)):
            for entry in comments_raw[: max(0, max_comments)]:
                if isinstance(entry, Mapping):
                    c_author = str(entry.get("author", "")).strip()
                    c_text = str(entry.get("text") or entry.get("content") or "").strip()
                    if c_text:
                        prefix = f"**{c_author}**: " if c_author else ""
                        comments.append(f"- {prefix}{c_text}")
                else:
                    c_text = str(entry).strip()
                    if c_text:
                        comments.append(f"- {c_text}")
        if comments:
            lines.extend(["## Top Comments", "", *comments, ""])

        markdown = "\n".join(lines).strip() + "\n"
        artifact_type: ArtifactType = "ocr" if ocr_blocks else "full_text"
        return EnrichmentResult(
            artifact_type=artifact_type,
            format="markdown",
            content_text=markdown,
            segments=[],
            outline=None,
            generator="xhs_normalizer",
            language=str(note.get("language") or "zh"),
            warnings=warnings,
            trust="untrusted_external",
        )


JobHandler = Callable[[dict[str, Any]], Awaitable[EnrichmentResult | None] | EnrichmentResult | None]


class MediaEnrichmentWorker:
    """Bounded batch runner for enrichment_jobs with time budgets and timeouts."""

    def __init__(
        self,
        repository: ArtifactRepository,
        handler: JobHandler,
        *,
        time_budget_sec: float = 30.0,
        per_item_timeout_sec: float = 10.0,
        max_jobs: int = 10,
        max_attempts: int = 5,
        stages: Sequence[EnrichmentStage] | None = None,
    ):
        self.repository = repository
        self.handler = handler
        self.time_budget_sec = max(0.01, float(time_budget_sec))
        self.per_item_timeout_sec = max(0.01, float(per_item_timeout_sec))
        self.max_jobs = max(1, int(max_jobs))
        self.max_attempts = max(1, int(max_attempts))
        self.stages = tuple(stages) if stages else None

    async def run_batch(self, *, now: str | None = None) -> dict[str, Any]:
        started = time.monotonic()
        deadline = started + self.time_budget_sec
        claimed = self.repository.claim_jobs(
            limit=self.max_jobs,
            stages=self.stages,
            now=now,
        )
        done = 0
        skipped = 0
        failed = 0
        budget_exhausted = False
        results: list[dict[str, Any]] = []

        for job in claimed:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                budget_exhausted = True
                self.repository.fail_job(
                    int(job["id"]),
                    error_code="BATCH_BUDGET_EXHAUSTED",
                    error_message="Batch time budget exhausted before processing job.",
                    max_attempts=self.max_attempts,
                    base_backoff_sec=0.0,
                    retryable=True,
                    now=now,
                )
                failed += 1
                results.append({"job_id": job["id"], "status": "deferred"})
                continue

            item_timeout = min(self.per_item_timeout_sec, remaining)
            try:
                maybe_awaitable = self.handler(job)
                if inspect.isawaitable(maybe_awaitable):
                    outcome = await asyncio.wait_for(maybe_awaitable, timeout=item_timeout)
                else:
                    outcome = maybe_awaitable
            except TimeoutError:
                self.repository.fail_job(
                    int(job["id"]),
                    error_code="ENRICHMENT_TIMEOUT",
                    error_message=f"Job exceeded timeout of {item_timeout:.2f}s.",
                    max_attempts=self.max_attempts,
                    retryable=True,
                    now=now,
                )
                failed += 1
                results.append({"job_id": job["id"], "status": "failed", "code": "TIMEOUT"})
                continue
            except EnrichmentError as exc:
                self.repository.fail_job(
                    int(job["id"]),
                    error_code=exc.code,
                    error_message=str(exc),
                    max_attempts=self.max_attempts,
                    retryable=exc.retryable,
                    now=now,
                )
                failed += 1
                results.append({"job_id": job["id"], "status": "failed", "code": exc.code})
                continue
            except Exception as exc:  # noqa: BLE001
                self.repository.fail_job(
                    int(job["id"]),
                    error_code="ENRICHMENT_ERROR",
                    error_message=f"{type(exc).__name__}: {exc}",
                    max_attempts=self.max_attempts,
                    retryable=True,
                    now=now,
                )
                failed += 1
                results.append({"job_id": job["id"], "status": "failed", "code": "ERROR"})
                continue

            if outcome is None:
                self.repository.complete_job(int(job["id"]), skipped=True, now=now)
                skipped += 1
                results.append({"job_id": job["id"], "status": "skipped"})
                continue

            self.repository.upsert_artifact(
                source_id=int(job["source_id"]),
                artifact_type=outcome.artifact_type,
                format=outcome.format,
                content_text=outcome.content_text,
                language=outcome.language,
                outline=outcome.outline,
                generator=outcome.generator,
                timestamp=now,
            )
            self.repository.complete_job(int(job["id"]), skipped=False, now=now)
            done += 1
            results.append({
                "job_id": job["id"],
                "status": "done",
                "artifact_type": outcome.artifact_type,
                "warnings": list(outcome.warnings),
            })

        return {
            "claimed": len(claimed),
            "done": done,
            "skipped": skipped,
            "failed": failed,
            "budget_exhausted": budget_exhausted,
            "results": results,
        }

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from pathlib import Path

import httpx
import pytest

from info_desk.workbench.artifacts import ArtifactRepository, TranscriptSegment
from info_desk.workbench.transcription import (
    EnrichmentError,
    EnrichmentResult,
    LocalAsrBackend,
    MediaEnrichmentWorker,
    OpenAICompatibleAsrBackend,
    SubtitlePassThroughBackend,
    XiaohongshuNoteNormalizer,
)


def test_subtitle_passthrough_backend() -> None:
    backend = SubtitlePassThroughBackend()
    assert backend.extract({}) is None
    assert backend.extract({"transcript_segments": []}) is None

    result = backend.extract(
        {
            "transcript_language": "zh",
            "transcript_segments": [
                {"start": 0.0, "duration": 4.0, "text": "欢迎来到机器人周报", "speaker": "主播"},
                {"start": 4.0, "end": 9.0, "text": "今天介绍最新的VLA工作"},
            ],
        },
        title="Weekly Robotics",
    )
    assert result is not None
    assert result.artifact_type == "transcript"
    assert result.format == "json_segments"
    assert result.generator == "subtitle_passthrough"
    assert result.language == "zh"
    assert len(result.segments) == 2
    assert result.outline is not None
    assert result.outline.speakers == ["主播"]

    adapter_style = backend.extract(
        {
            "subtitle_language": "zh-CN",
            "transcript_segments": [
                {"start": 0.0, "duration": 2.0, "text": "字幕语言字段测试"},
            ],
        },
    )
    assert adapter_style is not None
    assert adapter_style.language == "zh-CN"

    override = backend.extract(
        {
            "subtitle_language": "zh-CN",
            "transcript_language": "en",
            "transcript_segments": [
                {"start": 0.0, "duration": 2.0, "text": "explicit override"},
            ],
        },
        language="ja",
    )
    assert override is not None
    assert override.language == "ja"


def test_local_asr_backend_injected_and_temp_cleanup() -> None:
    created_dirs: list[Path] = []

    def fake_fetcher(url: str, work_dir: Path) -> Path:
        created_dirs.append(work_dir)
        audio = work_dir / "audio.mp3"
        audio.write_bytes(b"fake-audio")
        return audio

    def fake_transcriber(audio_path: Path, language: str | None) -> list[TranscriptSegment]:
        assert audio_path.exists()
        assert language == "en"
        return [TranscriptSegment(start=0.0, duration=3.5, text="Hello from local ASR.")]

    backend = LocalAsrBackend(
        engine="faster_whisper",
        language="en",
        audio_fetcher=fake_fetcher,
        transcriber=fake_transcriber,
    )
    result = backend.transcribe_url("https://www.youtube.com/watch?v=test123", title="Test")
    assert result.generator == "local_asr:faster_whisper"
    assert result.content_text == "Hello from local ASR."
    assert len(created_dirs) == 1
    assert not created_dirs[0].exists()

    with pytest.raises(EnrichmentError) as exc_info:
        backend.transcribe_url("file:///etc/passwd")
    assert exc_info.value.code == "INVALID_MEDIA_URL"


def test_local_asr_missing_optional_deps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setitem(sys.modules, "yt_dlp", None)
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    monkeypatch.setitem(sys.modules, "funasr", None)

    whisper_backend = LocalAsrBackend(engine="faster_whisper")
    with pytest.raises(EnrichmentError) as yt_exc:
        whisper_backend.transcribe_url("https://example.org/video")
    assert yt_exc.value.code == "ASR_DEPENDENCY_MISSING"

    audio = tmp_path / "sample.wav"
    audio.write_bytes(b"RIFF")
    with pytest.raises(EnrichmentError) as fw_exc:
        whisper_backend.transcribe_file(audio)
    assert fw_exc.value.code == "ASR_DEPENDENCY_MISSING"

    funasr_backend = LocalAsrBackend(engine="funasr")
    with pytest.raises(EnrichmentError) as fa_exc:
        funasr_backend.transcribe_file(audio)
    assert fa_exc.value.code == "ASR_DEPENDENCY_MISSING"


async def test_openai_compatible_asr_backend_success_and_errors() -> None:
    captured_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_urls.append(str(request.url))
        assert request.headers.get("authorization") == "Bearer secret-key-123"
        return httpx.Response(
            200,
            json={
                "language": "en",
                "text": "Segment one. Segment two.",
                "segments": [
                    {"start": 0.0, "end": 2.5, "text": "Segment one."},
                    {"start": 2.5, "end": 5.0, "text": "Segment two."},
                ],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        backend = OpenAICompatibleAsrBackend(
            api_key="secret-key-123",
            base_url="https://api.example.com",
            model="whisper-test",
            client=client,
        )
        res = await backend.transcribe_bytes(b"audio-bytes", title="Cloud ASR")
        assert captured_urls == ["https://api.example.com/v1/audio/transcriptions"]
        assert res.generator == "openai_compatible_asr:whisper-test"
        assert len(res.segments) == 2

        missing_key = OpenAICompatibleAsrBackend(api_key="", client=client)
        with pytest.raises(EnrichmentError) as cfg_exc:
            await missing_key.transcribe_bytes(b"abc")
        assert cfg_exc.value.code == "ASR_CONFIG_MISSING"

        with pytest.raises(EnrichmentError) as empty_exc:
            await backend.transcribe_bytes(b"")
        assert empty_exc.value.code == "ASR_EMPTY_AUDIO"

    def err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text=json.dumps({"error": "rate limited"}))

    async with httpx.AsyncClient(transport=httpx.MockTransport(err_handler)) as err_client:
        err_backend = OpenAICompatibleAsrBackend(
            api_key="super-secret-token",
            base_url="https://api.example.com/v1",
            client=err_client,
        )
        with pytest.raises(EnrichmentError) as http_exc:
            await err_backend.transcribe_bytes(b"abc")
        assert http_exc.value.code == "ASR_HTTP_ERROR"
        assert http_exc.value.retryable is True
        assert "super-secret-token" not in str(http_exc.value)


def test_xiaohongshu_note_normalizer_ocr_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    normalizer = XiaohongshuNoteNormalizer(
        ocr_runner=lambda img: [f"OCR line from {img}"]
    )
    result = normalizer.normalize_note(
        {
            "title": "具身智能实测笔记",
            "author": "LabNote",
            "url": "javascript:alert(1)",
            "body": "今天测了一个新的抓取模型。",
            "comments": [{"author": "u1", "text": "复现成本低吗？"}, "不错"],
        },
        image_sources=["slide1.png", "slide2.png"],
    )
    assert result.artifact_type == "ocr"
    assert result.format == "markdown"
    assert result.trust == "untrusted_external"
    assert "untrusted_external" in result.content_text
    assert "OCR line from slide1.png" in result.content_text
    assert "javascript:" not in result.content_text
    assert "**u1**: 复现成本低吗？" in result.content_text

    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", None)
    no_ocr = XiaohongshuNoteNormalizer()
    graceful = no_ocr.normalize_note(
        {"title": "No OCR", "body": "Only text"},
        image_sources=["a.png"],
        skip_ocr_if_missing=True,
    )
    assert graceful.artifact_type == "full_text"
    assert len(graceful.warnings) == 1

    with pytest.raises(EnrichmentError) as exc_info:
        no_ocr.normalize_note(
            {"title": "No OCR", "body": "Only text"},
            image_sources=["a.png"],
            skip_ocr_if_missing=False,
        )
    assert exc_info.value.code == "OCR_DEPENDENCY_MISSING"


async def test_media_enrichment_worker_handles_all_outcomes() -> None:
    conn = sqlite3.connect(":memory:")
    repo = ArtifactRepository(conn)

    j_ok = repo.enqueue_job(1, "subtitle", priority=1)
    j_skip = repo.enqueue_job(2, "subtitle", priority=2)
    j_err = repo.enqueue_job(3, "asr", priority=3)
    j_timeout = repo.enqueue_job(4, "asr", priority=4)

    async def handler(job: dict[str, object]) -> EnrichmentResult | None:
        sid = job["source_id"]
        if sid == 1:
            return EnrichmentResult(
                artifact_type="transcript",
                format="text",
                content_text="Saved transcript.",
                generator="test",
            )
        if sid == 2:
            return None
        if sid == 3:
            raise EnrichmentError("ASR_CONFIG_MISSING", "no key", retryable=False)
        await asyncio.sleep(0.5)
        return None

    worker = MediaEnrichmentWorker(
        repo,
        handler,
        time_budget_sec=5.0,
        per_item_timeout_sec=0.05,
        max_jobs=10,
    )
    summary = await worker.run_batch(now="2026-01-01T00:00:00Z")
    assert summary["claimed"] == 4
    assert summary["done"] == 1
    assert summary["skipped"] == 1
    assert summary["failed"] == 2

    assert repo.get_artifact(1, "transcript") is not None
    assert repo.get_job(j_ok["id"])["status"] == "done"
    assert repo.get_job(j_skip["id"])["status"] == "skipped"
    failed_err = repo.get_job(j_err["id"])
    assert failed_err["status"] == "failed" and failed_err["next_retry_at"] is None
    failed_to = repo.get_job(j_timeout["id"])
    assert failed_to["status"] == "failed" and failed_to["last_error_code"] == "ENRICHMENT_TIMEOUT"
    conn.close()

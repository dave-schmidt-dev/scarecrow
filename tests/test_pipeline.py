"""Tests for the callback-driven audio pipeline.

Uses real AudioRecorder and SystemAudioCapture objects with hardware mocked.
Audio is injected via the real _callback() / _callback_inner() methods so
the full VAD, downmix, and drain logic runs without touching any device.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SAMPLE_RATE_CAPTURE = 48000
SAMPLE_RATE_STT = 16000
CHUNK_SAMPLES = 4800  # 100 ms at 48kHz


def _speech_chunk(n_samples: int = CHUNK_SAMPLES, channels: int = 1) -> np.ndarray:
    """int16 array with amplitude well above the default silence threshold."""
    shape = (n_samples, channels) if channels > 1 else (n_samples, 1)
    return np.full(shape, 8000, dtype="int16")


def _silence_chunk(n_samples: int = CHUNK_SAMPLES, channels: int = 1) -> np.ndarray:
    """int16 array of zeros (RMS == 0.0, always below silence threshold)."""
    shape = (n_samples, channels) if channels > 1 else (n_samples, 1)
    return np.zeros(shape, dtype="int16")


def _make_mock_sd(channels: int = 1) -> tuple[MagicMock, MagicMock]:
    """Return (mock_sd_module, mock_stream) with device query configured."""
    mock_sd = MagicMock()
    mock_stream = MagicMock()
    mock_sd.InputStream.return_value = mock_stream
    mock_sd.query_devices.return_value = {
        "default_samplerate": float(SAMPLE_RATE_CAPTURE),
        "max_input_channels": channels,
    }
    mock_sd.default.device = [0, 0]
    return mock_sd, mock_stream


def _make_mock_sf() -> tuple[MagicMock, MagicMock]:
    """Return (mock_sf_module, mock_file)."""
    mock_sf = MagicMock()
    mock_file = MagicMock()
    mock_sf.SoundFile.return_value = mock_file
    return mock_sf, mock_file


# ---------------------------------------------------------------------------
# Mic pipeline: callback → VAD → drain
# ---------------------------------------------------------------------------


def test_mic_callback_to_drain_produces_audio(tmp_path: Path) -> None:
    """10 speech + 8 silence chunks → drain_to_silence returns non-None audio.

    VAD_MIN_SILENCE_MS=750ms at 100ms/chunk requires 8 consecutive silent
    chunks.  We feed exactly 8 to hit the silence boundary.
    """
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    mock_sd, _ = _make_mock_sd(channels=1)
    mock_sf, _ = _make_mock_sf()

    with patch.dict("sys.modules", {"sounddevice": mock_sd, "soundfile": mock_sf}):
        cfg = Config(VAD_MIN_SILENCE_MS=750)
        recorder = AudioRecorder(output_path=tmp_path / "mic.wav", cfg=cfg)
        recorder.start()

        try:
            for _ in range(10):
                recorder._callback(_speech_chunk(), CHUNK_SAMPLES, None, None)
            # 8 x 100ms = 800ms ≥ 750ms → triggers drain
            for _ in range(8):
                recorder._callback(_silence_chunk(), CHUNK_SAMPLES, None, None)

            result = recorder.drain_to_silence(
                silence_threshold=cfg.VAD_SILENCE_THRESHOLD,
                min_silence_ms=cfg.VAD_MIN_SILENCE_MS,
                max_buffer_seconds=cfg.VAD_MAX_BUFFER_SECONDS,
            )
        finally:
            recorder.stop()

    assert result is not None
    audio, energies = result
    assert audio.dtype == np.float32
    assert len(audio) > 0
    assert len(energies) > 0


def test_mic_insufficient_silence_does_not_drain(tmp_path: Path) -> None:
    """Speech with fewer silence chunks than min_silent_chunks → drain returns None.

    VAD_MIN_SILENCE_MS=750ms at 100ms/chunk needs 8 silent chunks.
    Feed only 5 silence chunks so the boundary is never found, and total
    audio is well under VAD_MAX_BUFFER_SECONDS so no hard drain fires either.
    """
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    mock_sd, _ = _make_mock_sd(channels=1)
    mock_sf, _ = _make_mock_sf()

    with patch.dict("sys.modules", {"sounddevice": mock_sd, "soundfile": mock_sf}):
        cfg = Config()
        recorder = AudioRecorder(output_path=tmp_path / "mic.wav", cfg=cfg)
        recorder.start()

        try:
            for _ in range(10):
                recorder._callback(_speech_chunk(), CHUNK_SAMPLES, None, None)
            # Only 5 x 100ms = 500ms of silence — below the 750ms threshold
            for _ in range(5):
                recorder._callback(_silence_chunk(), CHUNK_SAMPLES, None, None)

            result = recorder.drain_to_silence(
                silence_threshold=cfg.VAD_SILENCE_THRESHOLD,
                min_silence_ms=cfg.VAD_MIN_SILENCE_MS,
                max_buffer_seconds=cfg.VAD_MAX_BUFFER_SECONDS,
            )
        finally:
            recorder.stop()

    # Not enough silence and not at max buffer → VAD keeps accumulating
    assert result is None


def test_mic_hard_drain_after_max_buffer(tmp_path: Path) -> None:
    """Continuous speech exceeding VAD_MAX_BUFFER_SECONDS triggers a hard drain."""
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    mock_sd, _ = _make_mock_sd(channels=1)
    mock_sf, _ = _make_mock_sf()

    # Use a very short max buffer so the test doesn't need 30 real seconds
    cfg = Config(VAD_MAX_BUFFER_SECONDS=1)

    with patch.dict("sys.modules", {"sounddevice": mock_sd, "soundfile": mock_sf}):
        recorder = AudioRecorder(output_path=tmp_path / "mic.wav", cfg=cfg)
        recorder.start()

        try:
            # 1 second at 48kHz with 4800-sample chunks = 10 chunks = exactly
            # VAD_MAX_BUFFER_SECONDS; push a couple extra to be safe
            for _ in range(12):
                recorder._callback(_speech_chunk(), CHUNK_SAMPLES, None, None)

            result = recorder.drain_to_silence(
                silence_threshold=cfg.VAD_SILENCE_THRESHOLD,
                min_silence_ms=cfg.VAD_MIN_SILENCE_MS,
                max_buffer_seconds=cfg.VAD_MAX_BUFFER_SECONDS,
            )
        finally:
            recorder.stop()

    assert result is not None
    audio, energies = result
    assert len(audio) > 0
    # Buffer should be empty after hard drain
    assert len(energies) > 0


def test_mic_paused_callback_no_buffer(tmp_path: Path) -> None:
    """Chunks fed while paused are not added to the transcription buffer."""
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    mock_sd, _ = _make_mock_sd(channels=1)
    mock_sf, _ = _make_mock_sf()

    with patch.dict("sys.modules", {"sounddevice": mock_sd, "soundfile": mock_sf}):
        cfg = Config()
        recorder = AudioRecorder(output_path=tmp_path / "mic.wav", cfg=cfg)
        recorder.start()

        try:
            recorder.pause()

            for _ in range(10):
                recorder._callback(_speech_chunk(), CHUNK_SAMPLES, None, None)

            result = recorder.drain_buffer()
        finally:
            recorder.stop()

    assert result is None


# ---------------------------------------------------------------------------
# Aggregate-fed system audio pipeline
# ---------------------------------------------------------------------------


def test_sys_aggregate_ingest_drains_mono_at_stt_rate(tmp_path: Path) -> None:
    from scarecrow.sys_audio import SystemAudioCapture

    mock_sf, _ = _make_mock_sf()
    with patch.dict("sys.modules", {"soundfile": mock_sf}):
        capture = SystemAudioCapture(tmp_path / "sys.wav", sample_rate=48000)
        capture.start()
        try:
            for _ in range(10):
                capture.ingest_frames(np.full(4800, 8000 / 32768.0, dtype=np.float32))
            audio = capture.drain_buffer()
        finally:
            capture.stop()

    assert audio is not None
    assert audio.dtype == np.float32
    assert audio.ndim == 1
    assert abs(len(audio) - 16000) <= 16


def test_sys_aggregate_ingest_respects_silence_boundary(tmp_path: Path) -> None:
    from scarecrow.sys_audio import SystemAudioCapture

    mock_sf, _ = _make_mock_sf()
    with patch.dict("sys.modules", {"soundfile": mock_sf}):
        capture = SystemAudioCapture(tmp_path / "sys.wav", sample_rate=48000)
        capture.start()
        try:
            for _ in range(10):
                capture.ingest_frames(np.full(4800, 8000 / 32768.0, dtype=np.float32))
            for _ in range(8):
                capture.ingest_frames(np.zeros(4800, dtype=np.float32))
            result = capture.drain_to_silence(
                silence_threshold=0.003,
                min_silence_ms=750,
                max_buffer_seconds=30,
            )
        finally:
            capture.stop()

    assert result is not None
    audio, energies = result
    assert audio.dtype == np.float32
    assert energies
    assert capture.buffer_seconds == 0.0


# ---------------------------------------------------------------------------
# Transcriber integration: mock model, real routing
# ---------------------------------------------------------------------------


def _make_transcriber():
    """Return a Transcriber with ModelManager mocked out (no real model)."""
    from unittest.mock import MagicMock

    from scarecrow.runtime import ModelManager
    from scarecrow.transcriber import Transcriber

    mm = MagicMock(spec=ModelManager)
    mm.prepare.return_value = None
    transcriber = Transcriber(model_manager=mm)
    return transcriber


def test_transcriber_mic_source_fires_batch_callback() -> None:
    """transcribe_batch(source='mic') invokes on_batch_result."""
    from unittest.mock import MagicMock, patch

    from scarecrow.transcriber import TranscriberBindings

    transcriber = _make_transcriber()
    transcriber.prepare()

    on_batch = MagicMock()
    transcriber.bind(TranscriberBindings(on_batch_result=on_batch))

    audio = np.zeros(16000, dtype=np.float32)

    with patch.object(transcriber, "_transcribe_parakeet", return_value="hello world"):
        result = transcriber.transcribe_batch(audio, batch_elapsed=5, source="mic")

    assert result == "hello world"
    on_batch.assert_called_once_with("hello world", 5)


def test_transcriber_sys_source_fires_sys_callback() -> None:
    """transcribe_batch(source='sys') invokes on_sys_batch_result."""
    from unittest.mock import MagicMock, patch

    from scarecrow.transcriber import TranscriberBindings

    transcriber = _make_transcriber()
    transcriber.prepare()

    on_batch = MagicMock()
    on_sys = MagicMock()
    transcriber.bind(
        TranscriberBindings(on_batch_result=on_batch, on_sys_batch_result=on_sys)
    )

    audio = np.zeros(16000, dtype=np.float32)

    with patch.object(transcriber, "_transcribe_parakeet", return_value="system audio"):
        result = transcriber.transcribe_batch(audio, batch_elapsed=3, source="sys")

    assert result == "system audio"
    on_sys.assert_called_once_with("system audio", 3)
    on_batch.assert_not_called()


def test_transcriber_sys_fallback_to_batch_callback() -> None:
    """source='sys' falls back to on_batch_result without sys cb."""
    from unittest.mock import MagicMock, patch

    from scarecrow.transcriber import TranscriberBindings

    transcriber = _make_transcriber()
    transcriber.prepare()

    on_batch = MagicMock()
    # Bind only the mic callback — no on_sys_batch_result
    transcriber.bind(TranscriberBindings(on_batch_result=on_batch))

    audio = np.zeros(16000, dtype=np.float32)

    with patch.object(
        transcriber, "_transcribe_parakeet", return_value="fallback text"
    ):
        result = transcriber.transcribe_batch(audio, batch_elapsed=7, source="sys")

    assert result == "fallback text"
    on_batch.assert_called_once_with("fallback text", 7)


# ---------------------------------------------------------------------------
# Native post-session pipeline: durable checkpoints and resumption
# ---------------------------------------------------------------------------


class _NativeSessionDouble:
    """Minimal filesystem-backed session used by native pipeline tests."""

    def __init__(self, session_dir: Path) -> None:
        self.session_dir = session_dir
        self.phases: list[str] = []
        self.compressed_mic: list[int] = []
        self.compressed_sys: list[int] = []

    def stamp_active_phase(self, phase: str) -> None:
        self.phases.append(phase)

    def audio_path_for_segment(self, segment: int) -> Path:
        return self.session_dir / f"audio-{segment}.wav"

    def audio_sys_path_for_segment(self, segment: int) -> Path:
        return self.session_dir / f"audio-sys-{segment}.wav"

    def compress_audio_segment(self, segment: int) -> Path:
        self.compressed_mic.append(segment)
        return self.audio_path_for_segment(segment).with_suffix(".flac")

    def compress_sys_audio_segment(self, segment: int) -> Path:
        self.compressed_sys.append(segment)
        return self.audio_sys_path_for_segment(segment).with_suffix(".flac")


def _native_checkpoint(session_dir: Path) -> dict:
    return json.loads(
        (session_dir / ".native-pipeline.json").read_text(encoding="utf-8")
    )


def test_native_post_session_pipeline_checkpoints_and_resumes(
    tmp_path: Path,
) -> None:
    """A completed run is durable and a rerun skips every completed phase."""
    from scarecrow.pipeline import run_native_post_session_pipeline

    session = _NativeSessionDouble(tmp_path)
    (tmp_path / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
    summary_path = tmp_path / "summary.md"
    progress: list[str] = []
    transitions: list[tuple[str, set[str]]] = []
    events = [{"source": "mic", "text": "synthetic speech"}]

    def completed_at(step: str) -> None:
        transitions.append((step, set(_native_checkpoint(tmp_path)["completed"])))

    def diarize(*_args, progress_callback, **_kwargs):
        completed_at("diarize")
        progress_callback("Diarization progress")
        return True

    def speaker_review(*_args, **_kwargs):
        completed_at("speaker_review")
        return False

    def summarize(*_args, progress_callback, **_kwargs):
        completed_at("summarize")
        progress_callback("Summary progress")
        summary_path.write_text("# Summary\n", encoding="utf-8")
        return summary_path

    def summary_review(*_args, **_kwargs):
        completed_at("review")
        return False

    def render(*_args, progress_callback, **_kwargs):
        progress_callback("Render progress")

    with (
        patch("scarecrow.diarizer.read_events", return_value=events) as read_events,
        patch(
            "scarecrow.diarizer.diarize_session", side_effect=diarize
        ) as diarize_mock,
        patch(
            "scarecrow.speaker_review.review_speakers_with_decisions",
            side_effect=speaker_review,
        ) as speaker_mock,
        patch(
            "scarecrow.summarizer.summarize_session_segments",
            side_effect=summarize,
        ) as summarize_mock,
        patch(
            "scarecrow.summary_review.review_summary_with_decision",
            side_effect=summary_review,
        ) as summary_review_mock,
        patch(
            "scarecrow.task_review.review_tasks_with_decision", return_value=False
        ) as task_review_mock,
        patch(
            "scarecrow.summarizer.render_html_and_pdf_from_disk",
            side_effect=render,
        ) as render_mock,
    ):
        result = run_native_post_session_pipeline(
            session,
            n_segments=2,
            sys_audio_enabled=True,
            cfg=SimpleNamespace(OBSIDIAN_VAULT_DIR=tmp_path / "vault"),
            request_decision=MagicMock(),
            progress_callback=progress.append,
        )

        assert result.summary_path == summary_path
        assert result.diar_ran is True
        assert session.compressed_mic == [1, 2]
        assert session.compressed_sys == [1, 2]
        assert transitions == [
            ("diarize", {"compress"}),
            ("speaker_review", {"compress", "diarize"}),
            ("summarize", {"compress", "diarize", "speaker_review"}),
            (
                "review",
                {"compress", "diarize", "speaker_review", "summarize"},
            ),
        ]
        assert progress == [
            "Compressing audio segment 1/2",
            "Compressing system audio segment 1/2",
            "Compressing audio segment 2/2",
            "Compressing system audio segment 2/2",
            "Diarization progress",
            "Summary progress",
            "Render progress",
        ]
        assert _native_checkpoint(tmp_path) == {
            "version": 1,
            "completed": [
                "compress",
                "diarize",
                "review",
                "speaker_review",
                "summarize",
            ],
            "n_segments": 2,
            "sys_audio_enabled": True,
            "skip_summary": False,
        }
        render_mock.assert_called_once_with(
            tmp_path,
            obsidian_dir=None,
            output_name="summary.md",
            progress_callback=progress.append,
        )

        phase_calls = list(session.phases)
        second = run_native_post_session_pipeline(
            session,
            n_segments=2,
            sys_audio_enabled=True,
            cfg=SimpleNamespace(OBSIDIAN_VAULT_DIR=tmp_path / "vault"),
            request_decision=MagicMock(),
            progress_callback=progress.append,
        )

    assert second.summary_path == summary_path
    assert session.phases == phase_calls
    assert session.compressed_mic == [1, 2]
    assert session.compressed_sys == [1, 2]
    diarize_mock.assert_called_once()
    speaker_mock.assert_called_once()
    summarize_mock.assert_called_once()
    summary_review_mock.assert_called_once()
    task_review_mock.assert_called_once()
    render_mock.assert_called_once()
    assert read_events.call_count == 2


@pytest.mark.parametrize("action", ["skip", "discard"])
def test_processing_control_stops_after_current_safe_stage(
    tmp_path: Path, action: str
) -> None:
    from scarecrow.pipeline import (
        NativePipelineControlRequestedError,
        run_native_post_session_pipeline,
    )

    session = _NativeSessionDouble(tmp_path)
    (tmp_path / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
    summary = MagicMock()

    def processing_control() -> str | None:
        return action if session.compressed_mic else None

    with (
        patch("scarecrow.summarizer.summarize_session_segments", summary),
        pytest.raises(NativePipelineControlRequestedError) as raised,
    ):
        run_native_post_session_pipeline(
            session,
            n_segments=1,
            sys_audio_enabled=False,
            cfg=SimpleNamespace(OBSIDIAN_VAULT_DIR=None),
            request_decision=MagicMock(),
            progress_callback=MagicMock(),
            processing_control=processing_control,
        )

    assert raised.value.action == action
    assert session.compressed_mic == [1]
    assert _native_checkpoint(tmp_path)["completed"] == []
    assert (tmp_path / "transcript.jsonl").exists()
    summary.assert_not_called()


def test_processing_control_unblocks_review_without_using_synthetic_answer(
    tmp_path: Path,
) -> None:
    from scarecrow.pipeline import (
        NativePipelineControlRequestedError,
        run_native_post_session_pipeline,
    )

    session = _NativeSessionDouble(tmp_path)
    (tmp_path / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
    summary_path = tmp_path / "summary.md"
    summary_path.write_text("# Summary\n", encoding="utf-8")
    control = {"action": None}

    def request_decision(*_args, **_kwargs):
        control["action"] = "skip"
        return SimpleNamespace(value={"action": "skip"}, accepted=True, note=None)

    with (
        patch("scarecrow.diarizer.read_events", return_value=[]),
        patch("scarecrow.diarizer.diarize_session", return_value=False),
        patch(
            "scarecrow.summarizer.summarize_session_segments",
            return_value=summary_path,
        ),
        pytest.raises(NativePipelineControlRequestedError, match="skip"),
    ):
        run_native_post_session_pipeline(
            session,
            n_segments=1,
            sys_audio_enabled=False,
            cfg=SimpleNamespace(OBSIDIAN_VAULT_DIR=None),
            request_decision=request_decision,
            progress_callback=MagicMock(),
            processing_control=lambda: control["action"],
        )

    assert "review" not in _native_checkpoint(tmp_path)["completed"]


@pytest.mark.parametrize(
    "checkpoint",
    ["not json", '{"version":2,"completed":[]}', "[]"],
)
def test_native_post_session_pipeline_rejects_malformed_checkpoint(
    tmp_path: Path, checkpoint: str
) -> None:
    from scarecrow.pipeline import (
        NativePipelineIncompleteError,
        run_native_post_session_pipeline,
    )

    (tmp_path / ".native-pipeline.json").write_text(checkpoint, encoding="utf-8")

    with pytest.raises(
        NativePipelineIncompleteError, match="pipeline checkpoint is malformed"
    ):
        run_native_post_session_pipeline(
            _NativeSessionDouble(tmp_path),
            n_segments=1,
            sys_audio_enabled=False,
            cfg=SimpleNamespace(OBSIDIAN_VAULT_DIR=None),
            request_decision=MagicMock(),
            progress_callback=MagicMock(),
        )


def test_native_post_session_pipeline_requires_completed_summary_file(
    tmp_path: Path,
) -> None:
    from scarecrow.pipeline import (
        NativePipelineIncompleteError,
        run_native_post_session_pipeline,
    )

    checkpoint = {
        "version": 1,
        "completed": ["compress", "diarize", "speaker_review", "summarize"],
        "n_segments": 4,
        "sys_audio_enabled": True,
    }
    (tmp_path / ".native-pipeline.json").write_text(
        json.dumps(checkpoint), encoding="utf-8"
    )

    with (
        patch("scarecrow.diarizer.read_events", return_value=[]),
        pytest.raises(
            NativePipelineIncompleteError,
            match=r"summary checkpoint exists without summary\.md",
        ),
    ):
        run_native_post_session_pipeline(
            _NativeSessionDouble(tmp_path),
            n_segments=4,
            sys_audio_enabled=True,
            cfg=SimpleNamespace(OBSIDIAN_VAULT_DIR=None),
            request_decision=MagicMock(),
            progress_callback=MagicMock(),
        )

    assert _native_checkpoint(tmp_path) == checkpoint


def test_native_post_session_summary_failure_keeps_marker_and_checkpoint(
    tmp_path: Path,
) -> None:
    from scarecrow.pipeline import (
        NativePipelineIncompleteError,
        run_native_post_session_pipeline,
    )

    session = _NativeSessionDouble(tmp_path)
    marker = tmp_path / ".active"
    marker.write_text("protected", encoding="utf-8")
    progress: list[str] = []

    with (
        patch("scarecrow.diarizer.diarize_session", return_value=False),
        patch("scarecrow.diarizer.read_events", return_value=[]),
        patch(
            "scarecrow.summarizer.summarize_session_segments",
            side_effect=RuntimeError("synthetic model failure"),
        ),
        pytest.raises(NativePipelineIncompleteError, match="summary generation failed"),
    ):
        run_native_post_session_pipeline(
            session,
            n_segments=1,
            sys_audio_enabled=False,
            cfg=SimpleNamespace(OBSIDIAN_VAULT_DIR=None),
            request_decision=MagicMock(),
            progress_callback=progress.append,
        )

    assert marker.read_text(encoding="utf-8") == "protected"
    assert _native_checkpoint(tmp_path)["completed"] == ["compress", "diarize"]
    assert progress[-1] == (
        "Summary generation failed; session remains protected: synthetic model failure"
    )


def test_native_post_session_pipeline_skip_summary_and_resume(
    tmp_path: Path,
) -> None:
    """skip_summary=True compresses and returns early; subsequent run resumes."""
    from scarecrow.pipeline import run_native_post_session_pipeline

    session = _NativeSessionDouble(tmp_path)
    (tmp_path / "transcript.jsonl").write_text("{}\n", encoding="utf-8")
    summary_path = tmp_path / "summary.md"
    progress: list[str] = []
    events = [{"source": "mic", "text": "synthetic speech"}]

    def diarize(*_args, progress_callback, **_kwargs):
        progress_callback("Diarization progress")
        return True

    def summarize(*_args, progress_callback, **_kwargs):
        progress_callback("Summary progress")
        summary_path.write_text("# Summary\n", encoding="utf-8")
        return summary_path

    with (
        patch("scarecrow.diarizer.read_events", return_value=events),
        patch(
            "scarecrow.diarizer.diarize_session", side_effect=diarize
        ) as diarize_mock,
        patch(
            "scarecrow.speaker_review.review_speakers_with_decisions",
            return_value=False,
        ) as speaker_mock,
        patch(
            "scarecrow.summarizer.summarize_session_segments",
            side_effect=summarize,
        ) as summarize_mock,
        patch(
            "scarecrow.summary_review.review_summary_with_decision",
            return_value=False,
        ) as summary_review_mock,
        patch(
            "scarecrow.task_review.review_tasks_with_decision", return_value=False
        ) as task_review_mock,
        patch(
            "scarecrow.summarizer.render_html_and_pdf_from_disk",
        ) as render_mock,
    ):
        result = run_native_post_session_pipeline(
            session,
            n_segments=2,
            sys_audio_enabled=True,
            cfg=SimpleNamespace(OBSIDIAN_VAULT_DIR=tmp_path / "vault"),
            request_decision=MagicMock(),
            progress_callback=progress.append,
            skip_summary=True,
        )

        assert result.skipped is True
        assert session.compressed_mic == [1, 2]
        assert session.compressed_sys == [1, 2]
        assert "Summary skipped (quick quit)." in progress
        assert diarize_mock.call_count == 0
        assert speaker_mock.call_count == 0
        assert summarize_mock.call_count == 0
        assert summary_review_mock.call_count == 0
        assert task_review_mock.call_count == 0
        assert render_mock.call_count == 0

        checkpoint = _native_checkpoint(tmp_path)
        assert checkpoint["skip_summary"] is True
        assert checkpoint["completed"] == ["compress"]

        # Subsequent call with skip_summary=False on same checkpoint
        second = run_native_post_session_pipeline(
            session,
            n_segments=2,
            sys_audio_enabled=True,
            cfg=SimpleNamespace(OBSIDIAN_VAULT_DIR=tmp_path / "vault"),
            request_decision=MagicMock(),
            progress_callback=progress.append,
            skip_summary=False,
        )

        assert second.summary_path == summary_path
        # Compression was not called a second time
        assert session.compressed_mic == [1, 2]
        assert session.compressed_sys == [1, 2]
        diarize_mock.assert_called_once()
        summarize_mock.assert_called_once()

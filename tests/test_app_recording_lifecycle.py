"""Actual native recording state, session naming and terminal ordering.

Native state/status projections replace Textual widget state. The three raw
AudioRecorder property cases remain unchanged.
"""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scarecrow.native_runtime import CommandName, RuntimeCommand, RuntimeState
from tests._native_runtime_support import _MIC_AMPLITUDE, _MIC_TEXT, _fake_stt
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import inject_mic_burst, native_pipeline


def _stop(owner):
    return owner._runtime.dispatch(RuntimeCommand(CommandName.STOP, "stop", {}))


async def test_stop_recording_transitions_to_idle() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        recorder, stream = owner.audio_recorder, owner.audio_recorder._stream
        assert owner._runtime.state is RuntimeState.RECORDING
        assert _stop(owner).ok
        # Native keeps phase-2 ownership visible as PROCESSING; capture itself
        # is stopped/closed, corresponding to the former TUI IDLE transition.
        assert owner._runtime.state is RuntimeState.PROCESSING
        assert not owner._recording and not owner._paused
        assert owner.resource_snapshot.state.value == "closed"
        assert owner.audio_recorder is None
        assert recorder.is_durably_closed and recorder._writer_thread is None
        assert stream.stop_count == 1 and stream.close_count == 1 and stream.closed


async def test_start_recording_threads_session_dir_name_to_session() -> None:
    name = "2026-07-19_11-24-40"
    async with native_pipeline(with_runtime=True, session_name=name) as owner:
        assert owner.session.session_dir.name == name
        assert owner.session.audio_path.parent.name == name


async def test_stop_recording_finalizes_session() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        session = owner.session
        with patch.object(session, "finalize", wraps=session.finalize) as finalize:
            assert _stop(owner).ok
        finalize.assert_called_once()
        assert session._finalized and session._transcript_file is None


def test_audio_recorder_peak_level_property_exists(tmp_path: Path) -> None:
    """AudioRecorder must expose a peak_level property."""
    from scarecrow.recorder import AudioRecorder

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav")
        assert hasattr(recorder, "peak_level")


def test_audio_recorder_peak_level_starts_at_zero(tmp_path: Path) -> None:
    """AudioRecorder.peak_level must be 0.0 before any audio is received."""
    from scarecrow.recorder import AudioRecorder

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav")
        assert recorder.peak_level == 0.0


def test_audio_recorder_peak_level_is_float(tmp_path: Path) -> None:
    """AudioRecorder.peak_level must be a float, not an int or None."""
    from scarecrow.recorder import AudioRecorder

    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav")
        assert isinstance(recorder.peak_level, float)


async def test_stop_recording_flushes_final_batch_before_finalize() -> None:
    calls = []
    async with native_pipeline(with_runtime=True) as owner:
        recorder, session, transcriber = (
            owner.audio_recorder,
            owner.session,
            owner._transcriber,
        )
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)
        actual_stop = recorder._stream.stop
        actual_transcribe = transcriber.transcribe_batch
        actual_shutdown, actual_finalize = transcriber.shutdown, session.finalize

        def stop_stream():
            calls.append("recorder-stop")
            return actual_stop()

        def transcribe(*args, **kwargs):
            calls.append("final-batch")
            assert kwargs.get("emit_callback", False) is False
            return actual_transcribe(*args, **kwargs)

        def shutdown(*args, **kwargs):
            calls.append("shutdown")
            return actual_shutdown(*args, **kwargs)

        def finalize():
            calls.append("session-finalize")
            return actual_finalize()

        with (
            patch.object(recorder._stream, "stop", side_effect=stop_stream),
            patch.object(transcriber, "transcribe_batch", side_effect=transcribe),
            patch.object(transcriber, "shutdown", side_effect=shutdown),
            patch.object(session, "finalize", side_effect=finalize),
        ):
            assert _stop(owner).ok
        assert calls == ["recorder-stop", "final-batch", "shutdown", "session-finalize"]
        events = [
            e
            for e in _read_jsonl(session.transcript_path)
            if e.get("type") == "transcript"
        ]
        assert len(events) == 1 and events[0]["text"] == _MIC_TEXT
        assert recorder.is_durably_closed and session._finalized


async def test_stop_recording_waits_for_inflight_batch_before_finalize() -> None:
    calls = []
    entered, release = threading.Event(), threading.Event()
    async with native_pipeline(with_runtime=True) as owner:
        session, transcriber = owner.session, owner._transcriber
        actual_shutdown, actual_finalize = transcriber.shutdown, session.finalize

        def rpc(audio, **kwargs):
            calls.append("batch-start")
            entered.set()
            assert release.wait(3), "Test did not release the actual neural RPC"
            calls.append("batch-end")
            return _fake_stt(audio, **kwargs)

        def shutdown(*args, **kwargs):
            calls.append("shutdown")
            return actual_shutdown(*args, **kwargs)

        def finalize():
            calls.append("session-finalize")
            return actual_finalize()

        with (
            patch("scarecrow.transcriber.client.stt_pcm", side_effect=rpc),
            patch.object(transcriber, "shutdown", side_effect=shutdown),
            patch.object(session, "finalize", side_effect=finalize),
        ):
            try:
                assert owner._batch.submit(
                    "mic", np.full(16000, _MIC_AMPLITUDE / 32768, np.float32), 30
                )
                assert entered.wait(1)
                stop = owner._runtime.dispatch_operation(
                    {"command": "stop", "request_id": "inflight-stop"}
                )
                assert not stop.done and not session._finalized
                assert calls == ["batch-start"]
                release.set()
                assert stop.wait(3).ok
            finally:
                release.set()
        assert calls == ["batch-start", "batch-end", "shutdown", "session-finalize"]
        events = [
            e
            for e in _read_jsonl(session.transcript_path)
            if e.get("type") == "transcript"
        ]
        assert len(events) == 1 and events[0]["text"] == _MIC_TEXT


async def test_stop_recording_surfaces_session_finalize_failure() -> None:
    """Actual Session file-close fault must surface as a native ERROR response."""
    async with native_pipeline(with_runtime=True) as owner:
        session = owner.session
        transcript = session._transcript_file
        try:
            with patch.object(transcript, "close", side_effect=OSError("disk full")):
                response = _stop(owner)
            assert not response.ok
            assert "disk full" in response.error
            errors = [
                event
                for event in owner._runtime.drain_events()
                if event.name.value == "error"
            ]
            assert any(
                "disk full" in event.payload.get("message", "") for event in errors
            )
            assert not transcript.closed
            assert owner.session is session
            with pytest.raises(OSError, match="disk full"):
                owner.stop()
        finally:
            transcript.close()

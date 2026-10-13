"""Actual native VAD, transcript counts and persisted recording timeline.

No-session view buckets, InfoBar synchronization and resume banners retire.
"""

from __future__ import annotations

import logging
import re
import time
from unittest.mock import patch

import numpy as np
import pytest

from scarecrow.native_runtime import CommandName, RuntimeCommand
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import native_pipeline


def _assert_mic_vad_diagnostics(caplog, expected_gates: list[str]) -> None:
    """Check one numeric, content-free diagnostic for each expected drain."""
    diagnostics = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("mic_vad_drain ")
    ]
    assert len(diagnostics) == len(expected_gates)
    for diagnostic, gate in zip(diagnostics, expected_gates, strict=True):
        assert re.fullmatch(
            rf"mic_vad_drain source=(?:aec|raw) window_elapsed=\d+\.\d{{3}} "
            rf"window_s=\d+\.\d{{3}} "
            rf"energy_chunks=\d+ mean_adjusted_energy=\d+\.\d{{6}} "
            rf"max_adjusted_energy=\d+\.\d{{6}} "
            rf"below_silence_fraction=\d+\.\d{{3}} "
            rf"longest_below_silence_ms=\d+\.\d "
            rf"primary_speech_fraction=\d+\.\d{{3}} "
            rf"low_floor_fraction=\d+\.\d{{3}} gate={re.escape(gate)}",
            diagnostic,
        )
        for forbidden_field in (
            "audio=",
            "text=",
            "transcript=",
            "waveform=",
            "path=",
            "device=",
            "session=",
        ):
            assert forbidden_field not in diagnostic


async def _transcript(owner, text, elapsed=42, source="mic"):
    owner._on_batch_transcript(text, elapsed, source=source)
    owner.session.force_flush()
    return _read_jsonl(owner.session.transcript_path)


async def test_append_transcript_writes_divider_with_timestamp_and_path():
    async with native_pipeline(with_runtime=True) as owner:
        events = await _transcript(owner, "Some transcribed text.", 125)
        divider = next(event for event in events if event["type"] == "divider")
        assert divider["elapsed"] == 125
        assert re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", divider["timestamp"]
        )
        assert owner.session.transcript_path.exists()


async def test_append_transcript_increments_word_count_by_word_count():
    async with native_pipeline(with_runtime=True) as owner:
        assert owner.word_count == 0
        await _transcript(owner, "one two three four five")
        assert owner.word_count == 5


async def test_append_transcript_accumulates_across_calls():
    async with native_pipeline(with_runtime=True) as owner:
        await _transcript(owner, "hello world", 0)
        await _transcript(owner, "one two three", 1)
        assert owner.word_count == 5


async def _vad(energies, *, streak=2, repeats=1):
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        cfg = owner._cfg
        # Force a real whole-buffer drain, matching the original one-second
        # policy windows without replacing any recorder or batch operation.
        cfg.VAD_MIN_SILENCE_MS = 2000
        cfg.VAD_MAX_BUFFER_SECONDS = 0.5
        cfg.VAD_LOW_FLOOR_STREAK = streak
        submitted = []
        owner._batch._impl._bindings.on_submit = lambda source, audio, elapsed: (
            submitted.append((source, audio.copy(), elapsed))
        )
        counts = []
        for _ in range(repeats):
            for energy in energies:
                owner.audio_recorder._stream.feed(
                    np.full((4800, 1), round(energy * 32768), np.int16)
                )
            owner._batch.poll_drain(owner.audio_recorder, None, 7)
            counts.append(len(submitted))
        return submitted, counts


async def test_batch_transcription_triggered_at_interval():
    submitted, counts = await _vad([0.05] * 10)
    assert counts == [1] and submitted[0][0] == "mic"


async def test_vad_poll_does_not_submit_when_there_is_nothing_to_drain():
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        submitted = []
        owner._batch._impl._bindings.on_submit = lambda *args: submitted.append(args)
        recorder = owner.audio_recorder
        with patch.object(
            recorder,
            "drain_to_silence_with_spans",
            wraps=recorder.drain_to_silence_with_spans,
        ) as drain:
            for _ in range(5):
                owner.poll(elapsed=0)
        assert not submitted and drain.call_count == 5


async def test_mic_drain_diagnostic_is_numeric_and_content_free(caplog):
    with caplog.at_level(logging.DEBUG, logger="scarecrow.batch_policy"):
        await _vad([0.01] * 10)
    _assert_mic_vad_diagnostics(caplog, ["submitted_primary"])


async def test_vad_skips_near_silent_mic_audio():
    submitted, counts = await _vad([0.0001] * 10)
    assert not submitted and counts == [0]


async def test_vad_low_floor_requires_higher_speech_ratio(caplog):
    with caplog.at_level(logging.DEBUG, logger="scarecrow.batch_policy"):
        submitted, counts = await _vad([0.001] * 2 + [0.0001] * 8)
    assert not submitted and counts == [0]
    _assert_mic_vad_diagnostics(caplog, ["suppressed"])


async def test_vad_absolute_energy_floor_suppression_is_diagnostic(caplog):
    with caplog.at_level(logging.DEBUG, logger="scarecrow.batch_policy"):
        submitted, counts = await _vad([0.0016] * 10)
    assert not submitted and counts == [0]
    _assert_mic_vad_diagnostics(caplog, ["suppressed"])


async def test_vad_low_floor_passes_with_sufficient_speech(caplog):
    with caplog.at_level(logging.DEBUG, logger="scarecrow.batch_policy"):
        submitted, counts = await _vad([0.001] * 4 + [0.0001] * 6, repeats=2)
    assert counts == [0, 1] and len(submitted) == 1
    assert len(submitted[0][1]) == 32000
    _assert_mic_vad_diagnostics(
        caplog, ["pending_low_floor_streak", "submitted_streak_confirmed"]
    )


async def test_all_silent_buffer_does_not_accumulate():
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        recorder = owner.audio_recorder
        owner._cfg.VAD_MIN_SILENCE_MS = 750
        for _ in range(8):
            recorder._stream.feed(np.zeros((4800, 1), np.int16))
        assert recorder.drain_to_silence() is None
        assert not recorder._audio_chunks and not recorder._chunk_energies


def _assert_time(event, elapsed):
    assert event["elapsed"] == elapsed
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", event["timestamp"])


async def test_transcript_event_has_timestamp_and_elapsed():
    async with native_pipeline(with_runtime=True) as owner:
        events = await _transcript(owner, "test transcript text", 42)
        _assert_time(
            next(event for event in events if event["type"] == "transcript"), 42
        )


async def test_divider_event_has_timestamp_and_elapsed():
    async with native_pipeline(with_runtime=True) as owner:
        events = await _transcript(owner, "divider test", 10)
        _assert_time(next(event for event in events if event["type"] == "divider"), 10)


async def test_pause_event_has_timestamp_and_elapsed():
    async with native_pipeline(with_runtime=True) as owner:
        owner._started_at = time.monotonic() - 77
        response = owner._runtime.dispatch(
            RuntimeCommand(CommandName.PAUSE, "pause-schema")
        )
        assert response.ok and owner._paused
        owner.session.force_flush()
        _assert_time(
            next(
                event
                for event in _read_jsonl(owner.session.transcript_path)
                if event["type"] == "pause"
            ),
            77,
        )


async def test_warning_event_has_timestamp_and_elapsed():
    async with native_pipeline(with_runtime=True) as owner:
        owner._started_at = time.monotonic() - 30
        owner._runtime_status("test warning message", warning=True)
        owner.session.force_flush()
        _assert_time(
            next(
                event
                for event in _read_jsonl(owner.session.transcript_path)
                if event["type"] == "warning"
            ),
            30,
        )


async def test_resume_event_written_on_unpause():
    async with native_pipeline(with_runtime=True) as owner:
        owner._started_at = time.monotonic() - 120
        assert owner._runtime.dispatch(
            RuntimeCommand(CommandName.PAUSE, "pause-before-resume")
        ).ok
        assert owner._runtime.dispatch(
            RuntimeCommand(CommandName.RESUME, "resume-schema")
        ).ok
        assert not owner._paused
        owner.session.force_flush()
        _assert_time(
            next(
                event
                for event in _read_jsonl(owner.session.transcript_path)
                if event["type"] == "resume"
            ),
            120,
        )


@pytest.mark.parametrize("kind", ["pause", "resume", "warning"])
@pytest.mark.parametrize("failure", [False, OSError("synthetic timeline disk failure")])
async def test_actual_timeline_failure_is_visible_without_recursive_persistence(
    kind, failure
):
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        if kind == "resume":
            assert owner._runtime.dispatch(
                RuntimeCommand(CommandName.PAUSE, "setup-pause")
            ).ok
        session = owner.session
        session.force_flush()
        before = session.transcript_path.read_bytes()
        append = session.append_event
        failures = []

        def failing(event):
            if event["type"] == kind:
                failures.append(event)
                if isinstance(failure, Exception):
                    raise failure
                return False
            return append(event)

        with patch.object(session, "append_event", side_effect=failing):
            if kind == "warning":
                owner._runtime_status("original physical warning", warning=True)
            else:
                response = owner._runtime.dispatch(
                    RuntimeCommand(CommandName(kind), "failing-timeline")
                )
                assert response.ok
            assert len(failures) == 1
        session.force_flush()
        assert session.transcript_path.read_bytes() == before
        assert owner._paused == (kind == "pause")
        assert owner._terminal_error is None
        assert any(
            "Could not persist" in event.payload.get("message", "")
            for event in owner._runtime.drain_events()
        )


async def test_late_warning_cannot_mutate_closed_postprocessing_original():
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        session = owner.session
        owner.stop()
        before = session.transcript_path.read_bytes()
        with patch.object(
            session, "append_event", wraps=session.append_event
        ) as append:
            owner._runtime_status("late warning", warning=True)
            append.assert_not_called()
        assert session.transcript_path.read_bytes() == before
        assert owner.post_processing_pending and session.active_marker_path.exists()

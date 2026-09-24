"""VAD gating, transcript event writing, and JSONL timestamp tests."""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from scarecrow.app import AppState, InfoBar, ScarecrowApp
from scarecrow.batch_jobs import BatchCoordinatorBindings
from scarecrow.batching import BatchCoordinator
from scarecrow.capture_factories import CaptureFactories
from scarecrow.config import Config
from tests.helpers import _app, _mock_recorder, _mock_transcriber


def _app_with_submit_observer(transcriber, observer, *, cfg=None) -> ScarecrowApp:
    """Build an app with the supported batch submission observation seam."""

    def batch_factory(bindings: BatchCoordinatorBindings) -> BatchCoordinator:
        bindings.on_submit = observer
        return BatchCoordinator(bindings)

    factories = replace(
        CaptureFactories.for_app(),
        batch_factory=batch_factory,
    )
    app = ScarecrowApp(
        transcriber=transcriber,
        cfg=cfg,
        sys_audio=False,
        factories=factories,
    )
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    return app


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
            rf"mic_vad_drain source=(?:aec|raw) window_s=\d+\.\d{{3}} "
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


# ---------------------------------------------------------------------------
# 3. Batch divider appears in transcript with timestamp and path
# ---------------------------------------------------------------------------


async def test_append_transcript_writes_divider_with_timestamp_and_path() -> None:
    """_append_transcript must write a JSONL divider event containing the timestamp
    and session transcript path before the transcript event."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        # Set up a mock session with a known transcript path
        mock_session = MagicMock()
        mock_session.transcript_path = Path("/tmp/test_session.jsonl")
        app._runtime_capture.update_resources(session=mock_session)
        app._elapsed = 125  # 00:02:05

        divider_events: list[dict] = []
        mock_session.append_event.side_effect = lambda ev: (
            divider_events.append(ev) if ev.get("type") == "divider" else None
        )

        app._append_transcript("Some transcribed text.")
        await pilot.pause()

        assert len(divider_events) >= 1, "Divider event must be written to JSONL"
        ev = divider_events[0]
        assert ev["elapsed"] == 125, "Divider event must contain elapsed=125"


async def test_append_transcript_no_divider_without_session() -> None:
    """_append_transcript without a session adds text to view buckets (no divider)."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=None)
        # With no session, text goes into TwoColumnView buckets; no divider events.
        app._append_transcript("Just the text.")
        app._append_transcript("Second line.")
        await pilot.pause()

        # Both texts should land in mic column of view buckets
        all_mic = " ".join(" ".join(b.mic) for b in app._view._buckets.values())
        assert "Just the text." in all_mic
        assert "Second line." in all_mic


# ---------------------------------------------------------------------------
# 7. _append_transcript increments word count correctly
# ---------------------------------------------------------------------------


async def test_append_transcript_increments_word_count_by_word_count() -> None:
    """_append_transcript must add exactly len(text.split()) to _word_count."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=None)
        assert app._word_count == 0

        app._append_transcript("one two three four five")
        await pilot.pause()
        assert app._word_count == 5


async def test_append_transcript_accumulates_across_calls() -> None:
    """Successive calls to _append_transcript must accumulate word counts."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=None)
        app._append_transcript("hello world")
        app._append_transcript("one two three")
        await pilot.pause()
        assert app._word_count == 5


async def test_append_transcript_syncs_info_bar() -> None:
    """_append_transcript must sync the InfoBar with the new word count."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=None)
        app._append_transcript("alpha beta gamma")
        await pilot.pause()

        bar = app.query_one(InfoBar)
        assert bar.word_count == 3


# ---------------------------------------------------------------------------
# New tests: batch window timing
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_batch_transcription_triggered_at_interval(
    mock_session_cls, mock_recorder_cls
) -> None:
    """_vad_transcribe must call _submit_batch_transcription when RECORDING."""
    mock_recorder = _mock_recorder()
    mock_recorder.drain_to_silence.return_value = (
        np.zeros(16000, dtype=np.float32),
        [0.05] * 10,
    )
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()
    submit_calls: list[bool] = []
    app = _app_with_submit_observer(
        transcriber, lambda source, audio, elapsed: submit_calls.append(True)
    )

    async with app.run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        if app._batch_timer is not None:
            app._batch_timer.pause()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        # Fire VAD transcribe manually — simulates silence detected
        app._batch.poll_drain(
            app._runtime_capture.resource_view.mic,
            app._runtime_capture.resource_view.system,
            app._elapsed,
        )
        await pilot.pause()

        assert len(submit_calls) == 1, (
            "_submit_batch_transcription must be called once when _vad_transcribe fires"
        )


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_vad_poll_does_not_submit_when_there_is_nothing_to_drain(
    mock_session_cls, mock_recorder_cls
) -> None:
    """A VAD poll tick with no silence-bounded window must not submit a batch.

    Drives ``_on_vad_poll`` directly rather than sleeping through the 150ms
    ``VAD_POLL_INTERVAL_MS`` timer.  The predecessor of this test waited out a
    real-time window and asserted that nothing had been submitted, which was a
    race it usually won rather than a property it verified: it dated from when
    submission required an explicit ``_vad_transcribe`` call, and the Phase-3
    ``BatchCoordinator`` extraction moved that body wholesale into the
    timer-driven ``poll_drain`` (see its docstring).  Submission is therefore
    automatic now, and under load a tick landed inside the observation window
    and failed the gate.

    What is still true, and what this pins, is the gate one level down:
    ``_soft_drain_mic`` returns early when ``drain_to_silence`` yields ``None``
    (batching.py), so a tick with nothing to drain must stay silent no matter
    how many times it fires.
    """
    mock_recorder = _mock_recorder()
    # None == "no silence-bounded window available", the early-return case.
    mock_recorder.drain_to_silence.return_value = None
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()
    submit_calls: list[tuple[str, int]] = []
    app = _app_with_submit_observer(
        transcriber,
        lambda source, audio, elapsed: submit_calls.append((source, elapsed)),
    )

    async with app.run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        if app._batch_timer is not None:
            app._batch_timer.pause()
        await pilot.pause()
        assert app.state is AppState.RECORDING

        # Fire the poll explicitly. Several ticks, so a single unlucky one
        # cannot be the reason this passes.
        for _ in range(5):
            app._on_vad_poll()

        assert submit_calls == [], (
            f"a VAD poll with nothing to drain must not submit: {submit_calls}"
        )
        assert mock_recorder.drain_to_silence.called, (
            "the poll never reached the mic drain, so this proved nothing"
        )


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_mic_drain_diagnostic_is_numeric_and_content_free(
    mock_session_cls, mock_recorder_cls, caplog
) -> None:
    """A successful mic drain exposes only approved numeric VAD fields."""
    mock_recorder = _mock_recorder()
    mock_recorder.drain_to_silence.return_value = (
        np.zeros(16000, dtype=np.float32),
        [0.01] * 10,
    )
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    app = _app_with_submit_observer(
        _mock_transcriber(), lambda _source, _audio, _elapsed: None
    )
    with caplog.at_level(logging.DEBUG, logger="scarecrow.batch_policy"):
        async with app.run_test() as pilot:
            app = pilot.app
            app._start_recording()
            if app._batch_timer is not None:
                app._batch_timer.pause()
            await pilot.pause()
            app._batch.poll_drain(
                app._runtime_capture.resource_view.mic,
                app._runtime_capture.resource_view.system,
                app._elapsed,
            )
            await pilot.pause()

    _assert_mic_vad_diagnostics(caplog, ["submitted"])


# ---------------------------------------------------------------------------
# Speech-ratio gate: low-floor path filtering
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_vad_skips_near_silent_mic_audio(
    mock_session_cls, mock_recorder_cls
) -> None:
    """_vad_transcribe must skip buffers where all chunks are near-silent.

    Regression: low_floor (0.05x threshold) was so permissive that noise
    passed the gate, causing Parakeet to hallucinate on silence.
    """
    mock_recorder = _mock_recorder()
    # All chunk energies well below the low floor (0.15 * 0.003 = 0.00045)
    mock_recorder.drain_to_silence.return_value = (
        np.zeros(16000, dtype=np.float32),
        [0.0001] * 10,  # noise — below low_floor
    )
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()
    submit_calls: list[bool] = []
    app = _app_with_submit_observer(
        transcriber, lambda source, audio, elapsed: submit_calls.append(True)
    )

    async with app.run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        if app._batch_timer is not None:
            app._batch_timer.pause()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        app._batch.poll_drain(
            app._runtime_capture.resource_view.mic,
            app._runtime_capture.resource_view.system,
            app._elapsed,
        )
        await pilot.pause()

        assert len(submit_calls) == 0, (
            "Near-silent audio must be skipped by the speech-ratio gate"
        )


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_vad_low_floor_requires_higher_speech_ratio(
    mock_session_cls, mock_recorder_cls, caplog
) -> None:
    """Low-floor path requires 2x the normal speech ratio (30% not 15%).

    Simulates a phone call: most chunks are below the primary floor
    but above the low floor. With only 20% of chunks having speech
    at the low-floor level, the buffer must be skipped.
    """
    mock_recorder = _mock_recorder()
    # energy_floor = 0.003 * 0.5 = 0.0015
    # low_floor = 0.003 * 0.15 = 0.00045
    # 0 of 10 above energy_floor → falls through to low-floor path
    # 2 of 10 above low_floor (20%) → below 2x ratio (30%) → skip
    energies = [0.001] * 2 + [0.0001] * 8
    mock_recorder.drain_to_silence.return_value = (
        np.zeros(16000, dtype=np.float32),
        energies,
    )
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()
    submit_calls: list[bool] = []
    app = _app_with_submit_observer(
        transcriber, lambda source, audio, elapsed: submit_calls.append(True)
    )

    with caplog.at_level(logging.DEBUG, logger="scarecrow.batch_policy"):
        async with app.run_test() as pilot:
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            app._start_recording()
            if app._batch_timer is not None:
                app._batch_timer.pause()
            await pilot.pause()
            assert app.state is AppState.RECORDING

            app._batch.poll_drain(
                app._runtime_capture.resource_view.mic,
                app._runtime_capture.resource_view.system,
                app._elapsed,
            )
            await pilot.pause()

        assert len(submit_calls) == 0, (
            "Low-floor path must require 2x speech ratio (30%), 20% should not pass"
        )
        assert mock_recorder.drain_to_silence.call_count == 1
        _assert_mic_vad_diagnostics(caplog, ["suppressed"])


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_vad_absolute_energy_floor_suppression_is_diagnostic(
    mock_session_cls, mock_recorder_cls, caplog
) -> None:
    """A primary-ratio pass below the absolute mean floor is diagnosed."""
    mock_recorder = _mock_recorder()
    mock_recorder.drain_to_silence.return_value = (
        np.zeros(16000, dtype=np.float32),
        [0.0016] * 10,
    )
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    submit_calls: list[bool] = []
    app = _app_with_submit_observer(
        _mock_transcriber(), lambda _source, _audio, _elapsed: submit_calls.append(True)
    )
    with caplog.at_level(logging.DEBUG, logger="scarecrow.batch_policy"):
        async with app.run_test() as pilot:
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            app._start_recording()
            if app._batch_timer is not None:
                app._batch_timer.pause()
            await pilot.pause()

            app._batch.poll_drain(
                app._runtime_capture.resource_view.mic,
                app._runtime_capture.resource_view.system,
                app._elapsed,
            )
            await pilot.pause()

        assert submit_calls == []
        assert mock_recorder.drain_to_silence.call_count == 1
        _assert_mic_vad_diagnostics(caplog, ["suppressed"])


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_vad_low_floor_passes_with_sufficient_speech(
    mock_session_cls, mock_recorder_cls, caplog
) -> None:
    """Low-floor path proceeds once VAD_LOW_FLOOR_STREAK consecutive drains
    qualify — a SINGLE qualifying drain no longer submits immediately
    (streak-tightening fix: continuous low-level noise/residual bleed can
    clear this ratio-based gate on every drain, which is indistinguishable
    from real quiet speech at the single-buffer level; see
    ``VAD_LOW_FLOOR_STREAK`` in config.py and
    ``BatchCoordinator._soft_drain_mic``'s accumulator).

    Simulates a phone call with genuine speech: 40% of chunks above the
    low floor, which exceeds the 2x ratio (30%), sustained across an
    explicit VAD_LOW_FLOOR_STREAK=2 override (decoupled from whatever the
    shipped default currently is).
    """
    mock_recorder = _mock_recorder()
    # energy_floor = 0.003 * 0.5 = 0.0015; low_floor = 0.003 * 0.15 = 0.00045.
    # 4 out of 10 chunks (0.001) clear low_floor but NOT energy_floor, so the
    # primary gate fails (speech_ratio 0%) and the low-floor path is entered;
    # low_ratio 40% exceeds the 2x ratio (30%), so the low-floor path passes.
    energies = [0.001] * 4 + [0.0001] * 6
    mock_recorder.drain_to_silence.return_value = (
        np.zeros(16000, dtype=np.float32),
        energies,
    )
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()

    cfg = Config(VAD_LOW_FLOOR_STREAK=2)
    submit_calls: list[bool] = []
    app = _app_with_submit_observer(
        transcriber,
        lambda source, audio, elapsed: submit_calls.append(True),
        cfg=cfg,
    )
    with caplog.at_level(logging.DEBUG, logger="scarecrow.batch_policy"):
        async with app.run_test() as pilot:
            app: ScarecrowApp = pilot.app  # type: ignore[assignment]
            app._start_recording()
            if app._batch_timer is not None:
                app._batch_timer.pause()
            await pilot.pause()
            assert app.state is AppState.RECORDING

            # First qualifying drain: accumulates only, must NOT submit yet.
            app._batch.poll_drain(
                app._runtime_capture.resource_view.mic,
                app._runtime_capture.resource_view.system,
                app._elapsed,
            )
            await pilot.pause()

            assert len(submit_calls) == 0, (
                "A single low-floor-qualifying drain must not submit immediately"
                " — it must accumulate until VAD_LOW_FLOOR_STREAK is reached"
            )

            # Second consecutive qualifying drain completes the overridden
            # streak (VAD_LOW_FLOOR_STREAK=2) and submits the accumulated audio.
            app._batch.poll_drain(
                app._runtime_capture.resource_view.mic,
                app._runtime_capture.resource_view.system,
                app._elapsed,
            )
            await pilot.pause()

        assert len(submit_calls) == 1, (
            "Low-floor path must proceed once the streak reaches "
            "VAD_LOW_FLOOR_STREAK consecutive qualifying drains"
        )
        assert mock_recorder.drain_to_silence.call_count == 2
        _assert_mic_vad_diagnostics(caplog, ["pending_low_floor_streak", "submitted"])


# ---------------------------------------------------------------------------
# M1: All-silent buffer must not accumulate — drain_to_silence discards it
# ---------------------------------------------------------------------------


def test_all_silent_buffer_does_not_accumulate(tmp_path: Path) -> None:
    """drain_to_silence must return None and clear buffer when all chunks are silent.

    Regression: silence_end == 0 (buffer starts with silence) previously
    skipped the drain because the guard was `silence_end > 0`, causing the
    buffer to accumulate for up to 30 seconds before a hard drain.
    """
    from unittest.mock import MagicMock, patch

    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    cfg = Config(
        SAMPLE_RATE=16000,
        RECORDING_SAMPLE_RATE=16000,
        VAD_MIN_SILENCE_MS=750,
    )
    with patch.dict(
        "sys.modules", {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    ):
        recorder = AudioRecorder(tmp_path / "audio.wav", sample_rate=16000, cfg=cfg)

    # Inject all-silent chunks (> 0.75s so the VAD_MIN_SILENCE_MS guard passes)
    # At 16kHz with 1600-sample chunks, 8 chunks = 0.8s
    silent_chunk = np.zeros((1600, 1), dtype="int16")
    with recorder._buffer_lock:
        for _ in range(8):
            recorder._audio_chunks.append(silent_chunk.copy())
            recorder._chunk_energies.append(0.0)

    result = recorder.drain_to_silence()

    # All-silent buffer must be discarded (not sent to transcriber)
    assert result is None, "All-silent buffer must return None"
    with recorder._buffer_lock:
        assert len(recorder._audio_chunks) == 0, "Buffer must be cleared"
        assert len(recorder._chunk_energies) == 0


# ---------------------------------------------------------------------------
# JSONL timestamp standardization: all events must have timestamp + elapsed
# ---------------------------------------------------------------------------


async def test_transcript_event_has_timestamp_and_elapsed(tmp_path: Path) -> None:
    """transcript events written by _record_transcript must include both
    an ISO 8601 timestamp field and an elapsed field."""
    import json
    import re

    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        app._elapsed = 42
        app._last_divider_elapsed = -999  # force a divider first time
        app._append_transcript("test transcript text")
        await pilot.pause()

    events = [
        json.loads(line)
        for line in real_session.transcript_path.read_text().splitlines()
    ]
    transcript_events = [e for e in events if e.get("type") == "transcript"]
    assert transcript_events, "Expected at least one transcript event"
    ev = transcript_events[0]
    assert "elapsed" in ev, "transcript event must have 'elapsed' field"
    assert "timestamp" in ev, "transcript event must have 'timestamp' field"
    pattern = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$"
    assert re.match(pattern, ev["timestamp"]), (
        f"transcript timestamp {ev['timestamp']!r} does not match ISO 8601"
    )


async def test_divider_event_has_timestamp_and_elapsed(tmp_path: Path) -> None:
    """divider events must include both an ISO 8601 timestamp field and elapsed."""
    import json
    import re

    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        app._elapsed = 10
        app._last_divider_elapsed = -999  # force a divider
        app._append_transcript("divider test")
        await pilot.pause()

    events = [
        json.loads(line)
        for line in real_session.transcript_path.read_text().splitlines()
    ]
    divider_events = [e for e in events if e.get("type") == "divider"]
    assert divider_events, "Expected at least one divider event"
    ev = divider_events[0]
    assert "elapsed" in ev, "divider event must have 'elapsed' field"
    assert "timestamp" in ev, "divider event must have 'timestamp' field"
    pattern = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$"
    assert re.match(pattern, ev["timestamp"]), (
        f"divider timestamp {ev['timestamp']!r} does not match ISO 8601"
    )


async def test_pause_event_has_timestamp_and_elapsed(tmp_path: Path) -> None:
    """pause events must include both an ISO 8601 timestamp field and elapsed."""
    import json
    import re

    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        app._elapsed = 77
        app.state = AppState.RECORDING
        app._write_pause_marker()
        await pilot.pause()

    events = [
        json.loads(line)
        for line in real_session.transcript_path.read_text().splitlines()
    ]
    pause_events = [e for e in events if e.get("type") == "pause"]
    assert pause_events, "Expected at least one pause event"
    ev = pause_events[0]
    assert "elapsed" in ev, "pause event must have 'elapsed' field"
    assert "timestamp" in ev, "pause event must have 'timestamp' field"
    pattern = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$"
    assert re.match(pattern, ev["timestamp"]), (
        f"pause timestamp {ev['timestamp']!r} does not match ISO 8601"
    )


async def test_warning_event_has_timestamp_and_elapsed(tmp_path: Path) -> None:
    """warning events must include both an ISO 8601 timestamp field and elapsed."""
    import json
    import re

    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        app._elapsed = 30
        app._warn_transcript("test warning message")
        await pilot.pause()

    events = [
        json.loads(line)
        for line in real_session.transcript_path.read_text().splitlines()
    ]
    warning_events = [e for e in events if e.get("type") == "warning"]
    assert warning_events, "Expected at least one warning event"
    ev = warning_events[0]
    assert "elapsed" in ev, "warning event must have 'elapsed' field"
    assert "timestamp" in ev, "warning event must have 'timestamp' field"
    pattern = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$"
    assert re.match(pattern, ev["timestamp"]), (
        f"warning timestamp {ev['timestamp']!r} does not match ISO 8601"
    )


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_resume_event_written_on_unpause(
    mock_session_cls, mock_recorder_cls, tmp_path: Path
) -> None:
    """Pressing Ctrl+P to resume from PAUSED must write a resume event to the
    transcript with both an ISO 8601 timestamp and an elapsed field."""
    import json
    import re

    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session_cls.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        # Keep the real runtime transition while directing marker writes to the
        # session whose JSONL is inspected below.
        app._runtime_capture.update_resources(session=real_session)
        app._elapsed = 120

        app.action_pause()
        await pilot.pause()
        assert app.state is AppState.PAUSED

        app.action_pause()
        await pilot.pause()

        assert app.state is AppState.RECORDING

    events = [
        json.loads(line)
        for line in real_session.transcript_path.read_text().splitlines()
    ]
    resume_events = [e for e in events if e.get("type") == "resume"]
    assert resume_events, "Expected a resume event after unpausing"
    ev = resume_events[0]
    assert "elapsed" in ev, "resume event must have 'elapsed' field"
    assert ev["elapsed"] == 120
    assert "timestamp" in ev, "resume event must have 'timestamp' field"
    pattern = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$"
    assert re.match(pattern, ev["timestamp"]), (
        f"resume timestamp {ev['timestamp']!r} does not match ISO 8601"
    )


async def test_resume_marker_written_to_view(tmp_path: Path) -> None:
    """Unpausing must register a 'Recording resumed' banner in the TwoColumnView.

    Regression test: before the fix, the resume path only wrote the session
    event but never appended the visual marker to the transcript display.
    """
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        banners_before = len(app._view._banners)

        app._runtime_capture.update_resources(session=real_session)
        app._elapsed = 90
        app.state = AppState.PAUSED
        app._write_resume_marker()
        await pilot.pause()

    new_banners = app._view._banners[banners_before:]
    assert any("Recording resumed" in b.text for b in new_banners), (
        "Expected a 'Recording resumed' banner in TwoColumnView after"
        " _write_resume_marker()"
    )

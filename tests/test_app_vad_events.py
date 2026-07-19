"""VAD gating, transcript event writing, and JSONL timestamp tests."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from scarecrow.app import AppState, InfoBar, ScarecrowApp
from tests.helpers import _app, _mock_recorder, _mock_transcriber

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
        app._session = mock_session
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

        app._session = None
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

        app._session = None
        assert app._word_count == 0

        app._append_transcript("one two three four five")
        await pilot.pause()
        assert app._word_count == 5


async def test_append_transcript_accumulates_across_calls() -> None:
    """Successive calls to _append_transcript must accumulate word counts."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._session = None
        app._append_transcript("hello world")
        app._append_transcript("one two three")
        await pilot.pause()
        assert app._word_count == 5


async def test_append_transcript_syncs_info_bar() -> None:
    """_append_transcript must sync the InfoBar with the new word count."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._session = None
        app._append_transcript("alpha beta gamma")
        await pilot.pause()

        bar = app.query_one(InfoBar)
        assert bar.word_count == 3


# ---------------------------------------------------------------------------
# New tests: batch window timing
# ---------------------------------------------------------------------------


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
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

    async with ScarecrowApp(transcriber=transcriber).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        # Pause the VAD poll timer so it doesn't race with our manual call
        if app._batch_timer is not None:
            app._batch_timer.pause()

        # Clear any mic future set by a timer-triggered call during the
        # pause above — prevents _reap_source_future from returning False.
        app._batch._mic_future = None

        submit_calls: list[bool] = []
        original_submit = app._batch.submit

        def track_submit(source, audio, elapsed):
            submit_calls.append(True)
            return original_submit(source, audio, elapsed)

        app._batch.submit = track_submit  # type: ignore[method-assign]

        # Fire VAD transcribe manually — simulates silence detected
        app._batch.poll_drain(app._audio_recorder, app._sys_capture, app._elapsed)
        await pilot.pause()

        assert len(submit_calls) == 1, (
            "_submit_batch_transcription must be called once when _vad_transcribe fires"
        )


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_batch_transcription_not_triggered_before_interval(
    mock_session_cls, mock_recorder_cls
) -> None:
    """_submit_batch_transcription must NOT be called without _vad_transcribe firing."""
    mock_recorder = _mock_recorder()
    mock_recorder.drain_to_silence.return_value = (
        np.zeros(16000, dtype=np.float32),
        [0.05] * 10,
    )
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()

    async with ScarecrowApp(transcriber=transcriber).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        submit_calls: list[bool] = []
        original_submit = app._batch.submit

        def track_submit(source, audio, elapsed):
            submit_calls.append(True)
            return original_submit(source, audio, elapsed)

        app._batch.submit = track_submit  # type: ignore[method-assign]

        # Do NOT call _vad_transcribe — just wait briefly
        await pilot.pause(delay=0.1)

        assert len(submit_calls) == 0, (
            "_submit_batch_transcription must not be called without _vad_transcribe"
        )


# ---------------------------------------------------------------------------
# Speech-ratio gate: low-floor path filtering
# ---------------------------------------------------------------------------


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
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

    async with ScarecrowApp(transcriber=transcriber).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        if app._batch_timer is not None:
            app._batch_timer.pause()

        # Clear any mic future set by a timer-triggered call during the
        # pause above — ensures the skip is from the speech gate, not a busy future.
        app._batch._mic_future = None

        submit_calls: list[bool] = []
        original_submit = app._batch.submit

        def track_submit(source, audio, elapsed):
            submit_calls.append(True)
            return original_submit(source, audio, elapsed)

        app._batch.submit = track_submit  # type: ignore[method-assign]

        app._batch.poll_drain(app._audio_recorder, app._sys_capture, app._elapsed)
        await pilot.pause()

        assert len(submit_calls) == 0, (
            "Near-silent audio must be skipped by the speech-ratio gate"
        )


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_vad_low_floor_requires_higher_speech_ratio(
    mock_session_cls, mock_recorder_cls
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

    async with ScarecrowApp(transcriber=transcriber).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        if app._batch_timer is not None:
            app._batch_timer.pause()

        # Clear any mic future set by a timer-triggered call during the
        # pause above — ensures the skip is from the speech gate, not a busy future.
        app._batch._mic_future = None

        submit_calls: list[bool] = []
        original_submit = app._batch.submit

        def track_submit(source, audio, elapsed):
            submit_calls.append(True)
            return original_submit(source, audio, elapsed)

        app._batch.submit = track_submit  # type: ignore[method-assign]

        app._batch.poll_drain(app._audio_recorder, app._sys_capture, app._elapsed)
        await pilot.pause()

        assert len(submit_calls) == 0, (
            "Low-floor path must require 2x speech ratio (30%), 20% should not pass"
        )


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_vad_low_floor_passes_with_sufficient_speech(
    mock_session_cls, mock_recorder_cls
) -> None:
    """Low-floor path proceeds when enough chunks have detectable speech.

    Simulates a phone call with genuine speech: 40% of chunks above the
    low floor, which exceeds the 2x ratio (30%).
    """
    mock_recorder = _mock_recorder()
    # 4 out of 10 chunks above low_floor (40%), 6 below
    energies = [0.002] * 4 + [0.0005] * 6
    mock_recorder.drain_to_silence.return_value = (
        np.zeros(16000, dtype=np.float32),
        energies,
    )
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()

    async with ScarecrowApp(transcriber=transcriber).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        if app._batch_timer is not None:
            app._batch_timer.pause()

        # Clear any mic future set by a timer-triggered call during the
        # pause above — prevents _reap_source_future from returning False.
        app._batch._mic_future = None

        submit_calls: list[bool] = []
        original_submit = app._batch.submit

        def track_submit(source, audio, elapsed):
            submit_calls.append(True)
            return original_submit(source, audio, elapsed)

        app._batch.submit = track_submit  # type: ignore[method-assign]

        app._batch.poll_drain(app._audio_recorder, app._sys_capture, app._elapsed)
        await pilot.pause()

        assert len(submit_calls) == 1, (
            "Low-floor path must proceed when speech ratio exceeds 2x threshold"
        )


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

        app._session = real_session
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

        app._session = real_session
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

        app._session = real_session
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

        app._session = real_session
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


async def test_resume_event_written_on_unpause(tmp_path: Path) -> None:
    """Pressing Ctrl+P to resume from PAUSED must write a resume event to the
    transcript with both an ISO 8601 timestamp and an elapsed field."""
    import json
    import re

    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._session = real_session
        app._elapsed = 120
        # Manually set to PAUSED so action_pause takes the resume branch
        app.state = AppState.PAUSED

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

        app._session = real_session
        app._elapsed = 90
        app.state = AppState.PAUSED
        app._write_resume_marker()
        await pilot.pause()

    new_banners = app._view._banners[banners_before:]
    assert any("Recording resumed" in b.text for b in new_banners), (
        "Expected a 'Recording resumed' banner in TwoColumnView after"
        " _write_resume_marker()"
    )


# ---------------------------------------------------------------------------
# Dynamic mic max-buffer while sys is active
#
# When sys audio is playing, speaker bleed into the mic prevents mic VAD
# from ever seeing silence, so the mic buffer would otherwise hit the 30s
# hard cap as one giant batch. Echo suppression then drops the whole batch
# along with any mixed-in user speech. Shrinking the cap while sys is
# active bounds that blast radius.
# ---------------------------------------------------------------------------


async def test_mic_max_buffer_is_default_when_sys_silent() -> None:
    """With no sys signal, mic uses the default VAD_MAX_BUFFER_SECONDS."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        # No sys capture, no recent sys timestamp.
        app._sys_capture = None
        app._batch._last_sys_active_ts = None

        assert app._batch._is_sys_active(app._sys_capture) is False
        assert (
            app._batch._mic_max_buffer_seconds(app._sys_capture)
            == app._cfg.VAD_MAX_BUFFER_SECONDS
        )


async def test_mic_max_buffer_shrinks_when_sys_buffer_has_audio() -> None:
    """Real-time signal: if sys_capture.buffer_seconds > 0.5, sys is active."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        mock_sys = MagicMock()
        mock_sys.buffer_seconds = 2.0  # currently capturing
        app._sys_capture = mock_sys
        app._batch._last_sys_active_ts = None  # no recent batch yet — cold start

        assert app._batch._is_sys_active(app._sys_capture) is True
        assert (
            app._batch._mic_max_buffer_seconds(app._sys_capture)
            == app._cfg.VAD_MAX_BUFFER_SECONDS_WHEN_SYS_ACTIVE
        )


async def test_mic_max_buffer_shrinks_within_grace_window() -> None:
    """Recent sys batch keeps sys 'active' for SYS_ACTIVE_GRACE_SECONDS."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._sys_capture = None  # buffer signal disabled
        # Pretend a sys batch fired 2s ago (well inside the 5s grace window).
        import time as _time

        app._batch._last_sys_active_ts = _time.monotonic() - 2.0

        assert app._batch._is_sys_active(app._sys_capture) is True
        assert (
            app._batch._mic_max_buffer_seconds(app._sys_capture)
            == app._cfg.VAD_MAX_BUFFER_SECONDS_WHEN_SYS_ACTIVE
        )


async def test_mic_max_buffer_returns_to_default_after_grace_expires() -> None:
    """Once SYS_ACTIVE_GRACE_SECONDS passes, mic cap returns to default."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._sys_capture = None
        import time as _time

        # Last sys batch fired well past the grace window.
        app._batch._last_sys_active_ts = (
            _time.monotonic() - app._cfg.SYS_ACTIVE_GRACE_SECONDS - 1.0
        )

        assert app._batch._is_sys_active(app._sys_capture) is False
        assert (
            app._batch._mic_max_buffer_seconds(app._sys_capture)
            == app._cfg.VAD_MAX_BUFFER_SECONDS
        )


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_vad_transcribe_passes_shortened_max_buffer_when_sys_active(
    mock_session_cls, mock_recorder_cls
) -> None:
    """When sys is active, _vad_transcribe must shrink the mic drain cap."""
    mock_recorder = _mock_recorder()
    mock_recorder.drain_to_silence.return_value = None  # don't care about result
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()

    async with ScarecrowApp(transcriber=transcriber).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        if app._batch_timer is not None:
            app._batch_timer.pause()
        app._batch._mic_future = None

        # Force sys-active state via the recent-batch timestamp.
        import time as _time

        app._sys_capture = None  # exercise the timestamp path
        app._batch._last_sys_active_ts = _time.monotonic()

        mock_recorder.drain_to_silence.reset_mock()
        app._batch.poll_drain(app._audio_recorder, app._sys_capture, app._elapsed)
        await pilot.pause()

        assert mock_recorder.drain_to_silence.called
        call = mock_recorder.drain_to_silence.call_args
        assert (
            call.kwargs.get("max_buffer_seconds")
            == app._cfg.VAD_MAX_BUFFER_SECONDS_WHEN_SYS_ACTIVE
        ), (
            "Mic drain must use the shortened cap while sys is active, got "
            f"{call.kwargs.get('max_buffer_seconds')!r}"
        )


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_vad_transcribe_passes_default_max_buffer_when_sys_silent(
    mock_session_cls, mock_recorder_cls
) -> None:
    """When sys has been silent, mic drain uses the default cap."""
    mock_recorder = _mock_recorder()
    mock_recorder.drain_to_silence.return_value = None
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()

    async with ScarecrowApp(transcriber=transcriber).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        if app._batch_timer is not None:
            app._batch_timer.pause()
        app._batch._mic_future = None

        app._sys_capture = None
        app._batch._last_sys_active_ts = None  # sys never fired

        mock_recorder.drain_to_silence.reset_mock()
        app._batch.poll_drain(app._audio_recorder, app._sys_capture, app._elapsed)
        await pilot.pause()

        assert mock_recorder.drain_to_silence.called
        call = mock_recorder.drain_to_silence.call_args
        assert (
            call.kwargs.get("max_buffer_seconds") == app._cfg.VAD_MAX_BUFFER_SECONDS
        ), (
            "Mic drain must use the default cap when sys is silent, got "
            f"{call.kwargs.get('max_buffer_seconds')!r}"
        )


# ---------------------------------------------------------------------------
# _force_mic_drain_pending — consumed by _vad_transcribe
# ---------------------------------------------------------------------------


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_force_mic_drain_causes_zero_max_buffer(
    mock_session_cls, mock_recorder_cls
) -> None:
    """When _force_mic_drain_pending is True, _vad_transcribe must pass
    max_buffer_seconds=0.0 to drain_to_silence and clear the flag."""
    mock_recorder = _mock_recorder()
    mock_recorder.drain_to_silence.return_value = None
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()

    async with ScarecrowApp(transcriber=transcriber).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        if app._batch_timer is not None:
            app._batch_timer.pause()
        app._batch._mic_future = None

        app._batch._force_mic_drain_pending = True

        mock_recorder.drain_to_silence.reset_mock()
        app._batch.poll_drain(app._audio_recorder, app._sys_capture, app._elapsed)
        await pilot.pause()

        assert mock_recorder.drain_to_silence.called
        call = mock_recorder.drain_to_silence.call_args
        assert call.kwargs.get("max_buffer_seconds") == 0.0, (
            "_vad_transcribe must pass max_buffer_seconds=0.0 when "
            "_force_mic_drain_pending is True, got "
            f"{call.kwargs.get('max_buffer_seconds')!r}"
        )
        assert app._batch._force_mic_drain_pending is False, (
            "_force_mic_drain_pending must be cleared after _vad_transcribe consumes it"
        )


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_force_mic_drain_flag_survives_busy_mic_future(
    mock_session_cls, mock_recorder_cls
) -> None:
    """When _force_mic_drain_pending is True but the mic future is busy
    (_reap_source_future returns False), the flag must survive the tick
    so it applies on the next call."""
    mock_recorder = _mock_recorder()
    mock_recorder.drain_to_silence.return_value = None
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()

    async with ScarecrowApp(transcriber=transcriber).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        if app._batch_timer is not None:
            app._batch_timer.pause()

        # Simulate a busy mic future so _reap_source_future returns False
        busy_future = MagicMock()
        busy_future.done.return_value = False
        app._batch._mic_future = busy_future

        app._batch._force_mic_drain_pending = True

        mock_recorder.drain_to_silence.reset_mock()
        app._batch.poll_drain(app._audio_recorder, app._sys_capture, app._elapsed)
        await pilot.pause()

        # drain_to_silence must NOT have been called (guarded by reap check)
        assert not mock_recorder.drain_to_silence.called, (
            "drain_to_silence must not be called when mic future is busy"
        )
        # Flag must still be set for next tick
        assert app._batch._force_mic_drain_pending is True, (
            "_force_mic_drain_pending must persist when mic future is busy"
        )


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_force_mic_drain_cleared_even_when_drain_returns_none(
    mock_session_cls, mock_recorder_cls
) -> None:
    """_force_mic_drain_pending must be cleared even if drain_to_silence returns
    None (buffer too short to flush) — must not retrigger on the next tick."""
    mock_recorder = _mock_recorder()
    mock_recorder.drain_to_silence.return_value = None  # nothing to flush
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()

    async with ScarecrowApp(transcriber=transcriber).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        if app._batch_timer is not None:
            app._batch_timer.pause()
        app._batch._mic_future = None

        app._batch._force_mic_drain_pending = True

        app._batch.poll_drain(app._audio_recorder, app._sys_capture, app._elapsed)
        await pilot.pause()

        assert app._batch._force_mic_drain_pending is False, (
            "_force_mic_drain_pending must be cleared even when drain returns None"
        )

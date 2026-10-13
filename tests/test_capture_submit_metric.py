"""Float capture-submit timings on the slow-capture WARNING and DEBUG line.

Synthetic audio and a fake clock only. ``poll_to_submit``, ``poll_gap`` and
``held_s`` are measured on the coordinator clock; ``prev_drain_kind`` names the
drain that last advanced the source's window stamp, including drains that
submit nothing. The instrumentation must not change the threshold or what is
submitted.
"""

from __future__ import annotations

import logging
import re
import time

import numpy as np
import pytest

from scarecrow.batch_jobs import _SLOW_CAPTURE_SUBMIT
from scarecrow.batching import BatchCoordinator
from tests.test_batching import FakeRecorder, _bindings, _wait_pending

RATE = 16000
SILENCE = np.zeros(int(1.25 * RATE), dtype=np.float32)  # one 1.25 s silence drain
SPEECH = np.full(RATE // 2, 0.1, dtype=np.float32)
SILENT_ENERGIES = [0.0] * 10
SPEECH_ENERGIES = [0.05] * 10
LOW_FLOOR_ENERGIES = [0.001] * 10  # clears only the low-floor streak gate
FIELD = re.compile(r"(\w+)=(\S+)")


class FakeClock:
    """Settable coordinator clock; a drain may advance it to model its cost."""

    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class TimedRecorder(FakeRecorder):
    """Recorder double whose drain takes a fixed amount of clock time."""

    def __init__(self, clock: FakeClock, cost: float) -> None:
        super().__init__()
        self.clock = clock
        self.cost = cost

    def drain_to_silence(self, **kwargs):
        self.clock.now += self.cost
        return super().drain_to_silence(**kwargs)


def _records(caplog, prefix: str, level: int) -> list[dict[str, str]]:
    return [
        dict(FIELD.findall(record.getMessage()))
        for record in caplog.records
        if record.levelno == level and record.getMessage().startswith(prefix)
    ]


def _poll(coordinator, mic, clock, at, live_elapsed, drained):
    clock.now = at
    mic.drain_to_silence_result = drained
    coordinator._impl._note_live_elapsed(live_elapsed)
    coordinator.poll_drain(mic, None, live_elapsed)
    _wait_pending(coordinator)  # the mic slot is free for the next drain


def _run(live_elapsed: int, *, neutralize: bool = False):
    """One silent 1.25 s drain that submits nothing, then a speech submit."""
    bindings, _, _, _, _, submissions = _bindings()
    coordinator = BatchCoordinator(bindings)
    clock = FakeClock(100.0)
    coordinator._impl._monotonic = clock
    if neutralize:
        # The pre-instrumentation baseline: no window marks are recorded.
        coordinator._impl._mark_window_advance = lambda *_: None
    mic = TimedRecorder(clock, cost=0.02)
    _poll(coordinator, mic, clock, 100.0, 10, (SILENCE, SILENT_ENERGIES))
    assert submissions == []  # the silence drain submitted nothing
    _poll(coordinator, mic, clock, 100.15, live_elapsed, (SPEECH, SPEECH_ENERGIES))
    coordinator._impl._monotonic = time.monotonic
    _wait_pending(coordinator)
    calls = list(bindings.transcriber.calls)
    coordinator.shutdown(wait=True)
    return submissions, calls


def test_empty_drain_then_submit_emits_float_timings_and_its_kind(caplog):
    caplog.set_level(logging.DEBUG, logger="scarecrow.batch_jobs")
    _run(live_elapsed=12)

    debug = _records(caplog, "capture_submit ", logging.DEBUG)
    warning = _records(caplog, "Slow capture buffering", logging.WARNING)
    assert len(debug) == 1 and len(warning) == 1
    for fields in (debug[0], warning[0]):
        assert fields["source"] == "mic"
        assert fields["prev_drain_kind"] == "low_speech"
        for name in ("poll_to_submit", "poll_gap", "held_s"):
            assert re.fullmatch(r"\d+\.\d{3}", fields[name]), name
        assert float(fields["poll_to_submit"]) == pytest.approx(0.02, abs=1e-3)
        assert float(fields["poll_gap"]) == pytest.approx(0.15, abs=1e-3)
        # From the silence drain's advance (poll at 100.0) to the submit (100.17).
        assert float(fields["held_s"]) == pytest.approx(0.17, abs=1e-3)


def test_threshold_and_submitted_audio_match_the_baseline(caplog):
    assert _SLOW_CAPTURE_SUBMIT == 1.0
    caplog.set_level(logging.WARNING, logger="scarecrow.batch_jobs")
    submissions, calls = _run(live_elapsed=12)
    baseline_submissions, baseline_calls = _run(live_elapsed=12, neutralize=True)

    # Original fields, order and integer arithmetic are unchanged:
    # 0.02 s poll latency + (12 - 10) s - 0.5 s of audio = 1.52 s.
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("Slow capture buffering")
    ]
    assert len(warnings) == 2
    assert all(
        message.startswith(
            "Slow capture buffering before STT submit: source=mic "
            "window_elapsed=10 live_elapsed=12 capture_to_submit=1.520s "
            "audio_seconds=0.500 "
        )
        for message in warnings
    )
    for observed in (submissions, baseline_submissions):
        assert [(source, elapsed) for source, _, elapsed in observed] == [("mic", 10)]
        assert np.array_equal(observed[0][1], SPEECH)
    for observed in (calls, baseline_calls):
        assert [call["batch_elapsed"] for call in observed] == [10]
        assert np.array_equal(observed[0]["audio"], SPEECH)

    caplog.clear()
    _run(live_elapsed=11)  # 0.52 s: below the unchanged 1.0 s threshold
    assert not any(
        record.getMessage().startswith("Slow capture buffering")
        for record in caplog.records
    )


def test_low_floor_streak_submit_is_timed_from_the_streak_window_start(caplog):
    caplog.set_level(logging.DEBUG, logger="scarecrow.batch_jobs")
    bindings, _, _, _, _, submissions = _bindings()
    coordinator = BatchCoordinator(bindings)
    streak = bindings.cfg.VAD_LOW_FLOOR_STREAK
    clock = FakeClock(50.0)
    coordinator._impl._monotonic = clock
    mic = TimedRecorder(clock, cost=0.0)
    _poll(coordinator, mic, clock, 50.0, 5, (SPEECH, SPEECH_ENERGIES))
    for index in range(streak):
        _poll(
            coordinator,
            mic,
            clock,
            51.0 + index,
            6 + index,
            (SPEECH, LOW_FLOOR_ENERGIES),
        )
    coordinator._impl._monotonic = time.monotonic
    _wait_pending(coordinator)
    coordinator.shutdown(wait=True)

    assert [elapsed for _, _, elapsed in submissions] == [0, 5]
    streak_submit = _records(caplog, "capture_submit ", logging.DEBUG)[-1]
    # The streak's window began at the first submit's advance (poll at 50.0),
    # not at its last streak drain.
    assert streak_submit["prev_drain_kind"] == "submit"
    assert float(streak_submit["held_s"]) == pytest.approx(streak, abs=1e-3)


def test_sys_low_speech_drain_names_the_next_sys_submit(caplog):
    caplog.set_level(logging.DEBUG, logger="scarecrow.batch_jobs")
    bindings, _, _, _, _, submissions = _bindings(mic_muted=lambda: True)
    coordinator = BatchCoordinator(bindings)
    clock = FakeClock(10.0)
    coordinator._impl._monotonic = clock
    sys_cap = TimedRecorder(clock, cost=0.0)
    idle_mic = FakeRecorder()
    for at, elapsed, energies in ((10.0, 3, SILENT_ENERGIES), (10.5, 3, [0.5] * 10)):
        clock.now = at
        sys_cap.drain_to_silence_result = (SPEECH, energies)
        coordinator._impl._note_live_elapsed(elapsed)
        coordinator.poll_drain(idle_mic, sys_cap, elapsed)
        _wait_pending(coordinator)
    coordinator._impl._monotonic = time.monotonic
    _wait_pending(coordinator)
    coordinator.shutdown(wait=True)

    assert [(source, elapsed) for source, _, elapsed in submissions] == [("sys", 3)]
    fields = _records(caplog, "capture_submit ", logging.DEBUG)[-1]
    assert fields["source"] == "sys" and fields["prev_drain_kind"] == "low_speech"
    assert float(fields["held_s"]) == pytest.approx(0.5, abs=1e-3)


def test_first_submit_without_a_prior_poll_or_advance_reports_nan(caplog):
    caplog.set_level(logging.DEBUG, logger="scarecrow.batch_jobs")
    bindings, *_ = _bindings()
    coordinator = BatchCoordinator(bindings)
    coordinator._impl._observe_submission("mic", SPEECH, 0)
    coordinator.shutdown(wait=True)

    fields = _records(caplog, "capture_submit ", logging.DEBUG)[-1]
    assert fields["prev_drain_kind"] == "none"
    for name in ("poll_to_submit", "poll_gap", "held_s"):
        assert fields[name] == "nan"

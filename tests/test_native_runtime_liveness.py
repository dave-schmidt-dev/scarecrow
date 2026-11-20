"""
Liveness-monitor reporting: first-frame, stall, resume, and disk-failure detection.
"""

from __future__ import annotations

import pytest

from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    ScarecrowHeadlessCaptureOwner,
)
from tests._native_runtime_support import _HeadlessResource


class _FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _ProgressResource(_HeadlessResource):
    def __init__(self, clock: _FakeClock) -> None:
        super().__init__()
        self.capture_progress = {
            "started_at": clock(),
            "first_frame_at": 0.0,
            "last_frame_at": 0.0,
            "frame_count": 0,
            "last_write_at": 0.0,
            "write_count": 0,
            "write_failed": False,
        }


@pytest.fixture()
def liveness_fixture():
    clock = _FakeClock()
    events: list = []
    owner = ScarecrowHeadlessCaptureOwner(
        monotonic_clock=clock,
        sys_audio=False,
    )
    RuntimeCoordinator(capture=owner, event_sink=events.append)
    owner._recording = True
    owner._started_at = clock()
    owner._aec_liveness_started_at = clock()
    owner._audio_recorder = _ProgressResource(clock)
    return clock, owner, events


def _liveness_messages(events: list) -> list[str]:
    return [
        str(event.payload["message"])
        for event in events
        if event.name in {EventName.WARNING, EventName.ERROR}
    ]


def test_liveness_reports_no_first_frame_after_warmup(liveness_fixture) -> None:
    clock, owner, events = liveness_fixture
    clock.advance(9.9)
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == []

    clock.advance(0.1)
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == [
        "Capture failure: mic delivered no frames within 10s"
    ]


def test_liveness_reports_mid_session_stall_and_rearms_replacement(
    liveness_fixture,
) -> None:
    clock, owner, events = liveness_fixture
    progress = owner._audio_recorder.capture_progress
    progress.update(
        first_frame_at=clock(),
        last_frame_at=clock(),
        frame_count=1,
        last_write_at=clock(),
        write_count=1,
    )
    clock.advance(2.0)
    owner._monitor_capture_liveness()
    assert "Capture failure: mic frames stalled for 2s" in _liveness_messages(events)

    owner._audio_recorder = _ProgressResource(clock)
    owner._monitor_capture_liveness()
    assert len(_liveness_messages(events)) == 1
    clock.advance(10.0)
    owner._monitor_capture_liveness()
    assert (
        _liveness_messages(events).count(
            "Capture failure: mic delivered no frames within 10s"
        )
        == 1
    )


def test_liveness_resume_rearms_startup_grace(liveness_fixture) -> None:
    clock, owner, events = liveness_fixture
    clock.advance(10.0)
    owner._monitor_capture_liveness()
    assert len(_liveness_messages(events)) == 1

    owner._paused = True
    owner._elapsed = 10
    outcome = owner._runtime.dispatch_capture_operation(
        OperationKind.RESUME,
        lambda _token: owner.resume(),
        operation_id="liveness-grace-resume",
    ).wait(1)
    assert outcome.ok, outcome.error
    owner._monitor_capture_liveness()
    assert len(_liveness_messages(events)) == 1

    clock.advance(10.0)
    owner._monitor_capture_liveness()
    assert len(_liveness_messages(events)) == 2


def test_liveness_uses_frames_not_energy_and_suppresses_pause_and_mute(
    liveness_fixture,
) -> None:
    clock, owner, events = liveness_fixture
    progress = owner._audio_recorder.capture_progress
    progress.update(
        first_frame_at=clock(),
        last_frame_at=clock(),
        frame_count=4,
        last_write_at=clock(),
        write_count=4,
    )
    owner._audio_recorder.peak_level = 0.0
    clock.advance(1.0)
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == []

    owner._paused = True
    clock.advance(20.0)
    owner._monitor_capture_liveness()
    owner._paused = False
    owner._mic_muted = True
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == []


def test_liveness_reports_writer_stall_while_callbacks_continue(
    liveness_fixture,
) -> None:
    clock, owner, events = liveness_fixture
    progress = owner._audio_recorder.capture_progress
    progress.update(
        first_frame_at=clock(),
        last_frame_at=clock() + 4.0,
        frame_count=8,
        last_write_at=clock(),
        write_count=1,
    )
    clock.advance(4.0)
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == [
        "Archive failure: mic writer made no progress for 4s"
    ]


def test_liveness_reports_disk_failure_distinctly(liveness_fixture) -> None:
    _clock, owner, events = liveness_fixture
    owner._audio_recorder.capture_progress["write_failed"] = True
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == [
        "Archive failure: mic audio file write failed"
    ]


def test_liveness_reports_aec_only_loss_while_raw_capture_is_healthy(
    liveness_fixture,
) -> None:
    clock, owner, events = liveness_fixture
    owner._audio_recorder.capture_progress.update(
        first_frame_at=clock(),
        last_frame_at=clock(),
        frame_count=1,
        last_write_at=clock(),
        write_count=1,
    )
    owner._aec_capture = _HeadlessResource()
    owner._aec_capture.seconds_since_last_callback = 2.0
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == [
        "AEC degraded: cleaned microphone frames stalled; continuing with raw mic"
    ]


@pytest.mark.parametrize("system_present", [False, True])
def test_idle_system_start_does_not_report_aec_failure(
    liveness_fixture, system_present
) -> None:
    clock, owner, events = liveness_fixture
    owner._aec_capture = _HeadlessResource(alive=False)
    if system_present:
        owner._sys_capture = _ProgressResource(clock)
    clock.advance(60.0)
    owner._audio_recorder.capture_progress.update(
        first_frame_at=clock(),
        last_frame_at=clock(),
        frame_count=1,
        last_write_at=clock(),
        write_count=1,
    )
    owner._monitor_capture_liveness()
    assert not any("AEC degraded" in message for message in _liveness_messages(events))
    assert owner._raw_mic_healthy is True
    if system_present:
        assert (
            "Capture failure: sys delivered no frames within 10s"
            in _liveness_messages(events)
        )


def test_quiet_resume_does_not_report_aec_failure(liveness_fixture) -> None:
    """After Resume the capture is alive with no callback and no reference."""
    clock, owner, events = liveness_fixture
    owner._aec_capture = _HeadlessResource()
    owner._aec_capture.has_received_callback = False
    owner._sys_capture = _ProgressResource(clock)
    owner._reset_liveness()
    clock.advance(60.0)
    owner._audio_recorder.capture_progress.update(
        first_frame_at=clock(),
        last_frame_at=clock(),
        frame_count=1,
        last_write_at=clock(),
        write_count=1,
    )
    owner._monitor_capture_liveness()
    assert not any("AEC degraded" in message for message in _liveness_messages(events))
    assert owner._raw_mic_healthy is True


@pytest.mark.parametrize("rearmed", [False, True])
def test_aec_startup_grace_begins_with_reference_frames(
    liveness_fixture, rearmed
) -> None:
    clock, owner, events = liveness_fixture
    owner._aec_capture = _HeadlessResource(alive=False)
    owner._sys_capture = _ProgressResource(clock)
    clock.advance(60.0)
    for resource in (owner._audio_recorder, owner._sys_capture):
        resource.capture_progress.update(
            first_frame_at=clock(),
            last_frame_at=clock(),
            frame_count=1,
            last_write_at=clock(),
            write_count=1,
        )
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == []
    if rearmed:
        clock.advance(5.0)
        owner._reset_liveness("aec", "sys")
    for elapsed in (9.9, 0.1):
        clock.advance(elapsed)
        for resource in (owner._audio_recorder, owner._sys_capture):
            resource.capture_progress.update(
                last_frame_at=clock(), last_write_at=clock()
            )
        owner._monitor_capture_liveness()
        if elapsed == 9.9:
            assert _liveness_messages(events) == []
    assert len(_liveness_messages(events)) == 1
    assert "AEC degraded" in _liveness_messages(events)[0]
    owner._monitor_capture_liveness()
    assert len(_liveness_messages(events)) == 1


def test_muted_system_does_not_trigger_aec_startup_warning(liveness_fixture) -> None:
    clock, owner, events = liveness_fixture
    owner._aec_capture = _HeadlessResource(alive=False)
    owner._sys_capture = _ProgressResource(clock)
    owner._sys_capture.capture_progress.update(first_frame_at=clock(), frame_count=1)
    owner._sys_muted = True
    clock.advance(60.0)
    owner._audio_recorder.capture_progress.update(
        first_frame_at=clock(),
        last_frame_at=clock(),
        frame_count=1,
        last_write_at=clock(),
        write_count=1,
    )
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == []


@pytest.mark.parametrize("resumed", [False, True], ids=["start", "resume"])
def test_quiet_system_with_healthy_aec_reports_no_failure(
    liveness_fixture, resumed
) -> None:
    clock, owner, events = liveness_fixture
    owner._sys_capture = _ProgressResource(clock)
    owner._aec_capture = _HeadlessResource()
    # On quiet hardware the mic can be alive before its first callback.
    owner._aec_capture.has_received_callback = False
    if resumed:
        owner._reset_liveness()
    clock.advance(15.0)
    owner._audio_recorder.capture_progress.update(
        first_frame_at=owner._started_at,
        last_frame_at=clock(),
        frame_count=15,
        last_write_at=clock(),
        write_count=15,
    )
    owner._monitor_capture_liveness()
    assert _liveness_messages(events) == []


def test_quiet_system_with_dead_aec_reports_missing_frames(liveness_fixture) -> None:
    clock, owner, events = liveness_fixture
    owner._sys_capture = _ProgressResource(clock)
    owner._aec_capture = _HeadlessResource(alive=False)
    clock.advance(15.0)
    owner._audio_recorder.capture_progress.update(
        first_frame_at=owner._started_at,
        last_frame_at=clock(),
        frame_count=15,
        last_write_at=clock(),
        write_count=15,
    )
    owner._monitor_capture_liveness()
    assert "Capture failure: sys delivered no frames within 10s" in _liveness_messages(
        events
    )


def test_stalled_system_with_healthy_aec_reports_stall(liveness_fixture) -> None:
    clock, owner, events = liveness_fixture
    owner._sys_capture = _ProgressResource(clock)
    owner._aec_capture = _HeadlessResource()
    owner._aec_capture.has_received_callback = False
    owner._sys_capture.capture_progress.update(
        first_frame_at=clock(),
        last_frame_at=clock(),
        frame_count=1,
        last_write_at=clock(),
        write_count=1,
    )
    clock.advance(3.0)
    owner._audio_recorder.capture_progress.update(
        first_frame_at=owner._started_at,
        last_frame_at=clock(),
        frame_count=3,
        last_write_at=clock(),
        write_count=3,
    )
    owner._monitor_capture_liveness()
    assert any(
        message.startswith("Capture failure: sys frames stalled for ")
        for message in _liveness_messages(events)
    )

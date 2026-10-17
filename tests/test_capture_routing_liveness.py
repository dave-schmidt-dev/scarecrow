"""Policy-fenced system liveness stays distinct from ordinary capture failure."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.native_runtime import EventName, RuntimeCoordinator
from tests.test_system_routing_boundary import FixtureProvenance


class _FakeClock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _progress(clock, *, frames, writes, write_failed=False):
    now = clock()
    return SimpleNamespace(
        capture_progress={
            "started_at": now,
            "first_frame_at": now if frames else 0.0,
            "last_frame_at": now if frames else 0.0,
            "frame_count": frames,
            "last_write_at": now if writes else 0.0,
            "write_count": writes,
            "write_failed": write_failed,
        }
    )


def _messages(events):
    return [
        str(event.payload["message"])
        for event in events
        if event.name in {EventName.WARNING, EventName.ERROR}
    ]


@pytest.mark.parametrize("mode", ["include", "exclude"])
def test_policy_suppression_avoids_false_sys_no_frame_diagnosis(tmp_path, mode):
    clock = _FakeClock()
    events = []
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    store.update({"routing_mode": mode}, 0)
    owner = HeadlessCaptureExecutor(
        preferences_store=store,
        monotonic_clock=clock,
        sys_audio=False,
    )
    RuntimeCoordinator(capture=owner, event_sink=events.append)
    owner._recording = True
    owner._started_at = clock()
    owner._aec_liveness_started_at = clock()
    owner._audio_recorder = _progress(clock, frames=4, writes=4)
    owner._sys_capture = _progress(clock, frames=0, writes=0)
    assert owner._system_boundary is not None
    clock.advance(10.0)
    owner._audio_recorder.capture_progress.update(
        last_frame_at=clock(), last_write_at=clock()
    )
    owner._monitor_capture_liveness()
    policy_warning = "System audio unavailable: app selection is not verified"
    assert _messages(events) == [policy_warning]
    owner._sys_capture.capture_progress["write_failed"] = True
    owner._monitor_capture_liveness()
    assert _messages(events) == [
        policy_warning,
        "Archive failure: sys audio file write failed",
    ]
    owner._system_boundary = None
    owner._system_capture_mode = "legacy_unqualified"
    owner._sys_capture.capture_progress["write_failed"] = False
    owner._monitor_capture_liveness()
    assert "Capture failure: sys delivered no frames within 10s" in _messages(events)


@pytest.mark.parametrize("provenance", [False, True])
def test_explicit_strict_all_keeps_existing_frame_health_diagnostic(
    tmp_path, provenance
):
    clock, events = _FakeClock(), []
    options = (
        {"system_provenance": FixtureProvenance()}
        if provenance
        else {"strict_system_routing": True}
    )
    owner = HeadlessCaptureExecutor(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
        monotonic_clock=clock,
        sys_audio=False,
        **options,
    )
    RuntimeCoordinator(capture=owner, event_sink=events.append)
    owner._recording = True
    owner._started_at = clock()
    owner._aec_liveness_started_at = clock()
    owner._audio_recorder = _progress(clock, frames=4, writes=4)
    owner._sys_capture = _progress(clock, frames=0, writes=0)
    assert not owner._system_boundary.baseline_restorable
    clock.advance(10)
    owner._audio_recorder.capture_progress.update(last_frame_at=clock())
    owner._monitor_capture_liveness()
    assert _messages(events) == ["Capture failure: sys delivered no frames within 10s"]

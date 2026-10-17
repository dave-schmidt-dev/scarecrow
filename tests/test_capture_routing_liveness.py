"""Policy-fenced system liveness stays distinct from ordinary capture failure."""

from __future__ import annotations

import os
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


def _status_messages(events):
    return [
        str(event.payload["message"])
        for event in events
        if event.name == EventName.STATUS
    ]


@pytest.mark.parametrize("mode", ["include", "exclude", "include_nonempty"])
def test_policy_suppression_avoids_false_sys_no_frame_diagnosis(tmp_path, mode):
    clock = _FakeClock()
    events = []
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    if mode == "include_nonempty":
        store.update(
            {"routing_mode": "include", "include_bundle_ids": ["com.apple.Safari"]}, 0
        )
    else:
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
    policy_status = "System audio off: no apps selected"
    if mode == "include":
        assert _messages(events) == []
        assert _status_messages(events) == [policy_status]
    else:
        assert _messages(events) == [policy_warning]
        assert _status_messages(events) == []
    owner._sys_capture.capture_progress["write_failed"] = True
    owner._monitor_capture_liveness()
    if mode == "include":
        assert _messages(events) == [
            "Archive failure: sys audio file write failed",
        ]
        assert _status_messages(events) == [policy_status]
    else:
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


def test_empty_include_lifecycle_transitions(tmp_path):
    clock = _FakeClock()
    events = []
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    store.update({"routing_mode": "include"}, 0)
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

    # 1. Initial poll in empty Include: emit STATUS once, no warnings/errors
    owner._monitor_capture_liveness()
    assert _status_messages(events) == ["System audio off: no apps selected"]
    assert _messages(events) == []

    # 2. Second poll without changes: idempotent, no repeated emission
    owner._monitor_capture_liveness()
    assert _status_messages(events) == ["System audio off: no apps selected"]
    assert _messages(events) == []

    # 3. Transition to nonempty Include: clears informational status alert
    # and emits warning.
    store.update({"include_bundle_ids": ["com.apple.Safari"]}, 1)
    owner._monitor_capture_liveness()
    assert _status_messages(events) == ["System audio off: no apps selected"]
    assert _messages(events) == [
        "System audio unavailable: app selection is not verified"
    ]

    # 4. Repeat poll in nonempty Include: no duplicate warning
    owner._monitor_capture_liveness()
    assert _messages(events) == [
        "System audio unavailable: app selection is not verified"
    ]

    # 5. Transition back to empty Include: clears warning alert and re-emits
    # informational status.
    store.update({"include_bundle_ids": []}, 2)
    owner._monitor_capture_liveness()
    assert _status_messages(events) == [
        "System audio off: no apps selected",
        "System audio off: no apps selected",
    ]
    assert _messages(events) == [
        "System audio unavailable: app selection is not verified"
    ]

    # 6. Transition to currentAll (mode 'all'): clears both alerts
    store.update({"routing_mode": "all"}, 3)
    owner._system_capture_mode = "legacy_unqualified"
    owner._system_boundary = None
    owner._monitor_capture_liveness()
    assert len(_status_messages(events)) == 2
    assert "sys:policy" not in owner._liveness_alerts
    assert "sys:policy:empty" not in owner._liveness_alerts
    assert _messages(events) == [
        "System audio unavailable: app selection is not verified"
    ]


def test_no_info_when_muted_paused_or_system_absent(tmp_path):
    clock = _FakeClock()
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    store.update({"routing_mode": "include"}, 0)

    # A. Muted sys capture emits neither info nor warning
    events_muted = []
    owner_muted = HeadlessCaptureExecutor(
        preferences_store=store,
        monotonic_clock=clock,
        sys_audio=False,
    )
    RuntimeCoordinator(capture=owner_muted, event_sink=events_muted.append)
    owner_muted._recording = True
    owner_muted._sys_muted = True
    owner_muted._audio_recorder = _progress(clock, frames=4, writes=4)
    owner_muted._sys_capture = _progress(clock, frames=0, writes=0)
    owner_muted._monitor_capture_liveness()
    assert _status_messages(events_muted) == []
    assert _messages(events_muted) == []

    # B. Paused recording emits neither info nor warning
    events_paused = []
    owner_paused = HeadlessCaptureExecutor(
        preferences_store=store,
        monotonic_clock=clock,
        sys_audio=False,
    )
    RuntimeCoordinator(capture=owner_paused, event_sink=events_paused.append)
    owner_paused._recording = True
    owner_paused._paused = True
    owner_paused._audio_recorder = _progress(clock, frames=4, writes=4)
    owner_paused._sys_capture = _progress(clock, frames=0, writes=0)
    owner_paused._monitor_capture_liveness()
    assert _status_messages(events_paused) == []
    assert _messages(events_paused) == []

    # C. Absent sys capture emits neither info nor warning
    events_absent = []
    owner_absent = HeadlessCaptureExecutor(
        preferences_store=store,
        monotonic_clock=clock,
        sys_audio=False,
    )
    RuntimeCoordinator(capture=owner_absent, event_sink=events_absent.append)
    owner_absent._recording = True
    owner_absent._audio_recorder = _progress(clock, frames=4, writes=4)
    owner_absent._sys_capture = None
    owner_absent._monitor_capture_liveness()
    assert _status_messages(events_absent) == []
    assert _messages(events_absent) == []


def test_corrupt_or_unreadable_prefs_emits_warning(tmp_path, caplog):
    clock = _FakeClock()
    events = []
    prefs_file = tmp_path / "prefs.json"
    prefs_file.write_text("corrupt json content {{{", encoding="utf-8")
    store = CapturePreferencesStore(prefs_file)
    owner = HeadlessCaptureExecutor(
        preferences_store=store,
        monotonic_clock=clock,
        sys_audio=False,
        strict_system_routing=True,
    )
    owner._system_boundary.baseline_restorable = True
    RuntimeCoordinator(capture=owner, event_sink=events.append)
    owner._recording = True
    owner._audio_recorder = _progress(clock, frames=4, writes=4)
    owner._sys_capture = _progress(clock, frames=0, writes=0)
    owner._monitor_capture_liveness()
    assert _messages(events) == [
        "System audio unavailable: app selection is not verified"
    ]
    assert _status_messages(events) == []
    owner._monitor_capture_liveness()
    assert (
        caplog.text.count("Capture preferences unavailable for system audio status")
        == 1
    )
    assert "corrupt json content" not in caplog.text


def test_mic_failures_and_writer_failures_never_suppressed(tmp_path):
    clock = _FakeClock()
    events = []
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    store.update({"routing_mode": "include"}, 0)
    owner = HeadlessCaptureExecutor(
        preferences_store=store,
        monotonic_clock=clock,
        sys_audio=False,
    )
    RuntimeCoordinator(capture=owner, event_sink=events.append)
    owner._recording = True
    owner._started_at = clock()
    owner._aec_liveness_started_at = clock()
    owner._audio_recorder = _progress(clock, frames=0, writes=0)
    owner._sys_capture = _progress(clock, frames=0, writes=0)
    clock.advance(10.0)
    owner._monitor_capture_liveness()
    assert "Capture failure: mic delivered no frames within 10s" in _messages(events)


def test_monitoring_avoids_repeat_filesystem_reads(tmp_path, monkeypatch):
    clock = _FakeClock()
    events = []
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    store.update({"routing_mode": "include"}, 0)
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

    reads = 0
    original_snapshot = store.snapshot

    def counting_snapshot():
        nonlocal reads
        reads += 1
        return original_snapshot()

    monkeypatch.setattr(store, "snapshot", counting_snapshot)

    # First poll reads prefs
    owner._monitor_capture_liveness()
    assert reads == 1
    assert _status_messages(events) == ["System audio off: no apps selected"]

    # Unchanged storage needs no repeated content read.
    for _ in range(5):
        clock.advance(0.1)
        owner._monitor_capture_liveness()
    assert reads == 1


def test_changed_preference_bytes_cannot_reuse_cached_empty_selection(tmp_path):
    clock, events = _FakeClock(), []
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    store.update({"routing_mode": "include"}, 0)
    owner = HeadlessCaptureExecutor(
        preferences_store=store, monotonic_clock=clock, sys_audio=False
    )
    RuntimeCoordinator(capture=owner, event_sink=events.append)
    owner._recording = True
    owner._audio_recorder = _progress(clock, frames=4, writes=4)
    owner._sys_capture = _progress(clock, frames=0, writes=0)
    owner._monitor_capture_liveness()
    assert _status_messages(events) == ["System audio off: no apps selected"]

    observed = store.path.stat()
    original = store.path.read_bytes()
    store.path.write_bytes(b"?" * len(original))
    os.utime(store.path, ns=(observed.st_atime_ns, observed.st_mtime_ns))
    assert store.path.stat().st_size == observed.st_size
    assert store.path.stat().st_mtime_ns == observed.st_mtime_ns
    owner._monitor_capture_liveness()
    assert _messages(events) == [
        "System audio unavailable: app selection is not verified"
    ]
    assert _status_messages(events) == ["System audio off: no apps selected"]

"""Degraded capture reaches the owner's warning path (audit round 2, B3-B7, B10, B14).

Each test pins one way capture used to lose audio silently: the aggregate
failing with no reason, a mic delivering pure digital silence, counted drops
that never left a log line, a pinned mic replaced by the default, and a
CoreFoundation string leaked on every topology poll.
"""

from __future__ import annotations

import ctypes
import json
import logging
import queue
import threading
from unittest.mock import patch

import numpy as np
import pytest

from scarecrow import _coreaudio, devices
from scarecrow.aec_capture import EchoCancelledCapture, FarFrameSinkHolder
from scarecrow.audio_app_inventory import AppObservation, AudioAppInventory
from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.config import Config
from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.recorder import AudioRecorder
from tests import native_pipeline_harness as native
from tests._aec_capture_support import TOTAL_CHANNELS, _get_callback
from tests._aec_capture_support import aec_env as aec_env
from tests._native_runtime_support import _HeadlessResource


class _FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _SignalResource(_HeadlessResource):
    """A raw mic whose frames and writes are healthy; only its signal varies."""

    def __init__(self, clock: _FakeClock) -> None:
        super().__init__()
        self._clock = clock
        self.drop_counts = {"input_overflow": 0}
        self.capture_progress = {
            "started_at": clock(),
            "first_frame_at": clock(),
            "last_frame_at": clock(),
            "frame_count": 1,
            "last_write_at": clock(),
            "write_count": 1,
            "write_failed": False,
            "last_signal_at": 0.0,
        }

    def tick(self, *, signal: bool) -> None:
        now = self._clock()
        self.capture_progress.update(
            last_frame_at=now,
            frame_count=self.capture_progress["frame_count"] + 1,
            last_write_at=now,
            write_count=self.capture_progress["write_count"] + 1,
        )
        if signal:
            self.capture_progress["last_signal_at"] = now


@pytest.fixture()
def monitored():
    clock = _FakeClock()
    events: list = []
    owner = ScarecrowHeadlessCaptureOwner(monotonic_clock=clock, sys_audio=False)
    RuntimeCoordinator(capture=owner, event_sink=events.append)
    owner._recording = True
    owner._started_at = clock()
    owner._aec_liveness_started_at = clock()
    owner._audio_recorder = _SignalResource(clock)
    return clock, owner, events


def _warnings(events: list) -> list[str]:
    return [
        str(event.payload["message"])
        for event in events
        if event.name in {EventName.WARNING, EventName.ERROR}
    ]


def _run(clock: _FakeClock, owner, *, seconds: float, signal: bool) -> None:
    """Poll the monitor at its production cadence for ``seconds``."""
    for _ in range(int(seconds * 4)):
        clock.advance(0.25)
        owner._audio_recorder.tick(signal=signal)
        owner._monitor_capture_liveness()


# --- B4: silence / flatline -------------------------------------------------


def test_mic_flatline_warns_once_and_rearms_after_signal(monitored) -> None:
    clock, owner, events = monitored
    _run(clock, owner, seconds=11.5, signal=False)
    assert _warnings(events) == []

    _run(clock, owner, seconds=1.0, signal=False)
    silence = [m for m in _warnings(events) if "only silence" in m]
    assert len(silence) == 1
    assert "muted" in silence[0] and "microphone access" in silence[0]

    _run(clock, owner, seconds=20.0, signal=False)
    assert len([m for m in _warnings(events) if "only silence" in m]) == 1

    # Any real sample clears the incident; a second flatline is a new one.
    _run(clock, owner, seconds=1.0, signal=True)
    _run(clock, owner, seconds=13.0, signal=False)
    assert len([m for m in _warnings(events) if "only silence" in m]) == 2


def test_mic_with_noise_floor_never_warns(monitored) -> None:
    clock, owner, events = monitored
    _run(clock, owner, seconds=60.0, signal=True)
    assert _warnings(events) == []


def test_muted_mic_is_not_reported_as_silent(monitored) -> None:
    clock, owner, events = monitored
    owner._mic_muted = True
    _run(clock, owner, seconds=30.0, signal=False)
    assert _warnings(events) == []
    # Unmuting rearms the window rather than reporting the muted stretch.
    owner._mic_muted = False
    _run(clock, owner, seconds=11.0, signal=False)
    assert _warnings(events) == []


def test_long_pause_is_not_reported_as_silent(monitored) -> None:
    """The paused raw stream stays open writing silence; that is not a flatline."""
    clock, owner, events = monitored
    _run(clock, owner, seconds=5.0, signal=True)
    owner._paused = True
    _run(clock, owner, seconds=60.0, signal=False)
    assert _warnings(events) == []
    # Resume restarts the window: no instant warning, the normal 12 s after.
    owner._paused = False
    _run(clock, owner, seconds=11.0, signal=False)
    assert _warnings(events) == []
    _run(clock, owner, seconds=1.5, signal=False)
    assert len(_warnings(events)) == 1


def test_recorder_stamps_last_signal_only_for_nonzero_samples(tmp_path) -> None:
    recorder = AudioRecorder(tmp_path / "mic.flac", sample_rate=48000, channels=1)
    recorder._recording = True
    recorder._callback(np.zeros((480, 1), np.int16), 480, None, None)
    assert recorder.capture_progress["last_signal_at"] == 0.0
    noise = np.zeros((480, 1), np.int16)
    noise[7, 0] = 1  # one LSB of noise floor is still a live microphone
    recorder._callback(noise, 480, None, None)
    assert recorder.capture_progress["last_signal_at"] > 0.0


# --- B5 + B10: counted drops ------------------------------------------------


def test_recorder_counts_every_overflow(tmp_path) -> None:
    recorder = AudioRecorder(tmp_path / "mic.flac", sample_rate=48000, channels=1)
    recorder._recording = True
    pcm = np.ones((480, 1), np.int16)
    for _ in range(3):
        recorder._callback(pcm, 480, None, "input overflow")
    assert recorder.drop_counts == {"input_overflow": 3}
    # Overflows no longer use the one-shot warning slot.
    assert recorder._last_warning is None


def test_drop_warnings_repeat_with_running_total(monitored) -> None:
    clock, owner, events = monitored
    mic = owner._audio_recorder
    _run(clock, owner, seconds=1.0, signal=True)
    assert _warnings(events) == []

    mic.drop_counts["input_overflow"] = 2
    _run(clock, owner, seconds=1.0, signal=True)
    assert _warnings(events) == [
        "Microphone audio dropped 2 times (input overflow 2). The recording "
        "may have short gaps."
    ]

    # Within the window, new drops are held for the next report.
    mic.drop_counts["input_overflow"] = 9
    _run(clock, owner, seconds=30.0, signal=True)
    assert len(_warnings(events)) == 1
    _run(clock, owner, seconds=30.0, signal=True)
    assert _warnings(events)[-1].startswith("Microphone audio dropped 9 times")

    # No new drops, no new warning.
    _run(clock, owner, seconds=120.0, signal=True)
    assert len(_warnings(events)) == 2


def test_aec_drops_warn_and_rebuilt_source_counts_from_zero(monitored, caplog) -> None:
    clock, owner, events = monitored
    caplog.set_level(logging.WARNING)

    class _Aec:
        has_received_callback = True
        seconds_since_last_callback = 0.0
        started_at = 0.0

        def __init__(self, drops: int) -> None:
            self.drop_counts = {"queue_full": drops, "input_overflow": 1}

    owner._aec_capture = _Aec(drops=4)
    _run(clock, owner, seconds=1.0, signal=True)
    assert _warnings(events) == [
        "Echo-cancelled audio dropped 5 blocks (input overflow 1, processing "
        "queue full 4). The live transcript may have gaps; the raw recording "
        "is unaffected."
    ]
    clock.advance(61.0)
    owner._aec_capture = _Aec(drops=1)
    _run(clock, owner, seconds=1.0, signal=True)
    assert _warnings(events)[-1].startswith("Echo-cancelled audio dropped 2 blocks")
    # Each report is also logged, so a burst can be dated after the session.
    drop_lines = [
        r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("Capture drops:")
    ]
    assert drop_lines == [
        "Capture drops: source=aec new=5 total=5 "
        "(input overflow 1, processing queue full 4)",
        "Capture drops: source=aec new=2 total=2 "
        "(input overflow 1, processing queue full 1)",
    ]


def test_aec_callback_counts_queue_drops_and_overflows(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])
    live_queue = cap._queue
    full: queue.Queue = queue.Queue(maxsize=1)
    full.put_nowait(None)
    cap._queue = full
    try:
        block = np.full((480, TOTAL_CHANNELS), 0.1, dtype=np.float32)
        callback(block, 480, None, None)
        callback(block, 480, None, "input overflow")
    finally:
        cap._queue = live_queue
    assert cap.drop_counts == {"input_overflow": 1, "queue_full": 2}
    cap.stop()


def test_aec_processing_thread_raises_its_priority(aec_env) -> None:
    """A starved processing thread is what fills the queue under machine load."""
    raised = threading.Event()
    with patch(
        "scarecrow.thread_priority.raise_current_thread_for_capture",
        side_effect=lambda: raised.set() or True,
    ):
        cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
        cap.start()
        try:
            assert raised.wait(2.0)
            assert cap._processing_thread is not None
        finally:
            cap.stop()


# --- B14: AEC pause keeps the aggregate but moves no audio --------------------


def test_paused_aec_enqueues_and_tees_nothing(aec_env) -> None:
    """Pause keeps the stream open by design (cheap resume, raw timeline
    silence), so the mic indicator stays lit; no audio may move while paused."""
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])
    teed: list = []
    cap._tee_far_frames = teed.append
    live_queue = cap._queue
    probe: queue.Queue = queue.Queue()
    cap._queue = probe
    try:
        cap.pause()
        block = np.full((480, TOTAL_CHANNELS), 0.1, dtype=np.float32)
        callback(block, 480, None, None)
        assert probe.empty() and teed == []
        assert cap.drop_counts["queue_full"] == 0
    finally:
        cap._queue = live_queue
    cap.stop()


# --- B3: aggregate failure carries its reason --------------------------------


def test_prepare_tap_logs_and_keeps_reason(caplog) -> None:
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=True)

    def broken(**_kwargs):
        raise OSError("tap permission denied")

    owner._aggregate_factory = broken
    with caplog.at_level(logging.WARNING):
        assert owner._prepare_tap("mic-uid") is None
    assert owner._tap_failure_reason == "OSError"
    assert any(
        "aggregate creation failed" in record.getMessage() and record.exc_info
        for record in caplog.records
    )

    owner._aggregate_factory = lambda **_kwargs: None
    assert owner._prepare_tap("mic-uid") is None
    assert owner._tap_failure_reason == "not created"


def test_startup_warnings_name_reason_and_missing_aec() -> None:
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=True)
    owner._tap_failure_reason = "OSError"
    aec = object.__new__(EchoCancelledCapture)
    aec._stream = None
    owner._aec_capture = aec
    # No system tap means no echo reference: one line explains both.
    assert owner._startup_degradation_warnings() == [
        "System audio unavailable (OSError; INV-6); recording the microphone only",
    ]

    owner._sys_capture = object()
    assert owner._startup_degradation_warnings() == [
        "Echo cancellation unavailable; transcribing the raw microphone",
    ]

    aec._stream = object()
    assert owner._startup_degradation_warnings() == []


async def test_failed_aggregate_reason_reaches_runtime_warning() -> None:
    async with native.native_pipeline(
        sys_audio=True, with_runtime=True, prepare_aggregate=False
    ) as owner:
        messages = [
            str(event.payload.get("message", ""))
            for event in owner._runtime.drain_events()
            if event.name is EventName.WARNING
        ]
    assert (
        "System audio unavailable (not created; INV-6); recording the microphone only"
        in messages
    )


def _routing_owner(tmp_path, mode: str, *, gate: bool = False, provider=None):
    path = tmp_path / "capture-preferences.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "revision": 2,
                "routing_mode": mode,
                "include_bundle_ids": [],
                "exclude_bundle_ids": [],
                "mic_gain": "normal",
                "sys_gain": "normal",
            }
        )
    )
    cfg = Config()
    cfg.ROUTING_HOST_GATE_OPEN = gate
    owner = ScarecrowHeadlessCaptureOwner(
        cfg=cfg,
        sys_audio=True,
        preferences_store=CapturePreferencesStore(path),
        app_inventory=AudioAppInventory(provider) if provider else None,
    )
    owner._sys_capture = object()
    return owner


FENCED_WARNING = (
    "System audio is off: the saved app filter can't be used on this Mac. "
    "Choose All apps to record it."
)


@pytest.mark.parametrize("mode", ["include", "exclude"])
def test_saved_filter_that_cannot_apply_is_announced_at_start(tmp_path, mode) -> None:
    # Owner 2026-10-19: a saved Only-with-no-apps fenced system audio for the
    # whole recording; the only notice was an idle Start-page line.
    owner = _routing_owner(tmp_path, mode)
    assert owner._startup_degradation_warnings() == [FENCED_WARNING]


def test_all_mode_and_applicable_filters_do_not_warn(tmp_path) -> None:
    assert _routing_owner(tmp_path, "all")._startup_degradation_warnings() == []
    applicable = _routing_owner(
        tmp_path,
        "include",
        gate=True,
        provider=lambda: [AppObservation("com.example.app", 111)],
    )
    assert applicable._startup_degradation_warnings() == []


class _RefusingBoundary:
    def callback(self, frames, sink):
        return 0, False


def test_fenced_far_frames_are_not_reported_as_a_missing_sink(caplog) -> None:
    cap = object.__new__(EchoCancelledCapture)
    cap._far_sink_warned = False
    holder = FarFrameSinkHolder(required=True, boundary=_RefusingBoundary())
    holder.target = lambda block: None
    cap._far_sink_holder = holder
    block = np.zeros(480, dtype=np.float32)

    with caplog.at_level(logging.WARNING, logger="scarecrow.aec_capture"):
        cap._tee_far_frames(block)
        cap._tee_far_frames(block)
    messages = [record.getMessage() for record in caplog.records]
    assert len(messages) == 1
    assert "withheld by the system-audio routing fence" in messages[0]

    caplog.clear()
    cap._far_sink_warned = False
    holder.target = None
    with caplog.at_level(logging.WARNING, logger="scarecrow.aec_capture"):
        cap._tee_far_frames(block)
    assert [r.getMessage() for r in caplog.records] == [
        "AEC far-frame tee has no active system-audio sink (INV-6)"
    ]


# --- B7: pinned mic falls back to the default --------------------------------


async def test_pinned_mic_fallback_is_announced_after_commit() -> None:
    two = [
        {"default_samplerate": 48000, "max_input_channels": 2, "name": "Synthetic PCM"},
        {"default_samplerate": 48000, "max_input_channels": 2, "name": "USB Mic"},
    ]
    tables = {"current": two}

    def query_devices(*args, **kwargs):
        table = tables["current"]
        if not args and not kwargs:
            return table
        device = kwargs.get("device", args[0] if args else None)
        # PortAudio answers index lookups from its cached table until re-init,
        # which is why the refresh captures the pinned name before rebuilding.
        if isinstance(device, int) and 0 <= device < len(two):
            return two[device]
        return table[0]

    async with native.native_pipeline(sys_audio=True, with_runtime=True) as owner:
        with patch("sounddevice.query_devices", side_effect=query_devices):
            owner.switch_input(1)
            assert owner._mic_device_id == 1
            owner._runtime.drain_events()

            tables["current"] = two[:1]  # the USB mic is unplugged
            owner._ca_baseline_session = owner.session
            owner._ca_device_count, owner._ca_device_uids = 4, None
            topology = devices.DeviceTopology(count=3, uids=frozenset({"x"}))
            with patch(
                "scarecrow.devices.snapshot_device_topology", return_value=topology
            ):
                assert owner.sync_audio_devices_if_stale()
                native._bounded_wait(
                    lambda: owner._runtime.lifecycle.active is None,
                    "topology refresh",
                )
            assert owner._mic_device_id is None
            messages = [
                str(event.payload.get("message", ""))
                for event in owner._runtime.drain_events()
                if event.name is EventName.WARNING
            ]
    assert (
        "Selected microphone 'USB Mic' is not available; recording from the "
        "default input. Select it again when it is reconnected."
    ) in messages


async def test_start_follows_the_default_mic_without_pinning_it() -> None:
    """The default opened at Start is not the owner's choice (follow-up 1)."""
    import sounddevice as sd

    two = [
        {"default_samplerate": 48000, "max_input_channels": 2, "name": "Synthetic PCM"},
        {"default_samplerate": 48000, "max_input_channels": 2, "name": "USB Mic"},
    ]
    tables = {"current": two}

    def query_devices(*args, **kwargs):
        table = tables["current"]
        if not args and not kwargs:
            return table
        device = kwargs.get("device", args[0] if args else None)
        if isinstance(device, int) and 0 <= device < len(two):
            return two[device]
        return table[0]

    with (
        patch("sounddevice.query_devices", side_effect=query_devices),
        patch.object(sd.default, "device", (1, 1)),
    ):
        async with native.native_pipeline(sys_audio=True, with_runtime=True) as owner:
            assert owner.audio_recorder._opened_device_id == 1
            assert owner._mic_device_id is None
            assert owner.input_devices()["active_device_id"] == 1
            snapshot = owner.capture_controls_snapshot()
            assert snapshot["active_device_id"] == 1
            owner._runtime.drain_events()

            tables["current"] = two[:1]  # the default USB mic goes away
            owner._ca_baseline_session = owner.session
            owner._ca_device_count, owner._ca_device_uids = 4, None
            topology = devices.DeviceTopology(count=3, uids=frozenset({"x"}))
            with patch(
                "scarecrow.devices.snapshot_device_topology", return_value=topology
            ):
                assert owner.sync_audio_devices_if_stale()
                native._bounded_wait(
                    lambda: owner._runtime.lifecycle.active is None,
                    "topology refresh",
                )
            assert owner._mic_device_id is None
            assert owner.audio_recorder._device_id is None
            messages = [
                str(event.payload.get("message", ""))
                for event in owner._runtime.drain_events()
                if event.name is EventName.WARNING
            ]
    assert not any("Selected microphone" in message for message in messages)


# --- B6: CFString release on every property read ------------------------------


class _FakeCA:
    def AudioObjectGetPropertyDataSize(self, *_args):  # noqa: N802
        return 0

    def AudioObjectGetPropertyData(self, _device, _prop, _q, _d, _size, out):  # noqa: N802
        out._obj.value = 0xC0FFEE
        return 0


class _FakeCF:
    def __init__(self, *, convert: bool) -> None:
        self.convert = convert
        self.released: list[int] = []

    def CFStringGetCString(self, _value, buf, _size, _encoding):  # noqa: N802
        if self.convert:
            ctypes.memmove(buf, b"Synthetic", 9)
        return self.convert

    def CFRelease(self, value):  # noqa: N802
        self.released.append(value.value if hasattr(value, "value") else value)


@pytest.mark.parametrize("convert", [True, False])
def test_get_string_property_releases_the_copied_string(monkeypatch, convert) -> None:
    fake_cf = _FakeCF(convert=convert)
    monkeypatch.setattr(_coreaudio, "_ca", _FakeCA())
    monkeypatch.setattr(_coreaudio, "_cf", fake_cf)
    result = _coreaudio.get_string_property(7, _coreaudio.PROP_DEVICE_UID)
    assert result == ("Synthetic" if convert else None)
    assert fake_cf.released == [0xC0FFEE]


def test_ios_render_handoff_lock_cannot_invert_priority() -> None:
    """B12: the tap's handoff lock is taken on AVFAudio's realtime thread.

    ``NSLock`` there lets the audio thread wait behind a lower-priority holder
    (the drain queue); an unfair lock donates priority instead.
    """
    from tests.swift_source import member_body, speech_engine_source

    body = member_body(
        speech_engine_source(),
        "final class ScarecrowPCMBufferHandoff",
        "\n}\n",
    )

    assert "OSAllocatedUnfairLock()" in body
    assert "NSLock()" not in body

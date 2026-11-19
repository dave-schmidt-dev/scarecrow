"""Input-switch polling, lease staleness, and default production switch wiring."""

from __future__ import annotations

import asyncio
import threading
import time
from unittest.mock import patch

import sounddevice as sd

from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime import (
    RuntimeCoordinator,
    ScarecrowHeadlessCaptureOwner,
)
from tests._native_runtime_support import (
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessSession,
    _HeadlessTranscriber,
    command,
)


def test_poll_waits_for_input_switch_and_uses_replacement_resources(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    old_mic = _HeadlessResource()
    old_aec = _HeadlessResource()
    new_mic = _HeadlessResource()
    new_aec = _HeadlessResource()
    batch = _HeadlessBatch()
    entered = threading.Event()
    release = threading.Event()

    def switcher(_device_id):
        entered.set()
        assert release.wait(1)
        from scarecrow.native_runtime import _PreparedInputSwitch

        return _PreparedInputSwitch(new_mic, new_aec, 0)

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: old_mic,
        aec_factory=lambda **_kwargs: old_aec,
        batch_factory=lambda **_kwargs: batch,
        device_provider=lambda: [{"name": "Mic", "max_input_channels": 1}],
        input_switcher=switcher,
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    switch_thread = threading.Thread(
        target=lambda: runtime.dispatch(
            command("switch_input", "switch-race", device_id=0)
        )
    )
    switch_thread.start()
    assert entered.wait(1)
    busy = runtime.dispatch(command("switch_input", "switch-busy", device_id=0))
    assert busy.error_code.value == "busy"
    poll_thread = threading.Thread(target=lambda: owner.poll(12))
    poll_thread.start()
    time.sleep(0.02)
    # Observation must not hold an independent capture lock behind a pending
    # lifecycle-admitted device switch.
    assert not poll_thread.is_alive()
    assert "poll" not in batch.calls

    release.set()
    switch_thread.join(1)
    poll_thread.join(1)
    assert not switch_thread.is_alive() and not poll_thread.is_alive()
    assert owner.audio_recorder is new_mic


def test_lifecycle_lease_owns_switch_staleness_without_shared_generation_guard(
    tmp_path,
) -> None:
    session = _HeadlessSession(tmp_path)
    system = _HeadlessResource()
    entered = threading.Event()
    release = threading.Event()

    def switcher(_device_id):
        entered.set()
        release.wait(1)
        return "replacement"

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        device_provider=lambda: [{"name": "Mic", "max_input_channels": 1}],
        input_switcher=switcher,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    result = []
    worker = threading.Thread(
        target=lambda: result.append(
            runtime.dispatch(command("switch_input", "switch", device_id=0))
        )
    )
    worker.start()
    assert entered.wait(1)
    release.set()
    worker.join(1)
    assert result[0].ok
    assert not system.stopped
    assert runtime.dispatch(command("switch_input", "switch-2", device_id=0)).ok


def test_default_production_switch_installs_replacement_resources(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import devices

    session = _HeadlessSession(tmp_path)
    original_mic = _HeadlessResource()
    original_aec = _HeadlessResource()
    replacement_mic = _HeadlessResource()
    replacement_aec = _HeadlessResource()
    aec_values = iter((original_aec, replacement_aec))

    def prepare_switch(**_kwargs):
        original_mic.stop()
        return type("Switch", (), {"mic_recorder": replacement_mic})()

    monkeypatch.setattr(
        devices,
        "switch_input_device",
        prepare_switch,
    )
    monkeypatch.setattr(devices, "start_input_device", lambda *_args, **_kwargs: 0)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: original_mic,
        aec_factory=lambda **_kwargs: next(aec_values),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        device_provider=lambda: [{"name": "Built-in Mic", "max_input_channels": 1}],
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    response = runtime.dispatch(command("switch_input", "switch", device_id=0))
    assert response.ok
    assert owner.audio_recorder is replacement_mic
    assert owner.aec_capture is replacement_aec
    assert original_mic.stopped and original_aec.stopped


class _Aggregates:
    """Counts live AEC aggregates; the peak must never exceed one."""

    def __init__(self) -> None:
        self.live = self.peak = 0


class _FakeAEC(_HeadlessResource):
    def __init__(self, aggregates: _Aggregates, *, restart_ok: bool = True) -> None:
        super().__init__()
        self._agg, self._restart_ok, self.starts = aggregates, restart_ok, 0

    def start(self) -> None:
        self.starts += 1
        if self.starts > 1 and not self._restart_ok:
            self.is_alive = False
            return
        if not self.started or self.stopped:
            self._agg.live += 1
            self._agg.peak = max(self._agg.peak, self._agg.live)
        self.started, self.stopped, self.is_alive = True, False, True

    def stop(self) -> None:
        if self.started and not self.stopped:
            self._agg.live -= 1
        self.stopped, self.is_alive = True, False


def _switch_owner(tmp_path, monkeypatch, *, start_input, restart_ok=True):
    from scarecrow import devices

    agg = _Aggregates()
    original = _FakeAEC(agg, restart_ok=restart_ok)
    replacement = _FakeAEC(agg)
    aec_values = iter((original, replacement))
    mic = _HeadlessResource()
    monkeypatch.setattr(
        devices,
        "switch_input_device",
        lambda **_kwargs: type("Switch", (), {"mic_recorder": mic})(),
    )
    monkeypatch.setattr(devices, "start_input_device", start_input)
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: next(aec_values),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        device_provider=lambda: [{"name": "Built-in Mic", "max_input_channels": 1}],
        sys_audio=False,
    )
    statuses = []
    monkeypatch.setattr(
        owner, "_runtime_status", lambda message, **_kw: statuses.append(message)
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert original.starts == 1 and original.is_alive
    statuses.clear()
    return owner, runtime, original, replacement, mic, agg, statuses


def _fail_start(*_args, **_kwargs):
    raise RuntimeError("device open failed")


def test_failed_production_switch_restores_the_old_aec(tmp_path, monkeypatch):
    owner, runtime, original, replacement, _mic, agg, statuses = _switch_owner(
        tmp_path, monkeypatch, start_input=_fail_start
    )
    assert not runtime.dispatch(command("switch_input", "switch", device_id=0)).ok
    assert owner.aec_capture is original and original.is_alive
    assert original.starts == 2 and replacement.stopped
    assert agg.peak == 1 and agg.live == 1 and statuses == []


def test_stale_production_switch_restores_the_old_aec(tmp_path, monkeypatch):
    import pytest

    from scarecrow import devices

    owner, _runtime, original, replacement, mic, agg, statuses = _switch_owner(
        tmp_path, monkeypatch, start_input=lambda *_a, **_k: 0
    )
    original_mic = owner.audio_recorder
    prepare = owner._input_switcher
    make_aec = owner._make_aec
    start_device = devices.start_input_device
    stale = type("Token", (), {"operation_id": "stale", "generation": 0})()
    with (
        patch.object(owner, "_input_switcher", wraps=prepare) as switcher,
        patch.object(owner, "_make_aec", wraps=make_aec) as aec_factory,
        patch.object(devices, "start_input_device", wraps=start_device) as start,
        patch.object(original_mic, "stop", wraps=original_mic.stop) as mic_stop,
        patch.object(original, "stop", wraps=original.stop) as aec_stop,
        pytest.raises(RuntimeError, match="stale"),
    ):
        owner._switch_input_admitted(0, stale)
    switcher.assert_not_called()
    aec_factory.assert_not_called()
    start.assert_not_called()
    mic_stop.assert_not_called()
    aec_stop.assert_not_called()
    assert owner.audio_recorder is original_mic and not original_mic.stopped
    assert owner.aec_capture is original and original.is_alive
    assert not replacement.stopped and not mic.stopped
    assert agg.peak == 1 and agg.live == 1 and statuses == []


async def test_expired_admitted_switch_cleans_late_source_before_retry(tmp_path):
    from scarecrow.recorder import AudioRecorder
    from tests.native_pipeline_harness import native_pipeline

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old_recorder, old_aec = owner.audio_recorder, owner.aec_capture
        old_stream, old_archive = old_recorder._stream, old_recorder._sound_file
        old_writer, old_system = old_recorder._writer_thread, owner.sys_capture
        device_id = owner._input_device_entries()[0]["id"]
        entered, release = threading.Event(), threading.Event()
        factory = sd.InputStream.side_effect
        opened = []
        switcher, make_aec = owner._input_switcher, owner._make_aec
        recorder_init = AudioRecorder.__init__
        prepared, new_aecs = [], []

        def pending_open(**kwargs):
            assert not old_aec.is_alive
            entered.set()
            assert release.wait(timeout=2.0)
            stream = factory(**kwargs)
            opened.append(stream)
            return stream

        def capture_prepared(recorder, *args, **kwargs):
            recorder_init(recorder, *args, **kwargs)
            prepared.append(recorder)

        def capture_aec(*args, **kwargs):
            assert not old_aec.is_alive
            aec = make_aec(*args, **kwargs)
            new_aecs.append(aec)
            return aec

        def hardware_inventory(*args, **_kwargs):
            entry = {
                "default_samplerate": 48000,
                "max_input_channels": 2,
                "name": "Synthetic PCM",
            }
            return entry if args else [entry]

        with (
            patch("sounddevice.InputStream", side_effect=pending_open),
            patch.object(owner, "_input_switcher", wraps=switcher) as prepare,
            patch.object(
                owner, "_make_aec", side_effect=capture_aec
            ) as make_replacement_aec,
            patch("sounddevice.query_devices", side_effect=hardware_inventory),
            patch.object(AudioRecorder, "__init__", new=capture_prepared),
        ):
            handle = owner._runtime.dispatch_capture_operation(
                OperationKind.DEVICE_SWITCH,
                lambda token: owner._switch_input_admitted(device_id, token),
                operation_id="expired-admitted-switch",
            )
            assert entered.wait(1.0)
            try:
                assert owner._runtime.lifecycle.expire(handle.operation_id)
            finally:
                release.set()
            deadline = time.monotonic() + 2.0
            while owner.operation_token(handle.operation_id) is not None:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.005)
            result = handle.wait(timeout=0)
            assert not result.ok and result.quarantined
            assert len(opened) == 1 and opened[0].closed
            assert len(prepared) == 1
            late_recorder = prepared[0]
            assert late_recorder._stream is None
            assert late_recorder._sound_file is None
            assert late_recorder._writer_thread is None
            assert prepare.call_count == 1 and make_replacement_aec.call_count == 1
            assert len(new_aecs) == 1
            late_aec = new_aecs[0]
            assert late_aec is not old_aec and not late_aec.is_alive
            assert late_aec._stream is None
            assert owner.audio_recorder is old_recorder
            assert owner.aec_capture is old_aec and not old_aec.is_alive
            assert owner.sys_capture is old_system
            assert old_recorder._stream is None and old_stream.closed
            assert old_recorder._sound_file is None and old_archive.closed
            assert old_recorder._writer_thread is None and not old_writer.is_alive()
            assert old_recorder.is_durably_closed
            quarantined = owner._resource_graph.quarantined()
            late = [item for item in quarantined.values() if item.resource is late_aec]
            assert len(late) == 1, tuple(
                (name, type(item.resource).__name__, item.reason)
                for name, item in quarantined.items()
            )
            assert late_aec._stream is None and opened[0].closed
            assert "stale capture hardware admission" in late[0].reason
            assert late[0].operation_id == handle.operation_id
            assert late[0].generation == handle.token.generation
            assert not any(
                event.payload.get("type") == "input_device_changed"
                for event in owner._runtime.drain_events()
            )


async def test_actual_switch_succeeds_after_clean_late_raw_open_cleanup():
    from tests.native_pipeline_harness import native_pipeline

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        recorder, old_aec = owner.audio_recorder, owner.aec_capture
        archive, writer = recorder._sound_file, recorder._writer_thread
        recorder._stream.active_error = sd.PortAudioError("synthetic invalid pointer")
        entered, release = threading.Event(), threading.Event()
        factory, opened = sd.InputStream.side_effect, []

        def hardware_inventory(*args, **_kwargs):
            entry = {
                "default_samplerate": 48000,
                "max_input_channels": 2,
                "name": "Synthetic PCM",
            }
            return entry if args else [entry]

        def pending_open(**kwargs):
            if not entered.is_set():
                entered.set()
                assert release.wait(timeout=2.0)
            stream = factory(**kwargs)
            opened.append(stream)
            return stream

        with (
            patch("sounddevice.InputStream", side_effect=pending_open),
            patch("sounddevice.query_devices", side_effect=hardware_inventory),
        ):
            owner.poll()
            deadline = time.monotonic() + 1.0
            while not entered.is_set():
                assert time.monotonic() < deadline
                await asyncio.sleep(0.005)
            handle = owner._raw_restart_pending
            try:
                assert owner._runtime.lifecycle.expire(handle.operation_id)
            finally:
                release.set()
            deadline = time.monotonic() + 2.0
            while owner.operation_token(handle.operation_id) is not None:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.005)

        outcome = handle.wait(timeout=0)
        assert not outcome.ok and outcome.quarantined
        assert len(opened) == 1 and opened[0].closed
        assert not owner._resource_graph.quarantined()
        assert owner.audio_recorder is recorder and recorder._stream is None
        assert recorder._sound_file is archive and not archive.closed
        assert recorder._writer_thread is writer and writer.is_alive()
        device_id = owner._input_device_entries()[0]["id"]
        with patch("sounddevice.query_devices", side_effect=hardware_inventory):
            switched = owner._runtime.dispatch(
                command("switch_input", "after-clean-late-open", device_id=device_id)
            )
        assert switched.ok, switched.error
        assert owner.audio_recorder is not recorder
        assert owner.aec_capture is not old_aec
        assert owner._resource_graph.quarantined() == {}
        assert archive.closed and not writer.is_alive() and recorder.is_durably_closed
        assert owner.audio_recorder._stream.active
        assert owner.aec_capture.is_alive


def test_failed_aec_restore_surfaces_a_degraded_status(tmp_path, monkeypatch):
    _owner, runtime, original, _replacement, _mic, agg, statuses = _switch_owner(
        tmp_path, monkeypatch, start_input=_fail_start, restart_ok=False
    )
    assert not runtime.dispatch(command("switch_input", "switch", device_id=0)).ok
    assert not original.is_alive and agg.peak == 1 and agg.live == 0
    assert len(statuses) == 1 and statuses[0].startswith("AEC unavailable")


def test_committed_production_switch_never_overlaps_aggregates(tmp_path, monkeypatch):
    owner, runtime, original, replacement, *_rest = _switch_owner(
        tmp_path, monkeypatch, start_input=lambda *_a, **_k: 0
    )
    agg = _rest[1]
    assert runtime.dispatch(command("switch_input", "switch", device_id=0)).ok
    assert owner.aec_capture is replacement and original.stopped
    assert agg.peak == 1 and agg.live == 1


def test_failed_reopen_switch_retains_the_owner_recorder_factory(tmp_path, monkeypatch):
    owner, runtime, *_ = _switch_owner(
        tmp_path, monkeypatch, start_input=lambda *_a, **_k: 0
    )
    chosen = _HeadlessResource()
    calls = []

    def chosen_factory(**kwargs):
        calls.append(kwargs["output_path"])
        return chosen

    owner._recorder_factory = chosen_factory
    owner._audio_recorder = None
    assert runtime.dispatch(command("switch_input", "reopen", device_id=0)).ok
    assert owner.audio_recorder is chosen
    assert len(calls) == 1


def test_start_input_device_mic_muted_controls_start_paused_and_pause_count() -> None:
    """With mic_muted true, start_input_device calls the recorder's start with

    paused=True and its pause count equals 1; with mic_muted false it calls
    start with no arguments and the pause count equals 0.
    """
    from unittest.mock import MagicMock

    from scarecrow.devices.switching import start_input_device

    recorder_muted = MagicMock()
    start_input_device(recorder_muted, mic_muted=True, device_id=1)
    recorder_muted.start.assert_called_once_with(paused=True)
    assert recorder_muted.pause.call_count == 1

    recorder_unmuted = MagicMock()
    start_input_device(recorder_unmuted, mic_muted=False, device_id=1)
    recorder_unmuted.start.assert_called_once_with()
    assert recorder_unmuted.pause.call_count == 0

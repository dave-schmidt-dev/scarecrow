"""Input-switch polling, lease staleness, and default production switch wiring."""

from __future__ import annotations

import threading
import time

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

    owner, _runtime, original, replacement, mic, agg, statuses = _switch_owner(
        tmp_path, monkeypatch, start_input=lambda *_a, **_k: 0
    )
    stale = type("Token", (), {"operation_id": "stale", "generation": 0})()
    with pytest.raises(RuntimeError, match="stale"):
        owner._switch_input_admitted(0, stale)
    assert owner.aec_capture is original and original.is_alive
    assert replacement.stopped and mic.stopped
    assert agg.peak == 1 and agg.live == 1 and statuses == []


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

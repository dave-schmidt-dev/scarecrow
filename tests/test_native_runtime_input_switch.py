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

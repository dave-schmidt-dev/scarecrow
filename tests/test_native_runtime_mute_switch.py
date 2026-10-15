"""Mute/gain inventory and explicit input-switch factory bundling."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from scarecrow.capture_factories import CaptureFactories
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


def test_force_flush_mute_gain_inventory_and_switch(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    mic._opened_device_id = 1
    system = _HeadlessResource()
    aec = _HeadlessResource()
    batch = _HeadlessBatch()
    switched: list[int] = []
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: batch,
        device_provider=lambda: [
            {"name": "Output", "max_input_channels": 0},
            {"name": "Built-in Mic", "max_input_channels": 1},
        ],
        input_switcher=lambda device_id: switched.append(device_id) or "ok",
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("flush", "flush")).ok
    assert session.flushes == 1 and "pause-drain" in batch.calls
    assert runtime.dispatch(command("mute", "mute", source="mic", muted=True)).ok
    assert mic.paused and aec.paused
    assert batch.pause_sources[-1] == (aec, None)
    assert runtime.dispatch(command("mute", "unmute", source="mic", muted=False)).ok
    assert not mic.paused
    gain = runtime.dispatch(command("gain", "gain", source="sys", preset="high"))
    assert gain.ok and system._gain == 2.0
    inventory = runtime.dispatch(command("input_devices", "devices"))
    assert inventory.payload["devices"] == [{"id": 1, "name": "Built-in Mic"}]
    assert inventory.payload["active_device_id"] == 1
    unavailable = runtime.dispatch(
        command("switch_input", "missing-device", device_id=99)
    )
    assert unavailable.error_code.value == "unavailable"
    switch = runtime.dispatch(command("switch_input", "switch", device_id=1))
    assert switch.ok and switched == [1]


def test_explicit_factory_bundle_prepares_input_switch_with_injected_kwargs(
    tmp_path, monkeypatch
) -> None:
    """The native owner must adapt the public device command to the factory seam."""
    session = _HeadlessSession(tmp_path)
    old_mic = _HeadlessResource()
    old_aec = _HeadlessResource()
    new_mic = _HeadlessResource()
    replacement_aec = _HeadlessResource()
    batch = _HeadlessBatch()
    aec_resources = iter((old_aec, replacement_aec))
    switch_calls: list[dict[str, object]] = []

    def switcher(**kwargs):
        switch_calls.append(kwargs)
        return SimpleNamespace(mic_recorder=new_mic)

    factories = CaptureFactories(
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: old_mic,
        system_capture_factory=lambda **_kwargs: None,
        aec_factory=lambda **_kwargs: next(aec_resources),
        aggregate_factory=lambda **_kwargs: None,
        batch_factory=lambda **_kwargs: batch,
        device_provider=lambda: [{"name": "USB Mic", "max_input_channels": 1}],
        input_switcher=switcher,
        destroy_aggregate_factory=lambda **_kwargs: None,
    )

    def fake_start_input_device(_recorder, **kwargs):
        return kwargs["device_id"]

    monkeypatch.setattr("scarecrow.devices.start_input_device", fake_start_input_device)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        factories=factories,
        batch_factory=lambda **_kwargs: batch,
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)

    assert runtime.dispatch(command("start")).ok
    switch = runtime.dispatch(command("switch_input", "switch", device_id=0))

    assert switch.ok
    assert owner.audio_recorder is new_mic
    admitted_factories = switch_calls[0]["factories"]
    assert (
        admitted_factories.recorder_factory(
            output_path=session.audio_path_for_segment(2)
        )
        is old_mic
    )
    assert (
        replace(admitted_factories, recorder_factory=factories.recorder_factory)
        == factories
    )
    assert switch_calls == [
        {
            "new_mic_path": session.audio_path_for_segment(2),
            "device_id": 0,
            "device_name": "USB Mic",
            "cfg": owner._default_cfg(),
            "mic_muted": False,
            "pre_futures": [],
            "old_recorder": old_mic,
            "start_recorder": False,
            "require_old_stop": True,
            "factories": admitted_factories,
        }
    ]


def test_mute_while_paused_changes_policy_without_resuming_hardware(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    aec = _HeadlessResource()
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("pause", "pause")).ok
    assert mic.paused and aec.paused

    assert runtime.dispatch(command("mute", "mute-paused", source="mic", muted=True)).ok
    assert runtime.dispatch(
        command("mute", "unmute-paused", source="mic", muted=False)
    ).ok
    assert mic.paused and aec.paused

    assert runtime.dispatch(command("resume", "resume")).ok
    assert not mic.paused and not aec.paused


def test_paused_muted_source_stays_paused_on_resume_and_snapshot(tmp_path):
    from scarecrow.capture_preferences import CapturePreferencesStore

    session = _HeadlessSession(tmp_path)
    mic = _HeadlessResource()
    system = _HeadlessResource()
    resumes = []
    aec = _HeadlessResource()
    aec.resume = lambda **kwargs: resumes.append(kwargs)
    owner = ScarecrowHeadlessCaptureOwner(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: mic,
        sys_capture_factory=lambda **_kwargs: system,
        aec_factory=lambda **_kwargs: aec,
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        mic_tap_handle=type("Tap", (), {"sample_rate": 48_000})(),
    )
    runtime = RuntimeCoordinator(capture=owner)
    try:
        assert runtime.dispatch(command("start")).ok
        assert runtime.dispatch(command("pause", "pause")).ok
        assert runtime.dispatch(command("mute", "mic", source="mic", muted=True)).ok
        assert runtime.dispatch(command("mute", "sys", source="sys", muted=True)).ok
        assert mic.paused and system.paused and resumes == []
        before = runtime.dispatch(command("capture_snapshot", "reconnect-paused"))
        assert before.payload["paused"] is True
        assert before.payload["mute"]["mic"]["applied"] is True
        assert runtime.dispatch(command("resume", "resume")).ok
        assert mic.paused and system.paused
        assert resumes == [{"mic": False, "far": False}]
        after = runtime.dispatch(command("capture_snapshot", "reconnect-recording"))
        assert after.payload["paused"] is False
        assert after.payload["mute"]["sys"]["applied"] is True
    finally:
        runtime.shutdown()

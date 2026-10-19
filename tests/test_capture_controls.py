"""Injected inventory and owner snapshots without real audio devices."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import numpy as np
import pytest

from scarecrow.audio_app_inventory import AppObservation, AudioAppInventory
from scarecrow.capture_executor import CaptureExecutor, HeadlessCaptureExecutor
from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.config import Config
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.native_runtime.primitives import NullCaptureOwner
from scarecrow.runtime_protocol import RuntimeState
from tests._native_runtime_support import command
from tests.test_routing_activation import production_owner as production_owner
from tests.test_system_routing_boundary import staged_capture as staged_capture


def test_snapshots_are_lazy_for_headless_null_and_adapter(tmp_path):
    def forbidden():
        pytest.fail("snapshot called hardware/provider constructor")

    for index, owner_type in enumerate(
        (HeadlessCaptureExecutor, NullCaptureOwner, CaptureExecutor)
    ):
        inventory = AudioAppInventory(forbidden)
        owner = owner_type(
            preferences_store=CapturePreferencesStore(tmp_path / f"prefs-{index}.json"),
            app_inventory=inventory,
        )
        runtime = RuntimeCoordinator(capture=owner)
        response = runtime.dispatch(command("capture_snapshot"))
        assert response.ok
        assert response.payload["inventory"]["availability"] == "unavailable"
        assert response.payload["routing"]["applied"] is None
        assert response.payload["routing"]["timing"]["availability"] == "unavailable"
        runtime.shutdown()


def test_desired_routing_persists_without_applied_receipt_and_reconnect(tmp_path):
    owner = HeadlessCaptureExecutor(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json")
    )
    runtime = RuntimeCoordinator(capture=owner)
    updated = runtime.dispatch(
        command(
            "capture_preferences_update",
            changes={
                "routing_mode": "include",
                "include_bundle_ids": ["app.music"],
            },
            expected_revision=0,
        )
    )
    assert updated.ok
    assert updated.payload["routing"]["state"] == "unsupported"
    assert updated.payload["routing"]["applied"] is None
    stale = runtime.dispatch(
        command(
            "capture_preferences_update",
            "stale",
            changes={"routing_mode": "exclude"},
            expected_revision=0,
        )
    )
    assert not stale.ok and stale.error_code.value == "stale"
    invalid = runtime.dispatch(
        command(
            "capture_preferences_update",
            "invalid",
            changes={"sys_gain": "boost"},
            expected_revision=1,
        )
    )
    assert not invalid.ok and invalid.error_code.value == "invalid_command"
    reconnected = runtime.dispatch(command("capture_snapshot", "reconnect"))
    assert reconnected.payload == updated.payload
    runtime.shutdown()


def test_running_output_exit_failure_pid_reuse_and_saved_bundle(tmp_path):
    rows = [AppObservation("app.old", 41, output_active=False)]
    inventory = AudioAppInventory(lambda: rows)
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    store.update({"include_bundle_ids": ["app.old"]}, 0)
    inventory.refresh()
    assert inventory.snapshot()["apps"][0]["running"] is True
    assert inventory.snapshot()["apps"][0]["output_active"] is False
    rows[:] = [AppObservation("app.old", 41, output_active=True)]
    inventory.refresh()
    assert inventory.snapshot()["apps"][0]["output_active"] is True
    rows[:] = [AppObservation("app.old", 41, running=False, output_active=False)]
    inventory.refresh()
    assert inventory.snapshot()["apps"][0]["running"] is False
    rows[:] = [AppObservation("app.new", 41)]
    inventory.refresh()
    assert inventory.snapshot()["apps"][0]["bundle_id"] == "app.new"
    assert store.snapshot().include_bundle_ids == ("app.old",)
    rows[:] = [None]
    inventory.refresh()
    failed = inventory.snapshot()
    assert failed["availability"] == "unavailable" and failed["error"]
    assert failed["apps"][0]["bundle_id"] == "app.new"
    assert inventory.snapshot(expected_revision=0)["availability"] == "stale"


def test_observer_generation_fences_stale_membership_and_close():
    callbacks, removed = [], []
    entered, release = threading.Event(), threading.Event()
    calls = 0

    def subscribe(callback):
        callbacks.append(callback)
        return lambda: removed.append(True)

    def provider():
        nonlocal calls
        calls += 1
        if calls == 2:
            entered.set()
            assert release.wait(3)
            return [AppObservation("app.stale", 55)]
        return [AppObservation("app.current", 56)]

    inventory = AudioAppInventory(
        provider, process_subscribe=subscribe, workspace_subscribe=subscribe
    )
    inventory.start()
    assert len(callbacks) == 2
    thread = threading.Thread(target=callbacks[0])
    thread.start()
    assert entered.wait(3)
    callbacks[1]()
    release.set()
    thread.join(3)
    assert not thread.is_alive()
    assert inventory.snapshot()["apps"][0]["bundle_id"] == "app.current"
    inventory.close()
    assert len(removed) == 2
    revision = inventory.snapshot()["revision"]
    callbacks[0]()
    assert inventory.snapshot()["revision"] == revision


def test_self_identity_cannot_be_selected_and_survives_pid_reuse(tmp_path):
    rows = [AppObservation("app.self", 9)]
    inventory = AudioAppInventory(lambda: rows, self_pids={9})
    inventory.refresh()
    owner = HeadlessCaptureExecutor(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
        app_inventory=inventory,
    )
    assert owner.capture_inventory()["apps"][0]["selectable"] is False
    rows[:] = [AppObservation("app.self", 10), AppObservation("app.other", 9)]
    inventory.refresh()
    with pytest.raises(ValueError, match="self identity"):
        owner.update_capture_preferences({"include_bundle_ids": ["app.self"]}, 0)
    assert owner.capture_preferences()["revision"] == 0


@pytest.mark.parametrize("preset,gain", [("low", 0.5), ("normal", 1.0), ("high", 2.0)])
def test_synthetic_pcm_archive_and_pre_gain_vad_unchanged(tmp_path, preset, gain):
    from scarecrow.sys_audio import SystemAudioCapture

    capture = SystemAudioCapture(tmp_path / "synthetic.wav", sample_rate=48000)
    owner = HeadlessCaptureExecutor(
        cfg=Config(MIC_GAIN=1.0, SYS_GAIN=1.0, DEFAULT_RECORDINGS_DIR=tmp_path),
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
    )
    owner._session = SimpleNamespace(append_event=lambda _: None)
    owner._recording = True
    owner._sys_capture = capture
    capture._recording = True
    owner.set_gain("sys", preset)
    capture.ingest_frames(np.full(1024, 1000 / 32768.0, dtype=np.float32))
    tag, raw = capture._write_queue.get_nowait()
    assert tag == "audio" and np.all(raw == 1000)
    pcm, energies = capture.drain_buffer_with_energies()
    assert np.all(pcm == pytest.approx(gain * 1000 / 32768.0))
    assert energies == pytest.approx([1000 / 32768.0], rel=1e-5)
    assert owner.capture_controls_snapshot()["gain"]["sys"]["applied"] == gain


def test_failed_control_is_visible_after_reconnect(tmp_path):
    owner = HeadlessCaptureExecutor(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json")
    )
    owner._recording = True
    owner._session = SimpleNamespace(append_event=lambda _: None)

    def fail():
        raise RuntimeError("synthetic pause failure")

    owner._audio_recorder = SimpleNamespace(pause=fail)
    owner._stt_source = lambda: owner._audio_recorder
    runtime = RuntimeCoordinator(capture=owner)
    # The owner failure is observed through the shared command path.
    runtime._state = RuntimeState.RECORDING
    response = runtime.dispatch(command("mute", source="mic", muted=True))
    assert not response.ok
    snapshot = runtime.dispatch(command("capture_snapshot", "reconnect"))
    assert snapshot.ok
    assert snapshot.payload["mute"]["mic"] == {
        "state": "failed",
        "desired": True,
        "applied": None,
        "error": "mute application failed",
    }
    owner._recording = False
    runtime._state = RuntimeState.IDLE
    runtime.shutdown()


def test_executor_cannot_acquire_second_runtime_authority(tmp_path):
    owner = HeadlessCaptureExecutor(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json")
    )
    runtime = RuntimeCoordinator(capture=owner)
    with pytest.raises(RuntimeError, match="runtime authority"):
        RuntimeCoordinator(capture=owner)
    assert owner._runtime is runtime
    assert owner._capture_controls_runtime is runtime
    runtime.shutdown()


def test_owner_subscribes_to_injected_workspace_and_process_changes(tmp_path):
    callbacks, removed = [], []
    calls = []

    def subscribe(callback):
        callbacks.append(callback)
        return lambda: removed.append(True)

    def provider():
        calls.append(True)
        return [AppObservation("app.new", 42)]

    inventory = AudioAppInventory(
        provider, process_subscribe=subscribe, workspace_subscribe=subscribe
    )
    owner = HeadlessCaptureExecutor(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
        app_inventory=inventory,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert len(callbacks) == 2 and calls == []
    callbacks[0]()
    assert (
        runtime.dispatch(command("capture_snapshot")).payload["inventory"]["apps"][0][
            "bundle_id"
        ]
        == "app.new"
    )
    runtime.shutdown()
    assert len(removed) == 2
    callbacks[1]()
    assert calls == [True]


def test_inventory_failure_and_invalid_revision_are_typed(tmp_path):
    inventory = AudioAppInventory(lambda: [None])
    inventory.refresh()
    owner = NullCaptureOwner(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
        app_inventory=inventory,
    )
    runtime = RuntimeCoordinator(capture=owner)
    response = runtime.dispatch(command("capture_inventory"))
    assert response.payload["availability"] == "unavailable"
    assert response.payload["error"]
    stale = runtime.dispatch(command("capture_inventory", "stale", expected_revision=0))
    assert stale.payload["availability"] == "stale"
    bad = runtime.dispatch(
        command("capture_inventory", "invalid", expected_revision=True)
    )
    assert not bad.ok and bad.error_code.value == "invalid_command"
    runtime.shutdown()


def test_socket_reconnect_reads_same_authoritative_owner(tmp_path):
    import socket

    from scarecrow.native_bridge import NativeBridgeServer, encode_frame
    from tests._native_bridge_support import recv_frame, recv_until

    owner = NullCaptureOwner(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json")
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(
        command(
            "capture_preferences_update",
            changes={"include_bundle_ids": ["app.saved"]},
            expected_revision=0,
        )
    ).ok
    server = NativeBridgeServer(tmp_path / "unused.sock", runtime=runtime)
    snapshots = []
    try:
        for index in range(2):
            client, peer = socket.socketpair()
            client.settimeout(3)
            thread = threading.Thread(target=server.serve_connection, args=(peer,))
            thread.start()
            try:
                client.sendall(encode_frame({"type": "hello", "versions": [1]}))
                hello = recv_frame(client)
                assert "capture_snapshot" in hello["capabilities"]
                client.sendall(
                    encode_frame(
                        {
                            "type": "command",
                            "command": "capture_snapshot",
                            "request_id": f"snapshot-{index}",
                        }
                    )
                )
                reply = recv_until(
                    client,
                    lambda frame, index=index: (
                        frame.get("request_id") == f"snapshot-{index}"
                    ),
                )
                assert reply["ok"]
                snapshots.append(reply["payload"])
            finally:
                client.close()
                thread.join(3)
                assert not thread.is_alive()
        assert snapshots[0] == snapshots[1] == owner.capture_controls_snapshot()
        assert owner._capture_controls_runtime is runtime
    finally:
        server.close()


def test_corrupt_and_write_denied_commands_fail_then_reconcile(tmp_path, monkeypatch):
    path = tmp_path / "prefs.json"
    owner = NullCaptureOwner(preferences_store=CapturePreferencesStore(path))
    runtime = RuntimeCoordinator(capture=owner)
    path.write_bytes(b"broken original")
    try:
        response = runtime.dispatch(command("capture_preferences"))
        assert not response.ok
        assert path.read_bytes() == b"broken original"
        path.unlink()  # Explicit synthetic owner recovery, never store recovery.

        def deny(*_args):
            raise PermissionError("synthetic write denied")

        monkeypatch.setattr("scarecrow.capture_preferences.os.replace", deny)
        response = runtime.dispatch(
            command(
                "capture_preferences_update",
                "denied",
                changes={"mic_gain": "high"},
                expected_revision=0,
            )
        )
        assert not response.ok and response.error_code.value == "unavailable"
        snapshot = runtime.dispatch(command("capture_snapshot", "reconnect"))
        assert snapshot.ok
        assert snapshot.payload["preferences"]["mic_gain"] == "normal"
        assert snapshot.payload["preferences"]["revision"] == 0
    finally:
        runtime.shutdown()


@pytest.mark.parametrize(
    "saved", [("low", "high"), ("normal", "low"), ("high", "normal")]
)
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("muted", [(True, False), (False, True), (True, True)])
def test_start_callbacks_obey_retained_mutes_and_saved_gains(
    tmp_path, saved, restart, muted
):
    from scarecrow.capture_preferences import GAIN_PRESETS
    from tests._native_runtime_support import (
        _HeadlessBatch,
        _HeadlessResource,
        _HeadlessSession,
    )

    cfg = Config(
        MIC_GAIN=7.0,
        SYS_GAIN=9.0,
        RECORDING_SAMPLE_RATE=48000,
        DEFAULT_RECORDINGS_DIR=tmp_path,
    )
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    constructed, resources = [], []

    class Source(_HeadlessResource):
        def __init__(self, source, source_cfg):
            super().__init__()
            self.source, self.cfg = source, source_cfg
            self.near = self.far = 0.0
            self.policy = {"mic": False, "far": False}
            constructed.append((source, cfg.MIC_GAIN, cfg.SYS_GAIN))
            resources.append(self)

        def _callback(self):
            if self.source == "aec":
                self.near += 0.0 if self.policy["mic"] else self.cfg.MIC_GAIN
                self.far += 0.0 if self.policy["far"] else self.cfg.SYS_GAIN
            elif not self.paused:
                self.near += self.cfg.MIC_GAIN

        def ingest_frames(self, _frames):
            if not self.paused:
                self.far += self._gain

        def start(self):
            self.start_gains = (cfg.MIC_GAIN, cfg.SYS_GAIN)
            if self.source != "aec":
                self.paused = False  # Production raw/system start resets this bit.
            self.started = True
            if self.source == "sys":
                self.ingest_frames(None)
            else:
                self._callback()  # Deliver PCM synchronously inside start.

        def pause(self, **policy):
            if self.source == "aec":
                for key, value in policy.items():
                    self.policy[key] |= value
            else:
                self.paused = True

    sessions = []

    def session_factory(**_kwargs):
        directory = tmp_path / str(len(sessions))
        directory.mkdir()
        session = _HeadlessSession(directory)
        sessions.append(session)
        return session

    if restart:
        store.update({"mic_gain": saved[0], "sys_gain": saved[1]}, 0)
        store = CapturePreferencesStore(store.path)
    owner = HeadlessCaptureExecutor(
        cfg=cfg,
        preferences_store=store,
        session_factory=session_factory,
        recorder_factory=lambda **kw: Source("mic", kw["cfg"]),
        sys_capture_factory=lambda **_kw: Source("sys", cfg),
        aec_factory=lambda **kw: Source("aec", kw["cfg"]),
        batch_factory=lambda **_kw: _HeadlessBatch(),
        mic_tap_handle=SimpleNamespace(sample_rate=48000),
    )

    def finish_postprocessing(callback):
        owner.complete_postprocessing()
        callback(True, None)
        return True

    owner.begin_postprocessing = finish_postprocessing
    owner._poll_loop = lambda: None
    owner._aggregate_factory = lambda *_args, **_kwargs: SimpleNamespace(
        sample_rate=48000
    )
    runtime = RuntimeCoordinator(capture=owner, recordings_root=tmp_path)
    expected = tuple(GAIN_PRESETS[value] for value in saved)
    try:
        if not restart:
            updated = runtime.dispatch(
                command(
                    "capture_preferences_update",
                    changes={"mic_gain": saved[0], "sys_gain": saved[1]},
                    expected_revision=0,
                )
            )
            assert updated.ok and expected == (cfg.MIC_GAIN, cfg.SYS_GAIN)
        assert runtime.dispatch(command("start")).ok
        mic, system, aec = resources
        assert (mic.near, system.far, aec.near, aec.far) == (*expected, *expected)
        for source, value in zip(("mic", "sys"), muted, strict=True):
            assert runtime.dispatch(command("mute", source=source, muted=value)).ok
        assert runtime.dispatch(command("stop")).ok
        assert runtime.start_pending_postprocessing()
        assert runtime.dispatch(command("start", "second")).ok
        mic, system, aec = resources[-3:]
        signals = tuple(
            0.0 if mute else gain for mute, gain in zip(muted, expected, strict=True)
        )
        assert (mic.near, system.far, aec.near, aec.far) == (*signals, *signals)
        assert aec.policy == {"mic": muted[0], "far": muted[1]}
        assert all(row[1:] == expected for row in constructed)
        assert all(resource.start_gains == expected for resource in resources)
        snapshot = owner.capture_controls_snapshot()
        assert snapshot["paused"] is False
        for source, mute, gain in zip(("mic", "sys"), muted, expected, strict=True):
            assert snapshot["mute"][source]["applied"] is mute
            assert snapshot["gain"][source]["applied"] == gain
            assert snapshot["gain"][source]["state"] == "applied"
    finally:
        runtime.shutdown()


def test_direct_preference_edit_queues_owner_work_without_synchronous_reconcile(
    tmp_path,
    monkeypatch,
):
    owner = HeadlessCaptureExecutor(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json")
    )
    runtime = RuntimeCoordinator(capture=owner)
    calls = []
    monkeypatch.setattr(
        owner._tap_routing, "reconcile", lambda *args: calls.append(args)
    )
    try:
        result = owner.update_capture_preferences({"routing_mode": "include"}, 0)
        assert result["preferences"]["routing_mode"] == "include"
        assert not calls
        assert owner._system_boundary is None
        assert owner._system_capture_mode == "legacy_unqualified"
        assert owner._tap_routing._requested == 1
        assert result["routing"]["applied"] is None
    finally:
        runtime.shutdown()


def test_owner_worker_publishes_only_fully_bound_lazy_boundary(tmp_path, monkeypatch):
    owner = HeadlessCaptureExecutor(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json")
    )
    runtime = RuntimeCoordinator(capture=owner)
    caller, installed = threading.get_ident(), []
    original = owner._tap_routing._install_boundary

    def observed(preferences):
        installed.append(threading.get_ident())
        original(preferences)

    monkeypatch.setattr(owner._tap_routing, "_install_boundary", observed)
    try:
        owner.update_capture_preferences({"routing_mode": "include"}, 0)
        assert owner._system_boundary is None
        response = runtime.dispatch(
            command(
                "capture_preferences_update",
                changes={"exclude_bundle_ids": ["com.example.other"]},
                expected_revision=1,
            )
        )
        assert response.ok and installed and installed[0] != caller
        assert owner._system_boundary is not None
        assert owner._system_capture_mode == "strict"
        owner._system_boundary.known = True
        response = runtime.dispatch(
            command(
                "capture_preferences_update",
                changes={"mic_gain": "high"},
                expected_revision=2,
            )
        )
        assert response.ok and not owner._system_boundary.reference_ready
    finally:
        runtime.shutdown()


def test_stage_registration_never_holds_capture_lock_and_stop_is_bounded(
    staged_capture, monkeypatch
):
    import time

    capture, boundary, _current, _receipts, _completed, _acknowledged = staged_capture
    assert boundary.admit_intake(capture._clock, current=lambda: True)
    stage = boundary.stage_ticket
    unlocked = []

    def checked(ticket, epoch):
        acquired = capture._lock.acquire(blocking=False)
        unlocked.append(acquired)
        if acquired:
            capture._lock.release()
        return stage(ticket, epoch)

    monkeypatch.setattr(boundary, "stage_ticket", checked)
    capture.ingest_frames(np.full(160, 0.25, np.float32))
    capture.stop(deadline=time.monotonic() + 1)
    assert unlocked == [True] and capture.is_durably_closed


def test_synthetic_include_recovery_then_verified_all_restore_with_closed_host_gate(
    production_owner,
    staged_capture,
    monkeypatch,
):
    """Controlled policy admits software integration, never native CATap evidence."""
    from dataclasses import replace

    from scarecrow.routing_activation import binding_reason
    from scarecrow.system_routing_boundary import attach_boundary

    rig = production_owner
    capture, boundary, _current, _receipts, _completed, _acknowledged = staged_capture
    owner, routing = rig.owner, rig.owner._tap_routing
    owner._system_boundary, owner._sys_capture = boundary, capture
    owner._qualified_app_audio_route = "same-tap"
    cfg = SimpleNamespace(ROUTING_HOST_GATE_OPEN=True)
    monkeypatch.setattr(owner, "_default_cfg", lambda: cfg)
    native_policy = binding_reason
    controlled = {}
    verify = routing.adapter.verify_production

    def synthetic_verify(*args, expected, **kwargs):
        result = verify(*args, expected=expected, **kwargs)
        assert result["receipt"] is None  # Real policy did not mint native evidence.
        receipt = replace(expected, evidence_kind="explicit-synthetic-restore-test")
        assert native_policy(receipt, expected) is not None
        controlled[id(receipt)] = (receipt, expected)
        return {**result, "receipt": receipt}

    monkeypatch.setattr(routing.adapter, "verify_production", synthetic_verify)
    monkeypatch.setattr(
        "scarecrow.routing_activation.binding_reason",
        lambda receipt, expected: (
            None
            if controlled.get(id(receipt)) == (receipt, expected)
            else "synthetic mismatch"
        ),
    )
    attach_boundary(owner)
    result = rig.runtime.dispatch(
        command(
            "capture_preferences_update",
            changes={
                "routing_mode": "include",
                "include_bundle_ids": ["com.example.app"],
            },
            expected_revision=0,
        )
    )
    assert result.ok and boundary.reference_ready and routing._filter_attempted
    completed = threading.Event()
    tail = capture._ingest_tail

    def observed(*args):
        tail(*args)
        completed.set()

    monkeypatch.setattr(capture, "_ingest_tail", observed)
    capture.ingest_frames(np.full(160, 0.25, np.float32))
    assert completed.wait(1)
    assert routing.activation(capture.source_clock_ack)["applied"] is True
    detailed = owner.capture_controls_snapshot(routing_details_version=1)
    assert (
        detailed["routing"]["applied"] is None
    )  # Synthetic receipt stays unqualified.
    assert detailed["routing"]["receipt"] is None
    owner._capture_generation = 2
    assert routing.activation(capture.source_clock_ack)["applied"] is None
    owner._capture_generation = 1
    assert routing.activation(capture.source_clock_ack)["applied"] is True
    boundary.fail_intake("synthetic transient failure")
    assert boundary.take_recovery_request() and not boundary.take_recovery_request()
    routing.request_refresh(recovery=True)
    routing.flush_requested()
    assert routing._pending.wait(2).ok and boundary.reference_ready
    cfg.ROUTING_HOST_GATE_OPEN = False
    result = rig.runtime.dispatch(
        command(
            "capture_preferences_update",
            changes={"routing_mode": "all"},
            expected_revision=1,
        )
    )
    assert result.ok and boundary.reference_ready
    assert routing._baseline_restored and not routing._filter_attempted
    assert routing._binding_receipt.evidence_kind == "explicit-synthetic-restore-test"
    assert capture._clock_context.routing_revision == "2"
    completed.clear()
    capture.ingest_frames(np.full(160, 0.5, np.float32))
    assert completed.wait(1) and capture.source_clock_ack.archive_sample_start == 160
    # Closed filter gate never becomes a claimed applied filter, even on restore.
    assert routing.activation(capture.source_clock_ack)["applied"] is None
    effects = (len(rig.api.calls), len(rig.observations))
    snapshot = owner._preferences_store.snapshot()
    assert routing.reconcile(None, snapshot)["state"] == "verified"
    assert effects == (len(rig.api.calls), len(rig.observations))
    assert boundary.reference_ready


@pytest.mark.parametrize("version", [None, 1, True, "1", 0, 2, 1.0])
def test_routing_details_negotiation_retains_legacy_and_never_promotes_intent(
    tmp_path, version
):
    owner = HeadlessCaptureExecutor(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json")
    )
    runtime = RuntimeCoordinator(capture=owner)
    option = {} if version is None else {"routing_details_version": version}
    try:
        response = runtime.dispatch(command("capture_snapshot", **option))
        valid = version is None or (type(version) is int and version == 1)
        assert response.ok is valid
        if not valid:
            assert response.error_code.value == "invalid_command"
            return
        assert ("routing_details_version" in response.payload) is (version == 1)
        assert response.payload["routing"]["applied"] is None
        updated = runtime.dispatch(
            command(
                "capture_preferences_update",
                changes={"routing_mode": "include"},
                expected_revision=0,
                **option,
            )
        )
        assert updated.ok and updated.payload["routing"]["state"] == "unsupported"
        assert updated.payload["routing"]["applied"] is None
        legacy = runtime.dispatch(command("capture_snapshot"))
        assert (
            "receipt" not in legacy.payload["routing"]
            and "binding" not in legacy.payload["routing"]
        )
        assert legacy.payload["gain"] == updated.payload["gain"]
    finally:
        runtime.shutdown()


def test_capture_payload_version_validation_precedes_owner_effects(tmp_path):
    owner = HeadlessCaptureExecutor(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json")
    )
    runtime = RuntimeCoordinator(capture=owner)
    try:
        for extra in (
            {"routing_details_version": False},
            {"routing_details_version": 1, "extra": 1},
        ):
            result = runtime.dispatch(
                command(
                    "capture_preferences_update",
                    changes={"routing_mode": "include"},
                    expected_revision=0,
                    **extra,
                )
            )
            assert not result.ok and owner.capture_preferences()["revision"] == 0
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("done,state", [(False, "pending"), (True, "failed")])
def test_routing_details_completed_handle_does_not_stay_pending(
    tmp_path, monkeypatch, done, state
):
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    store.update({"routing_mode": "include"}, 0)
    owner = HeadlessCaptureExecutor(preferences_store=store)
    monkeypatch.setattr(
        owner, "_default_cfg", lambda: SimpleNamespace(ROUTING_HOST_GATE_OPEN=True)
    )
    owner._tap_routing._pending = SimpleNamespace(done=done)
    try:
        routing = owner.capture_controls_snapshot(routing_details_version=1)["routing"]
        assert routing["state"] == state
        assert routing["applied"] is None and routing["receipt"] is None
        assert owner.capture_controls_snapshot()["routing"]["state"] == "unsupported"
    finally:
        owner.close_capture_controls()


def test_busy_boundary_observers_defer_without_losing_recovery_or_events():
    from scarecrow.system_routing_boundary import SystemRoutingBoundary

    events = []
    boundary = SystemRoutingBoundary(publish=events.append)
    boundary.known = boundary._recovery_pending = True
    boundary._event("synthetic")
    entered, release = threading.Event(), threading.Event()

    def hold():
        with boundary._lock:
            entered.set()
            release.wait(2)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert entered.wait(1)
        assert not boundary.reference_ready
        assert not boundary.take_recovery_request()
        boundary.flush_events()
        assert not events and boundary._recovery_pending and boundary._events
    finally:
        release.set()
        thread.join(1)
    assert not thread.is_alive() and boundary.reference_ready
    assert boundary.take_recovery_request() and not boundary.take_recovery_request()
    boundary.flush_events()
    assert [event["type"] for event in events] == ["synthetic"]

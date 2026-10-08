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
    owner._aggregate_factory = lambda: SimpleNamespace(sample_rate=48000)
    runtime = RuntimeCoordinator(capture=owner)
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


def _synthetic_callback_source(source, path, cfg):
    """Keep production PCM paths; replace only hardware/writer startup."""
    from scarecrow.recorder import AudioRecorder
    from scarecrow.sys_audio import SystemAudioCapture

    callback_context = threading.local()
    raw = np.full((128, 1), 1000, dtype=np.int16)
    if source == "mic":
        resource = AudioRecorder(path, sample_rate=48000, channels=1, cfg=cfg)
    else:
        resource = SystemAudioCapture(path, sample_rate=48000)
        resource._gain = cfg.SYS_GAIN

    def emit():
        callback_context.active = True
        try:
            if source == "mic":
                resource._callback(raw.copy(), len(raw), None, None)
            else:
                resource.ingest_frames(raw.reshape(-1).astype(np.float32) / 32768.0)
        finally:
            callback_context.active = False

    def stream_operation():
        assert not getattr(callback_context, "active", False), (
            "stream lifecycle called from PortAudio callback"
        )

    if source == "mic":
        resource._stream = SimpleNamespace(
            stop=stream_operation, start=stream_operation, close=stream_operation
        )

    def start():
        resource._recording = True
        resource._paused = False  # Real start resets the pre-start pause bit.
        emit()  # Policy must already be installed when start delivers PCM.

    resource.start = start
    return resource, emit


@pytest.fixture
def actual_callback_owner(tmp_path, source, preset):
    """Admit the sole owner with real mic/system PCM paths and no live IO."""
    from scarecrow.config import Config
    from tests._native_runtime_support import (
        _HeadlessBatch,
        _HeadlessResource,
        _HeadlessSession,
    )

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path)
    cfg.MIC_GAIN, cfg.SYS_GAIN = 7.0, 9.0
    session = _HeadlessSession(tmp_path)
    resources, callbacks = {}, {}

    def factory(kind, **kwargs):
        resource, emit = _synthetic_callback_source(kind, kwargs["output_path"], cfg)
        resources[kind], callbacks[kind] = resource, emit
        return resource

    from tests._capture_control_provenance import CallbackProvenance

    owner = HeadlessCaptureExecutor(
        cfg=cfg,
        system_provenance=CallbackProvenance(lambda: owner._system_boundary.revision),
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
        session_factory=lambda **_kw: session,
        recorder_factory=lambda **kw: factory("mic", **kw),
        sys_capture_factory=lambda **kw: factory("sys", **kw),
        aec_factory=lambda **_kw: _HeadlessResource(),
        batch_factory=lambda **_kw: _HeadlessBatch(),
        mic_tap_handle=SimpleNamespace(sample_rate=48000),
    )
    owner._poll_loop = lambda: None
    owner._desired_mutes = {"mic": True, "sys": True}
    runtime = RuntimeCoordinator(capture=owner)
    try:
        assert runtime.dispatch(
            command(
                "capture_preferences_update",
                changes={"mic_gain": preset, "sys_gain": preset},
                expected_revision=0,
            )
        ).ok
        assert runtime.dispatch(command("start")).ok
        baseline, _baseline_emit = _synthetic_callback_source(
            source, tmp_path / "baseline.wav", cfg
        )
        baseline.start()
        baseline_archive = baseline._write_queue.get_nowait()
        baseline_stt = baseline.drain_buffer_with_energies()
        baseline.stop()

        def emit():
            if source == "sys":
                # Exercise the owner's existing far tee, with no new producer.
                assert owner._far_sink_holder.deliver(
                    np.full(128, 1000 / 32768.0, dtype=np.float32)
                )
            else:
                callbacks[source]()

        yield SimpleNamespace(
            runtime=runtime,
            resource=resources[source],
            emit=emit,
            baseline_archive=baseline_archive,
            baseline_stt=baseline_stt,
            cfg=cfg,
        )
    finally:
        runtime.shutdown()


def _assert_silent_callback_block(resource, count):
    """One delivered block conserves archive length and callback liveness."""
    tag, samples = resource._write_queue.get_nowait()
    assert tag == "silence"
    assert samples.size == 128 and samples.dtype == np.int16
    assert np.count_nonzero(samples) == 0
    assert resource._write_queue.empty()  # Exactly one archive item per block.
    assert resource.buffer_seconds == 0.0
    assert resource.drain_buffer_with_energies() is None
    progress = resource.capture_progress
    assert progress["frame_count"] == count
    assert 0 < progress["first_frame_at"] <= progress["last_frame_at"]
    if hasattr(resource, "_ingest_inflight"):
        assert resource._ingest_inflight == 0
    else:
        assert resource.has_received_callback


def _assert_unmuted_callback_block(harness, gain):
    """Saved gain changes STT PCM while archive and VAD retain raw levels."""
    tag, samples = harness.resource._write_queue.get_nowait()
    assert tag == harness.baseline_archive[0] == "audio"
    assert samples.size == 128 and np.all(samples == 1000)
    np.testing.assert_array_equal(samples, harness.baseline_archive[1])
    assert harness.resource._write_queue.empty()
    pcm, energies = harness.resource.drain_buffer_with_energies()
    np.testing.assert_array_equal(pcm, harness.baseline_stt[0])
    assert np.all(pcm == pytest.approx(gain * 1000 / 32768.0))
    assert energies == harness.baseline_stt[1]
    assert energies == pytest.approx([1000 / 32768.0], rel=1e-5)


@pytest.mark.parametrize("source", ["mic", "sys"])
@pytest.mark.parametrize("preset,gain", [("low", 0.5), ("normal", 1.0), ("high", 2.0)])
def test_actual_callbacks_preserve_muted_archive_and_progress(
    actual_callback_owner, source, preset, gain
):
    harness = actual_callback_owner
    assert (gain, gain) == (harness.cfg.MIC_GAIN, harness.cfg.SYS_GAIN)
    _assert_silent_callback_block(harness.resource, 1)  # Synchronous start block.
    harness.emit()
    _assert_silent_callback_block(harness.resource, 2)  # Retained mute block.
    assert harness.runtime.dispatch(command("mute", source=source, muted=False)).ok
    harness.emit()
    _assert_unmuted_callback_block(harness, gain)
    assert harness.resource.capture_progress["frame_count"] == 1
    assert harness.runtime.dispatch(command("mute", source=source, muted=True)).ok
    harness.emit()
    _assert_silent_callback_block(harness.resource, 2)  # Later active mute block.
    assert harness.runtime.dispatch(command("mute", source=source, muted=False)).ok
    harness.emit()
    _assert_unmuted_callback_block(harness, gain)


@pytest.mark.parametrize("source", ["mic", "sys"])
@pytest.mark.parametrize("preset,gain", [("high", 2.0)])
def test_actual_callback_unmute_serializes_policy_and_pause_bit(
    actual_callback_owner, source, preset, gain, monkeypatch
):
    harness = actual_callback_owner
    resource, runtime = harness.resource, harness.runtime
    owner = runtime.capture
    captured, release, acknowledged = (threading.Event() for _ in range(3))
    waiting, completed = threading.Event(), threading.Event()
    resume_context = threading.local()
    errors, responses = [], []
    original_lock, original_resume = resource._lock, resource.resume

    class ObservedLock:
        def __enter__(self):
            acquired = original_lock.acquire(blocking=False)
            if not acquired and getattr(resume_context, "active", False):
                # A failed atomic acquisition proves contention, not elapsed time.
                waiting.set()
                acknowledged.set()
            if not acquired:
                assert original_lock.acquire(timeout=5), "callback lock deadlock"
            return self

        def __exit__(self, *_args):
            original_lock.release()

    class CapturedMute:
        def __bool__(self):
            value = True  # Capture policy before the unmute overwrites the field.
            captured.set()
            assert release.wait(5), "callback barrier was not released"
            return value

    def resume():
        resume_context.active = True
        try:
            original_resume()
        finally:
            resume_context.active = False

    def run_callback():
        try:
            harness.emit()
        except BaseException as exc:
            errors.append(exc)

    def unmute():
        try:
            responses.append(
                runtime.dispatch(command("mute", source=source, muted=False))
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            completed.set()
            acknowledged.set()

    _assert_silent_callback_block(resource, 1)
    monkeypatch.setattr(resource, "_lock", ObservedLock())
    monkeypatch.setattr(resource, "resume", resume)
    monkeypatch.setattr(owner, f"_{source}_muted", CapturedMute())
    callback_thread = threading.Thread(target=run_callback, daemon=True)
    unmute_thread = threading.Thread(target=unmute, daemon=True)
    try:
        callback_thread.start()
        assert captured.wait(5)
        unmute_thread.start()
        assert acknowledged.wait(5), (
            "neither unmute completion nor lock wait acknowledged"
        )
        # OLD guard acknowledges completion here; NEW guard proves lock wait.
        assert waiting.is_set() or completed.is_set()
    finally:
        release.set()
        for thread in (callback_thread, unmute_thread):
            if thread.ident is not None:
                thread.join(5)
        assert not callback_thread.is_alive(), "original callback deadlocked"
        assert not unmute_thread.is_alive(), "coordinator unmute deadlocked"
    assert not errors, errors
    assert len(responses) == 1 and responses[0].ok
    snapshot = runtime.dispatch(command("capture_snapshot"))
    assert snapshot.ok and snapshot.payload["mute"][source]["applied"] is False
    # Discard only the raced block; the next block must use real normal PCM.
    resource._write_queue.get_nowait()
    assert resource._write_queue.empty()
    resource.drain_buffer_with_energies()
    before = resource.capture_progress["frame_count"]
    harness.emit()
    _assert_unmuted_callback_block(harness, gain)
    assert resource._paused is False
    assert waiting.is_set(), "mute policy read was outside the resume lock"
    progress = resource.capture_progress
    assert progress["frame_count"] == before + 1
    assert 0 < progress["first_frame_at"] <= progress["last_frame_at"]


@pytest.mark.parametrize("source", ["mic", "sys"])
@pytest.mark.parametrize("preset,gain", [("high", 2.0)])
def test_actual_callback_global_pause_survives_unmute(
    actual_callback_owner, source, preset, gain
):
    harness = actual_callback_owner
    _assert_silent_callback_block(harness.resource, 1)
    assert harness.runtime.dispatch(command("pause")).ok
    assert harness.runtime.dispatch(command("mute", source=source, muted=False)).ok
    snapshot = harness.runtime.dispatch(command("capture_snapshot"))
    assert snapshot.ok and snapshot.payload["paused"] is True
    assert snapshot.payload["mute"][source]["applied"] is False
    harness.emit()
    _assert_silent_callback_block(harness.resource, 2)
    assert harness.resource._paused is True
    assert harness.runtime.dispatch(command("resume")).ok
    harness.emit()
    _assert_unmuted_callback_block(harness, gain)
    assert harness.resource._paused is False

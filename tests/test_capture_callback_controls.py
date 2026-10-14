"""Injected inventory and owner snapshots without real audio devices."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import numpy as np
import pytest

from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.config import Config
from scarecrow.native_runtime import RuntimeCoordinator
from tests._native_runtime_support import command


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

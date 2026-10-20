"""Compatibility PCM regressions using synthetic callbacks and local WAV writers."""

from __future__ import annotations

import queue
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
import soundfile as sf

from scarecrow.aec_capture import EchoCancelledCapture
from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.capture_lifecycle import OperationKind
from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.config import Config
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.sys_audio import SystemAudioCapture
from tests._aec_capture_support import FakeInputStream, _fake_handle
from tests._capture_control_provenance import CallbackProvenance
from tests._native_runtime_support import (
    _HeadlessResource,
    _HeadlessSession,
    _HeadlessTranscriber,
    _RotatingHeadlessBatch,
    command,
    filterable_inventory,
)


class SyntheticAPM:
    """Observe actual AEC reference delivery without loading a native library."""

    def __init__(self):
        self.references = []

    def process_reverse_stream(self, frame):
        self.references.append(np.frombuffer(frame.data, dtype=np.int16).copy())

    def process_stream(self, frame):
        pass


@pytest.fixture(autouse=True)
def synthetic_aggregate_close(monkeypatch):
    """No HAL device is allocated; observe closure of synthetic handle identities."""
    destroyed = []
    monkeypatch.setattr(
        "scarecrow.aec_capture.capture.destroy_mic_tap_aggregate", destroyed.append
    )
    return destroyed


def synthetic_aec(**kwargs):
    """Unit PCM fixture: synthetic open/APM, actual callback/DSP/terminal worker.

    The 160-sample pairs deliberately use the existing unit resamplers, rather
    than qualifying physical aggregate sampling or whole-pipeline startup.
    """
    capture = EchoCancelledCapture(**kwargs)
    capture._mic_channels = 1
    capture._queue = queue.Queue()
    capture._apm = SyntheticAPM()
    capture._rtc = SimpleNamespace(
        AudioFrame=lambda data, *_args: SimpleNamespace(data=data)
    )
    capture._handle = capture._preset_handle
    capture._preset_handle = None
    capture._stream = FakeInputStream()
    capture._stream.start()
    capture._processing_thread = threading.Thread(target=capture._processing_loop)
    capture._processing_thread.start()
    with capture._callback_condition:
        capture._callback_admission = True
    capture.start = lambda: None
    return capture


def test_constructor_processes_unbound_frames_without_start_reset():
    """Unbound DSP admission works before the hardware-start reset seam."""
    capture = EchoCancelledCapture(cfg=Config())
    observed = []
    capture._process_frame = lambda near, far, **kw: observed.append(
        (near.copy(), far.copy(), kw["callback_extents"])
    )
    for count in (64, 96):
        capture._process_pair(
            np.full(count, 0.25, np.float32),
            np.full(count, 0.75, np.float32),
        )
    assert len(observed) == 1
    near, far, provenance = observed[0]
    assert len(near) == len(far) == 160
    assert np.all(near == 0.25) and np.all(far == 0.75)
    assert provenance == () and capture._support_archive is None


def emit(aec, far=0.75):
    rows = np.column_stack((np.full(160, 0.25), np.full(160, far))).astype(np.float32)
    aec._callback(rows, 999999, None, None)
    deadline = time.monotonic() + 2.0
    while aec._queue.unfinished_tasks:
        assert time.monotonic() < deadline, "Synthetic PCM DSP did not drain"
        time.sleep(0.001)
    assert not aec._callback_errors and not aec._dsp_errors


def owner_fixture(tmp_path, **kwargs):
    session = _HeadlessSession(tmp_path)
    captures = []
    cfg = Config(SAMPLE_RATE=16000, MIC_GAIN=1.0, SYS_GAIN=1.0)
    cfg.SEGMENT_DURATION_SECONDS = 30

    def system_factory(**options):
        capture = SystemAudioCapture(**options)
        captures.append(capture)
        return capture

    owner = HeadlessCaptureExecutor(
        cfg=cfg,
        transcriber=_HeadlessTranscriber(),
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
        mic_tap_handle=_fake_handle(),
        session_factory=lambda **_options: session,
        recorder_factory=lambda **_options: _HeadlessResource(),
        sys_capture_factory=system_factory,
        aec_factory=synthetic_aec,
        batch_factory=lambda **_options: _RotatingHeadlessBatch(),
        **kwargs,
    )
    owner._poll_loop = lambda: None
    runtime = RuntimeCoordinator(capture=owner)
    return SimpleNamespace(
        owner=owner, runtime=runtime, session=session, captures=captures
    )


def close(fixture):
    aec = fixture.owner._aec_capture
    fixture.runtime.shutdown()
    if aec is not None:
        assert aec._terminal_outcome.ok
        assert aec._stream is None and aec._processing_thread is None
        assert aec._handle is None and aec._preset_handle is None
    for capture in fixture.captures:
        capture.stop()
        assert capture.is_durably_closed and not capture._writer_thread


def test_default_owner_preserves_sys_archive_stt_and_aec_reference(tmp_path):
    fixture = owner_fixture(tmp_path)
    try:
        assert fixture.runtime.dispatch(command("start")).ok
        aec = fixture.owner._aec_capture
        system = fixture.owner._sys_capture
        emit(aec)
        assert np.any(aec._apm.references[0]), "default SYS was erased before AEC"
        assert np.allclose(system.drain_buffer(), 0.75)
        assert np.any(aec.drain_buffer()), "cleaned microphone STT stopped"
        system.stop()
        data, rate = sf.read(system._output_path)
        assert rate == 48000 and len(data) == 160 and np.all(data == 0.75)
        assert fixture.owner._system_capture_mode == "legacy_unqualified"
        assert fixture.owner._system_boundary is None
        assert fixture.owner._far_sink_holder.boundary is None
        assert system._routing_boundary is None and not system.placeholder_events
        routing = fixture.owner.capture_controls_snapshot()["routing"]
        assert routing["state"] == "unsupported" and routing["applied"] is None
        assert routing["timing"]["availability"] == "unavailable"
    finally:
        close(fixture)


def test_default_pause_resume_rotation_and_teardown_keep_real_sys_flow(tmp_path):
    fixture = owner_fixture(tmp_path)
    try:
        assert fixture.runtime.dispatch(command("start")).ok
        aec = fixture.owner._aec_capture
        emit(aec)
        assert fixture.runtime.dispatch(command("pause")).ok
        emit(aec, 0.125)
        assert aec._queue.empty() and len(aec._apm.references) == 1
        assert fixture.runtime.dispatch(command("resume")).ok
        emit(aec, 0.25)
        fixture.owner.poll(elapsed=30)
        assert fixture.owner._segment == 2
        assert fixture.owner._aec_capture is aec
        assert fixture.owner._sys_capture is fixture.captures[1]
        assert fixture.owner._far_sink_holder.boundary is None
        emit(aec, 0.5)
        assert np.allclose(fixture.captures[1].drain_buffer(), 0.5)
        assert all(np.any(reference) for reference in aec._apm.references)
    finally:
        close(fixture)
    first, _ = sf.read(fixture.captures[0]._output_path)
    second, _ = sf.read(fixture.captures[1]._output_path)
    assert np.array_equal(first, np.repeat([0.75, 0.25], 160))
    assert np.array_equal(second, np.full(160, 0.5))


def test_strict_opt_in_without_producer_rejects_far_but_keeps_near(tmp_path):
    fixture = owner_fixture(tmp_path, strict_system_routing=True)
    try:
        assert fixture.runtime.dispatch(command("start")).ok
        aec = fixture.owner._aec_capture
        system = fixture.owner._sys_capture
        emit(aec)
        assert not np.any(aec._apm.references[0])
        assert system.drain_buffer() is None and not system.placeholder_events
        assert np.any(aec.drain_buffer())
        assert fixture.owner._system_capture_mode == "strict"
        assert fixture.owner._system_boundary.close_requested
        fixture.owner._close_system_boundary()
        assert fixture.owner._sys_capture is None
        assert sf.info(system._output_path).frames == 0
        assert not fixture.owner._resume_system_boundary()
        assert fixture.owner._audio_recorder is not None
    finally:
        close(fixture)


def test_explicit_fixture_keeps_strict_known_unknown_and_fresh_resume_fences(tmp_path):
    fixture = None
    proof = CallbackProvenance(lambda: fixture.owner._system_boundary.revision)
    fixture = owner_fixture(tmp_path, system_provenance=proof)
    try:
        assert fixture.runtime.dispatch(command("start")).ok
        aec = fixture.owner._aec_capture
        system = fixture.owner._sys_capture
        emit(aec)
        assert np.any(aec._apm.references[0])
        assert np.allclose(system.drain_buffer(), 0.75)
        boundary = fixture.owner._system_boundary
        assert boundary.known and fixture.owner._system_capture_mode == "strict"
        boundary.quiesce("fixture_policy_unknown")
        emit(aec)
        assert not np.any(aec._apm.references[-1])
        assert system.drain_buffer() is None
        assert system.placeholder_events[0]["start_sample"] == 160
        assert system.placeholder_events[0]["sample_count"] == 160
        fixture.owner._close_system_boundary()
        # This fixture proves only segment 1: it cannot authorize reopening it.
        assert not fixture.owner._resume_system_boundary()
        data, _ = sf.read(system._output_path)
        assert np.array_equal(data, np.repeat([0.75, 0.0], 160))
    finally:
        close(fixture)


def test_default_tui_plane_retarget_and_recovery_gap_preserve_unqualified_pcm(tmp_path):
    """Native counterpart: real recovery gap and rotation preserve PCM archives."""
    fixture = owner_fixture(tmp_path)
    try:
        assert fixture.runtime.dispatch(command("start")).ok
        owner = fixture.owner
        first = owner._sys_capture
        old_aec = owner._aec_capture
        emit(old_aec)
        assert np.any(old_aec._apm.references[0]), "default SYS was erased"
        assert np.allclose(first.drain_buffer(), 0.75)
        assert owner._far_sink_holder.boundary is None
        assert first._routing_boundary is None
        with (
            patch.object(first, "begin_aec_gap", wraps=first.begin_aec_gap) as begin,
            patch.object(first, "end_aec_gap", wraps=first.end_aec_gap) as end,
        ):
            outcome = fixture.runtime.dispatch_capture_operation(
                OperationKind.AEC_REPLACEMENT,
                lambda token: owner._aec_tier2_replace(token=token),
            ).wait(2)
            assert outcome.ok and outcome.result
            begin.assert_called_once_with()
            end.assert_called_once_with("completed")
        assert owner._sys_capture is first and first._recording
        assert owner._aec_capture is not old_aec and old_aec._terminal_outcome.ok
        owner.poll(elapsed=30)
        second = owner._sys_capture
        assert owner._segment == 2 and second is fixture.captures[1]
        assert first.is_durably_closed and not first._writer_thread
        assert owner._far_sink_holder.target.__self__ is second
        emit(owner._aec_capture, 0.25)
        assert np.any(owner._aec_capture._apm.references[-1])
        assert np.allclose(second.drain_buffer(), 0.25)
        assert owner._far_sink_holder.boundary is None
        assert second._routing_boundary is None
    finally:
        close(fixture)
    assert np.array_equal(sf.read(first._output_path)[0], np.full(160, 0.75))
    assert np.array_equal(sf.read(second._output_path)[0], np.full(160, 0.25))


def test_fresh_all_pcm_then_unsupported_filtered_intent_fences_sys(tmp_path):
    fixture = owner_fixture(tmp_path, app_inventory=filterable_inventory())
    try:
        assert fixture.runtime.dispatch(command("start")).ok
        emit(fixture.owner._aec_capture)
        assert np.allclose(fixture.owner._sys_capture.drain_buffer(), 0.75)
        assert np.any(fixture.owner._aec_capture._apm.references[-1])
        assert fixture.owner._system_boundary is None
        response = fixture.runtime.dispatch(
            command(
                "capture_preferences_update",
                changes={
                    "routing_mode": "include",
                    "include_bundle_ids": ["fixture.app"],
                },
                expected_revision=0,
            )
        )
        assert response.ok
        assert response.payload["routing"]["state"] == "unsupported"
        assert response.payload["routing"]["applied"] is None
        assert response.payload["routing"]["timing"]["availability"] == "unavailable"
        emit(fixture.owner._aec_capture)
        assert fixture.owner._sys_capture.drain_buffer() is None
        assert not np.any(fixture.owner._aec_capture._apm.references[-1])
        assert fixture.owner._system_boundary is not None
        assert not fixture.owner._system_boundary.reference_ready
    finally:
        close(fixture)


def test_default_native_aec_transfer_keeps_existing_sys_writer(
    tmp_path, synthetic_aggregate_close
):
    fixture = owner_fixture(tmp_path)
    try:
        assert fixture.runtime.dispatch(command("start")).ok
        owner = fixture.owner
        old_aec, system, microphone = (
            owner._aec_capture,
            owner._sys_capture,
            owner._audio_recorder,
        )
        emit(old_aec)
        aggregate = old_aec._handle

        handle = fixture.runtime.dispatch_capture_operation(
            OperationKind.AEC_REPLACEMENT,
            lambda token: owner._aec_tier2_replace(token=token),
        )
        outcome = handle.wait(2)
        assert outcome.ok and outcome.result
        assert old_aec._terminal_outcome.ok and old_aec._processing_thread is None
        assert owner._aec_capture._handle is aggregate
        assert not synthetic_aggregate_close, "Transfer destroyed the shared aggregate"
        assert owner._sys_capture is system and owner._audio_recorder is microphone
        assert system._recording and system._writer_thread.is_alive()
        assert (
            owner._aec_capture is not old_aec
            and owner._far_sink_holder.boundary is None
        )
        emit(owner._aec_capture, 0.25)
    finally:
        close(fixture)
    assert synthetic_aggregate_close == [aggregate]
    assert np.array_equal(sf.read(system._output_path)[0], np.repeat([0.75, 0.25], 160))


def test_strict_native_fresh_proof_resume_and_collision_are_fenced(tmp_path):
    from tests.test_system_routing_boundary import FixtureProvenance

    proof = FixtureProvenance()
    proof.rate = 48000
    fixture = owner_fixture(tmp_path, system_provenance=proof)
    try:
        assert fixture.runtime.dispatch(command("start")).ok
        owner = fixture.owner
        aec, microphone, old_system = (
            owner._aec_capture,
            owner._audio_recorder,
            owner._sys_capture,
        )
        emit(aec)
        owner._close_system_boundary()
        assert old_system.is_durably_closed and not owner._resume_system_boundary()
        proof.segment, proof.position = 2, 4000
        resumed = fixture.runtime.dispatch_capture_operation(
            OperationKind.COMMAND, lambda _token: owner._resume_system_boundary()
        ).wait(2)
        assert resumed.ok and resumed.result
        fresh = owner._sys_capture
        assert (
            fresh is not old_system
            and fresh._output_path == fixture.session.audio_sys_path_for_segment(2)
        )
        assert owner._audio_recorder is microphone and owner._aec_capture is aec
        emit(aec, 0.25)
        assert np.allclose(fresh.drain_buffer(), 0.25)
        owner.poll(elapsed=30)
        assert owner._segment == 2 and owner._sys_capture is None
        assert owner._far_sink_holder.target is None
        assert fresh.is_durably_closed
        assert np.array_equal(sf.read(fresh._output_path)[0], np.full(160, 0.25))
        assert owner._audio_recorder is not None
    finally:
        close(fixture)


def test_strict_segment_rotation_resumes_far_reference_in_new_segment(tmp_path):
    from tests.test_system_routing_boundary import FixtureProvenance

    proof = FixtureProvenance()
    proof.rate = 48000
    fixture = owner_fixture(tmp_path, system_provenance=proof)
    try:
        assert fixture.runtime.dispatch(command("start")).ok
        owner = fixture.owner
        aec, old_system = owner._aec_capture, owner._sys_capture
        boundary = owner._system_boundary
        assert boundary.known
        emit(aec)
        proof.segment, proof.position = 2, 0
        owner.poll(elapsed=30)
        fresh = owner._sys_capture
        assert owner._segment == 2 and fresh is not None and fresh is not old_system
        assert boundary.segment == 2 and boundary.known
        emit(aec, 0.25)
        assert np.allclose(fresh.drain_buffer(), 0.25)
    finally:
        close(fixture)

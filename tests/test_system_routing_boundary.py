"""Tagged synthetic PCM and sole-writer boundary regressions; no device access."""

from __future__ import annotations

import queue
import threading
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from scarecrow.aec_capture import EchoCancelledCapture, FarFrameSinkHolder
from scarecrow.config import Config
from scarecrow.sys_audio import SystemAudioCapture
from scarecrow.system_routing_boundary import SourceSpan, SystemRoutingBoundary


class FixtureProvenance:
    """Explicit synthetic producer; production never constructs this interface."""

    def __init__(self):
        self.position = 0
        self.segment = 1
        self.revision = 0
        self.generation = 1
        self.rate = 16000
        self.absent = False

    def span(self, count, epoch):
        return SourceSpan(
            "fixture-source",
            self.segment,
            self.position,
            count,
            self.rate,
            self.generation,
            self.revision,
            epoch,
        )

    def callback_span(self, count, epoch):
        if self.absent:
            return None
        span = self.span(count, epoch)
        self.position += count
        return span

    def fresh_span(self, epoch):
        return self.span(0, epoch) if not self.absent else None


@pytest.fixture
def capture(tmp_path):
    value = SystemAudioCapture(tmp_path / "sys.wav", sample_rate=16000)
    value.start()
    yield value
    value.stop()
    assert not value._writer_thread


def bound(capture, provenance=None):
    events = []
    boundary = SystemRoutingBoundary(provenance=provenance, publish=events.append)
    boundary.bind(capture, generation=1, segment=1)
    holder = FarFrameSinkHolder(required=True)
    holder.target = capture.ingest_frames
    holder.boundary = boundary
    return boundary, holder, events


def aec(holder):
    value = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000), far_sink_holder=holder)
    value._mic_channels = 1
    value._queue = queue.Queue()
    return value


def callback(value, *, count=160, near=0.25, far=0.75):
    rows = np.column_stack(
        (np.full(count, near, np.float32), np.full(count, far, np.float32))
    )
    # Deliberately unrelated PortAudio argument: the actual rows are authority.
    value._callback(rows, 999999, None, None)
    return value._queue.get_nowait()


def test_unknown_unproven_far_never_archive_stt_or_reference(capture):
    boundary, holder, events = bound(capture)
    value = aec(holder)
    mic, far, muted, epoch = callback(value)
    assert np.all(mic == 0.25) and not np.any(far) and not muted
    assert epoch == boundary.epoch and boundary.close_requested
    assert capture.drain_buffer() is None
    assert not capture.placeholder_events
    # This is the existing off-callback owner seam, not another writer/thread.
    boundary.close_system()
    assert capture.is_durably_closed
    assert sf.info(capture._output_path).frames == 0
    assert events[-1]["start_sample"] is None
    assert events[-1]["end_sample"] is None


def test_proven_unknown_counts_archive_only_exact_zero_span(capture, monkeypatch):
    provenance = FixtureProvenance()
    _boundary, holder, events = bound(capture, provenance)
    monkeypatch.setattr(
        capture, "_ingest_tail", lambda _: pytest.fail("placeholder STT")
    )
    value = aec(holder)
    for count in (161, 319, 7):
        mic, far, _muted, _epoch = callback(value, count=count)
        assert np.all(mic == 0.25) and not np.any(far)
    capture.stop()
    samples, rate = sf.read(capture._output_path, dtype="int16")
    assert len(samples) == 487 and rate == 16000 and not np.any(samples)
    records = capture.placeholder_events
    assert [x["start_sample"] for x in records] == [0, 161, 480]
    assert [x["sample_count"] for x in records] == [161, 319, 7]
    assert all(x["state"] == "durably_archived" for x in records)
    assert capture.drain_buffer() is None
    boundary = holder.boundary
    boundary.flush_events()
    assert [x["sample_count"] for x in events] == [161, 319, 7]


@pytest.mark.parametrize(
    "field,value",
    [
        ("sample_count", 161),
        ("sample_rate", 48000),
        ("segment", 2),
        ("capture_generation", 2),
        ("routing_revision", 2),
        ("policy_epoch", 3),
    ],
)
def test_mismatched_callback_proof_is_quarantined(capture, field, value):
    provenance = FixtureProvenance()
    span = provenance.span(160, 0)
    provenance.callback_span = lambda count, epoch: replace(span, **{field: value})
    boundary, holder, _ = bound(capture, provenance)
    callback(aec(holder))
    assert boundary.close_requested and not boundary.known
    assert not capture.placeholder_events and capture.drain_buffer() is None


def test_policy_fence_discards_queued_far_and_old_resampler_carry(capture):
    provenance = FixtureProvenance()
    boundary, holder, _ = bound(capture, provenance)
    assert boundary.resume(provenance.fresh_span(0))
    value = aec(holder)
    queued = callback(value)
    assert np.all(queued[1] == 0.75)
    boundary.quiesce("setter")
    observed = []
    value._process_frame = lambda near, far, **kw: observed.append(
        (near.copy(), far.copy())
    )
    value._near_carry = value._far_carry = np.full(11, 0.99, np.float32)
    value._process_pair(*queued)
    assert observed and np.all(observed[0][0] == 0.25)
    assert not np.any(observed[0][1])
    capture.stop()
    samples, _ = sf.read(capture._output_path, dtype="int16")
    assert np.all(samples == 24576)  # trusted pre-policy archive stays in old segment


def test_placeholder_queue_failure_is_not_durable_archival(capture):
    # Keep the real writer parked on its original queue; the injected callback
    # queue failure happens on a separate deliberately full bounded queue.
    original = capture._write_queue
    full = queue.Queue(maxsize=1)
    full.put(None)
    capture._write_queue = full
    try:
        span = FixtureProvenance().span(160, 0)
        assert not capture.ingest_placeholder(span)
        assert capture.placeholder_events[0]["state"] == "queue_failed"
        assert capture.frames_dropped == 1 and capture.drain_buffer() is None
    finally:
        capture._write_queue = original


def test_placeholder_write_failure_never_claims_durable_archive(capture, monkeypatch):
    failed = threading.Event()

    def write(_data):
        failed.set()
        raise OSError("synthetic write failure")

    monkeypatch.setattr(capture._sound_file, "write", write)
    assert capture.ingest_placeholder(FixtureProvenance().span(160, 0))
    assert failed.wait(1)
    capture.stop()
    assert capture.disk_write_failed
    assert capture.placeholder_events[0]["state"] == "write_failed"
    assert capture.drain_buffer() is None


def test_no_elapsed_clock_can_supply_gap_sample_bounds(capture, monkeypatch):
    import scarecrow.sys_audio as module

    clock = iter((1.0, 123456.0))
    with monkeypatch.context() as scoped:
        scoped.setattr(module.time, "monotonic", lambda: next(clock))
        assert capture.begin_aec_gap() is not None
        event = capture.end_aec_gap("unavailable")
    assert event["expected_frames"] is None and event["missed_frames"] is None
    assert event["start_sample"] is None and event["end_sample"] is None
    assert capture.aec_gap_expected_frames == 0


def test_closed_segment_requires_fresh_producer_offset(capture, tmp_path):
    provenance = FixtureProvenance()
    boundary, holder, _ = bound(capture, provenance)
    boundary.close_system()
    assert not boundary.resume(provenance.fresh_span(0))
    provenance.absent = True
    assert boundary.fresh_proof() is None
    provenance.absent = False
    provenance.segment = 2
    provenance.position = 9001
    proof = boundary.fresh_proof()
    fresh = SystemAudioCapture(tmp_path / "sys2.wav", sample_rate=16000)
    fresh.start()
    try:
        boundary.bind(fresh, generation=1, segment=2)
        assert boundary.resume(proof)
        holder.target = fresh.ingest_frames
        assert holder.deliver(np.full(160, 0.5, np.float32))
        fresh.stop()
        assert sf.info(fresh._output_path).frames == 160
        assert fresh.drain_buffer() is not None
        assert sf.info(capture._output_path).frames == 0
    finally:
        fresh.stop()
        assert not fresh._writer_thread


def test_native_aec_recovery_closes_only_system_before_handle_transfer(capture):
    from scarecrow.capture_executor.aec_recovery import AecRecoveryMixin
    from scarecrow.capture_lifecycle import OperationKind, OperationToken
    from scarecrow.capture_resources import ResourceState

    boundary, holder, events = bound(capture)
    mic = object()
    token = OperationToken("fixture-aec", 1, OperationKind.AEC_REPLACEMENT, 0, 100)
    order = []

    class Owner(AecRecoveryMixin):
        _lock = threading.RLock()
        _system_boundary = boundary
        _sys_capture = capture
        _aec_capture = object()
        _audio_recorder = mic
        _mic_muted = False
        _runtime = SimpleNamespace(
            lifecycle=SimpleNamespace(active=SimpleNamespace(token=token))
        )
        _aec_policy = SimpleNamespace(note_tier2_unavailable=lambda: "unavailable")

        def _sync_resource_projection(self, **kwargs):
            assert kwargs.get("state") is ResourceState.LIVE

        def _build_fresh_aec(self, _old, **kwargs):
            assert capture.is_durably_closed
            assert self._audio_recorder is mic
            order.append("transferred")
            return None

        def _runtime_status(self, *args, **kwargs):
            pass

    owner = Owner()
    assert not owner._aec_tier2_replace(token=token)
    assert order == ["transferred"] and owner._sys_capture is None
    assert owner._audio_recorder is mic
    assert events and events[0]["reason"] == "aec_tier2"
    assert holder.boundary is boundary


def test_close_and_fresh_resume_cannot_reauthorize_old_queued_far(capture, tmp_path):
    provenance = FixtureProvenance()
    boundary, _, _ = bound(capture, provenance)
    assert boundary.resume(boundary.fresh_proof())
    old_epoch = boundary.epoch
    boundary.close_system()
    provenance.segment = 2
    provenance.position = 1000
    proof = boundary.fresh_proof()
    fresh = SystemAudioCapture(tmp_path / "fresh.wav", sample_rate=16000)
    fresh.start()
    try:
        boundary.bind(fresh, generation=1, segment=2)
        assert boundary.resume(proof)
        with boundary.processing(old_epoch) as allowed:
            assert not allowed
    finally:
        boundary.close_system()
        assert not fresh._writer_thread


def test_mic_rotation_never_overwrites_existing_sys_only_segment(tmp_path):
    from tests._native_runtime_support import _rotating_owner, command

    fixture = _rotating_owner(tmp_path)
    fixture.owner._poll_loop = lambda: None
    assert fixture.runtime.dispatch(command("start")).ok
    path = fixture.session.audio_sys_path_for_segment(2)
    path.write_bytes(b"retained sys-only segment")
    try:
        fixture.owner.poll(elapsed=30)
        assert fixture.owner._segment == 2
        assert path.read_bytes() == b"retained sys-only segment"
        assert len(fixture.sys_factory.made) == 1
        assert fixture.owner._sys_capture is None
        assert fixture.owner._far_sink_holder.target is None
        assert fixture.owner._audio_recorder is fixture.mic_factory.made[1]
    finally:
        fixture.runtime.dispatch(command("stop"))


def test_direct_unqualified_raw_ingress_is_quarantined(capture):
    boundary, _, _ = bound(capture)
    capture.ingest_frames(np.full(160, 0.75, np.float32))
    capture.stop()
    assert boundary.close_requested
    assert capture.drain_buffer() is None
    assert sf.info(capture._output_path).frames == 0


def test_placeholder_unexpected_writer_error_is_never_left_queued(capture, monkeypatch):
    failed = threading.Event()

    def write(_data):
        failed.set()
        raise RuntimeError("synthetic non-soundfile writer failure")

    monkeypatch.setattr(capture._sound_file, "write", write)
    assert capture.ingest_placeholder(FixtureProvenance().span(160, 0))
    assert failed.wait(1)
    capture.stop()
    assert capture.disk_write_failed
    assert capture.placeholder_events[0]["state"] == "write_failed"

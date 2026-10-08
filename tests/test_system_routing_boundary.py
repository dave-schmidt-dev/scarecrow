"""Tagged synthetic PCM and sole-writer boundary regressions; no device access."""

from __future__ import annotations

import queue
import threading
from dataclasses import replace

import numpy as np
import pytest
import soundfile as sf

from scarecrow.aec_capture import EchoCancelledCapture, FarFrameSinkHolder
from scarecrow.config import Config
from scarecrow.sys_audio import SystemAudioCapture
from scarecrow.system_audio_terminal import SystemAudioTerminalError
from scarecrow.system_routing_boundary import SourceSpan, SystemRoutingBoundary
from tests.native_pipeline_harness import native_pipeline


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
    expected = getattr(value, "_fixture_expected_terminal", None)
    if expected is None:
        value.stop()
        assert not value._writer_thread
    else:
        assert value._writer_thread is not None
        assert not value._writer_thread.is_alive()
        with pytest.raises(SystemAudioTerminalError) as replay:
            value.stop()
        assert replay.value is expected


def failed_stop(value):
    """Admit only an asserted cached failure to fixture cleanup."""
    thread, sound_file = value._writer_thread, value._sound_file
    with pytest.raises(SystemAudioTerminalError) as caught:
        value.stop()
    error = caught.value
    assert value._writer_thread is thread and not thread.is_alive()
    assert value._sound_file is sound_file
    assert not error.outcome.ok and not error.outcome.archive_complete
    assert not value.is_durably_closed and value._incomplete_marker_path.exists()
    with pytest.raises(SystemAudioTerminalError) as replay:
        value.stop()
    assert replay.value is error
    value._fixture_expected_terminal = error
    return error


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
    # Synthetic callback admission, matching this manually prepared DSP queue.
    value._callback_admission = True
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
    failed_stop(capture)


def test_placeholder_write_failure_never_claims_durable_archive(capture, monkeypatch):
    failed = threading.Event()

    def write(_data):
        failed.set()
        raise OSError("synthetic write failure")

    monkeypatch.setattr(capture._sound_file, "write", write)
    assert capture.ingest_placeholder(FixtureProvenance().span(160, 0))
    assert failed.wait(1)
    error = failed_stop(capture)
    assert error.outcome.file_closed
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


async def test_native_aec_recovery_closes_only_system_before_handle_transfer(
    monkeypatch,
):
    """Superseded order: actual AEC proof precedes boundary/System retirement."""
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        system, mic, old_aec = (
            owner.sys_capture,
            owner.audio_recorder,
            owner.aec_capture,
        )
        boundary, holder, events = bound(system)
        owner._system_boundary = boundary
        owner._far_sink_holder.boundary = boundary
        old_aec._far_sink_holder.boundary = boundary
        aggregate = old_aec._handle
        order = []
        detach, quiesce, stop = (
            old_aec.detach_mic_tap_handle,
            boundary.quiesce,
            system.stop,
        )

        def detached(**kwargs):
            result = detach(**kwargs)
            assert old_aec._terminal_outcome.ok and result is aggregate
            order.append("detached")
            return result

        def retired(*args, **kwargs):
            assert order == ["detached"] and old_aec._terminal_outcome.ok
            order.append("boundary")
            return quiesce(*args, **kwargs)

        def closed(**kwargs):
            assert order == ["detached", "boundary"]
            result = stop(**kwargs)
            order.append("system")
            return result

        monkeypatch.setattr(old_aec, "detach_mic_tap_handle", detached)
        monkeypatch.setattr(boundary, "quiesce", retired)
        monkeypatch.setattr(system, "stop", closed)
        assert owner._aec_tier2_replace()
        assert order == ["detached", "boundary", "system"]
        assert system.is_durably_closed and system.terminal_outcome.ok
        assert owner.sys_capture is None and owner.audio_recorder is mic
        assert owner.aec_capture is not old_aec
        assert owner.aec_capture._handle is aggregate and old_aec._handle is None
        assert not mic._sound_file.closed and owner._far_sink_holder.target is None
        assert events and events[0]["reason"] == "aec_tier2"
        assert holder.boundary is boundary
        # Wrappers asserted the one recovery operation; terminal cleanup is real.
        monkeypatch.setattr(boundary, "quiesce", quiesce)
        monkeypatch.setattr(system, "stop", stop)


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


async def test_mic_rotation_never_overwrites_existing_sys_only_segment():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        session, old_system, old_mic, aec = (
            owner.session,
            owner.sys_capture,
            owner.audio_recorder,
            owner.aec_capture,
        )
        path = session.audio_sys_path_for_segment(2)
        path.write_bytes(b"retained sys-only segment")
        effects = []
        original = owner._sys_capture_factory

        def factory(**kwargs):
            effects.append(threading.get_ident())
            return original(**kwargs)

        recorder_effects = []
        recorder_factory = owner._recorder_factory

        def recorder(**kwargs):
            recorder_effects.append(threading.get_ident())
            return recorder_factory(**kwargs)

        owner._recorder_factory = recorder
        owner._sys_capture_factory = factory
        owner.poll(elapsed=owner._default_cfg().SEGMENT_DURATION_SECONDS)
        assert owner._segment == 2
        assert len(recorder_effects) == 1
        assert recorder_effects[0] != threading.get_ident()
        assert path.read_bytes() == b"retained sys-only segment"
        assert effects == []  # Existing-path guard runs before actual writer factory.
        assert owner.sys_capture is None and old_system.is_durably_closed
        assert owner._far_sink_holder.target is None
        assert owner.audio_recorder is not old_mic and old_mic._sound_file is None
        assert owner.aec_capture is aec and owner._batch.snapshot.active_count == 0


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
    error = failed_stop(capture)
    assert error.outcome.file_closed
    assert capture.disk_write_failed
    assert capture.placeholder_events[0]["state"] == "write_failed"

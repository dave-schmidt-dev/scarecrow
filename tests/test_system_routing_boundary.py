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
    mic, far, muted, epoch, callback_id = callback(value)
    assert callback_id is None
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
        mic, far, _muted, _epoch, callback_id = callback(value, count=count)
        assert callback_id is None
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
    value._near_provenance_carry.append(("old-callback", 11))
    value._process_pair(*queued)
    assert value._near_provenance_carry == []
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


@pytest.fixture
def staged_capture(tmp_path):
    """Synthetic owner admission with an actual writer, never native binding proof."""
    from scarecrow.source_sample_clock import ClockContext

    capture = SystemAudioCapture(tmp_path / "audio_sys.wav", sample_rate=16000)
    context = ClockContext(
        "synthetic-recording",
        1,
        "sys",
        "1",
        "audio_sys",
        "epoch-1",
        16000,
        ("ch0",),
        "0" * 64,
        "0",
        None,
        "synthetic-resource",
    )
    from types import SimpleNamespace

    from scarecrow.session.archive_spans import ArchiveRegistry

    session = SimpleNamespace(session_dir=tmp_path, _mutation_lock=threading.RLock())
    capture.bind_source_clock(context, ArchiveRegistry(session, context.recording_id))
    boundary = SystemRoutingBoundary()
    boundary.bind(capture, generation=1, segment=1)
    capture.start()
    current = [True]
    receipts = []
    completed = threading.Event()

    def acknowledged(envelope):
        receipts.append(envelope)
        completed.set()

    yield capture, boundary, current, receipts, completed, acknowledged
    if getattr(capture, "_fixture_expected_terminal", None) is None:
        capture.stop()
    else:
        with pytest.raises(SystemAudioTerminalError):
            capture.stop()


def test_first_provisional_chunk_waits_for_its_writer_ack_and_retains_reference(
    staged_capture,
    monkeypatch,
):
    capture, boundary, current, receipts, completed, acknowledged = staged_capture
    entered, release = threading.Event(), threading.Event()
    write = capture._sound_file.write

    def blocked(data):
        entered.set()
        assert release.wait(1)
        write(data)

    # Pre-bind raw PCM is replaced with exact-count archive-only silence.
    import time

    capture.ingest_frames(np.full(160, 0.9, np.float32))
    assert (
        capture.routing_writer_barrier(
            current=lambda: True, deadline=time.monotonic() + 2
        )
        == 160
    )
    assert capture.drain_buffer() is None
    monkeypatch.setattr(capture._sound_file, "write", blocked)
    assert boundary.admit_intake(
        capture._clock, current=lambda: current[0], acknowledged=acknowledged
    )
    assert not boundary.known
    try:
        capture.ingest_frames(np.full(160, 0.25, np.float32))
        assert entered.wait(1)
        assert boundary.reference_ready and not boundary.known
        assert not boundary.close_requested and not receipts
        assert capture.drain_buffer() is None
    finally:
        release.set()
    assert completed.wait(1)
    assert boundary.known and not boundary.close_requested
    assert capture.source_clock_ledger.minted(receipts[0])
    drained = capture.drain_buffer_with_spans()
    assert drained is not None
    assert drained.span_map.spans == (receipts[0],)
    capture.stop()
    samples, _ = sf.read(capture._output_path, dtype="int16")
    assert len(samples) == 320 and not np.any(samples[:160])
    assert np.all(samples[160:] == 8192)


@pytest.mark.parametrize("failure", ["context", "epoch", "write"])
def test_staged_completion_revoked_before_writer_ack_never_releases_stt(
    staged_capture,
    monkeypatch,
    failure,
):
    capture, boundary, current, receipts, completed, acknowledged = staged_capture
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    write = capture._sound_file.write

    def blocked(data):
        entered.set()
        assert release.wait(1)
        if failure == "write":
            raise OSError("synthetic disk failure")
        write(data)

    monkeypatch.setattr(capture._sound_file, "write", blocked)
    original = capture._write_item

    def finished_item(item):
        try:
            original(item)
        finally:
            finished.set()

    monkeypatch.setattr(capture, "_write_item", finished_item)
    assert boundary.admit_intake(
        capture._clock, current=lambda: current[0], acknowledged=acknowledged
    )
    try:
        capture.ingest_frames(np.full(160, 0.25, np.float32))
        assert entered.wait(1)
        if failure == "context":
            current[0] = False
            boundary.revoke_intake()
        elif failure == "epoch":
            boundary.quiesce("synthetic policy transition")
    finally:
        release.set()
    assert finished.wait(1)
    assert not receipts and not completed.is_set()
    assert not boundary.known and boundary.close_requested
    assert capture.drain_buffer() is None
    if failure == "write":
        failed_stop(capture)


def test_selected_aec_reference_is_kept_during_ack_staging(staged_capture):
    capture, boundary, current, _receipts, _completed, _acknowledged = staged_capture
    assert boundary.admit_intake(capture._clock, current=lambda: current[0])
    holder = FarFrameSinkHolder(required=True)
    holder.target = capture.ingest_frames
    holder.boundary = boundary
    mic, far, muted, epoch, callback_id = callback(aec(holder))
    assert callback_id is None
    assert np.all(mic == 0.25) and np.all(far == 0.75) and not muted
    assert epoch == boundary.epoch
    boundary.quiesce("synthetic route change")
    mic, far, _muted, _epoch, callback_id = callback(aec(holder))
    assert callback_id is None
    assert np.all(mic == 0.25) and not np.any(far)


def test_epoch_barrier_after_stop_cannot_mutate_registry(staged_capture):
    import time

    capture, boundary, _current, _receipts, _completed, _acknowledged = staged_capture
    context = capture._clock_context
    capture.stop()
    before = capture._archive_registry.assets["audio_sys"]["contexts"].copy()
    with pytest.raises((TimeoutError, RuntimeError)):
        capture.routing_writer_barrier(
            current=lambda: True,
            deadline=time.monotonic() + 0.02,
            context=replace(context, clock_epoch_id="late-epoch"),
        )
    assert capture._clock_context is context
    assert capture._archive_registry.assets["audio_sys"]["contexts"] == before
    assert not boundary.reference_ready


def test_epoch_publication_that_loses_owner_admission_is_permanently_incomplete(
    staged_capture,
    monkeypatch,
):
    import time

    capture, boundary, current, _receipts, _completed, _acknowledged = staged_capture
    registry, context = capture._archive_registry, capture._clock_context
    publish = registry._publish

    def becomes_stale():
        publish()
        current[0] = False

    monkeypatch.setattr(registry, "_publish", becomes_stale)
    with pytest.raises(ValueError, match="became stale"):
        capture.routing_writer_barrier(
            current=lambda: current[0],
            deadline=time.monotonic() + 2,
            context=replace(context, clock_epoch_id="stale-epoch"),
        )
    assert capture._clock_context is context
    assert registry.assets["audio_sys"]["terminal_status"] == "incomplete"
    assert not boundary.reference_ready
    failed_stop(capture)


def test_pending_writer_ack_precedes_same_asset_context_commit(
    staged_capture,
    monkeypatch,
):
    import time

    capture, boundary, current, _receipts, _completed, _acknowledged = staged_capture
    context = capture._clock_context
    entered, release, switched = threading.Event(), threading.Event(), threading.Event()
    write = capture._sound_file.write
    results = []

    def blocked(data):
        entered.set()
        assert release.wait(1)
        write(data)

    monkeypatch.setattr(capture._sound_file, "write", blocked)
    assert boundary.admit_intake(capture._clock, current=lambda: current[0])
    capture.ingest_frames(np.full(171, 0.25, np.float32))
    assert entered.wait(1)
    boundary.quiesce("policy edit")

    def switch():
        try:
            results.append(
                capture.routing_writer_barrier(
                    current=lambda: True,
                    deadline=time.monotonic() + 2,
                    context=replace(
                        context, clock_epoch_id="next-epoch", routing_revision="1"
                    ),
                )
            )
        finally:
            switched.set()

    worker = threading.Thread(target=switch)
    worker.start()
    try:
        assert not switched.wait(0.02)
        assert capture._clock_context is context
        assert len(capture._archive_registry.assets["audio_sys"]["contexts"]) == 1
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive() and results == [171]
    assert capture._clock_context.clock_epoch_id == "next-epoch"
    assert capture.drain_buffer() is None  # superseded chunk cannot leak into STT


@pytest.mark.parametrize("failure", ["prepare", "queue", "capacity"])
def test_fenced_reservation_errors_are_contained_and_recovery_coalesces(
    staged_capture,
    monkeypatch,
    failure,
):
    capture, boundary, _current, _receipts, _completed, _acknowledged = staged_capture
    original_queue = capture._write_queue
    if failure == "prepare":

        def failed(*args, **kwargs):
            raise RuntimeError("synthetic prepare failure")

        monkeypatch.setattr(capture._clock, "prepare", failed)
    elif failure == "queue":
        full = queue.Queue(maxsize=1)
        full.put(None)
        capture._write_queue = full
    else:
        capture._placeholder_events = [{"state": "queue_failed"}] * 600
    try:
        for _ in range(3):
            capture.ingest_frames(np.full(16, 0.9, np.float32))
        assert capture.frames_dropped == 3
        assert not boundary.known and boundary.close_requested
        assert boundary.take_recovery_request()
        capture.ingest_frames(np.full(16, 0.9, np.float32))
        assert not boundary.take_recovery_request()
        assert capture.source_clock_ack is None and capture.drain_buffer() is None
        if failure == "queue":
            assert all(e["state"] == "queue_failed" for e in capture.placeholder_events)
            assert all(e["start_sample"] is None for e in capture.placeholder_events)
    finally:
        capture._write_queue = original_queue
        if failure == "capacity":
            capture._placeholder_events.clear()
    failed_stop(capture)


def test_reference_reads_are_pure_and_staged_timeout_requests_once(staged_capture):
    import time

    capture, boundary, _current, _receipts, _completed, _acknowledged = staged_capture
    calls = []
    assert boundary.admit_intake(
        capture._clock, current=lambda: calls.append(True) or True
    )
    ticket = capture._clock.prepare(160, audible=True)
    boundary._delivery.active = True
    assert boundary.stage_ticket(ticket, boundary.epoch)
    boundary._delivery.active = False
    boundary._intake_pending[id(ticket)] = (ticket, time.monotonic() - 3)
    assert not boundary.reference_ready
    with boundary.processing(boundary.epoch) as allowed:
        assert not allowed
    assert not boundary.close_requested and calls == [True]
    capture.ingest_frames(np.full(16, 0.9, np.float32))
    assert boundary.close_requested and boundary.take_recovery_request()
    capture.ingest_frames(np.full(16, 0.9, np.float32))
    assert not boundary.take_recovery_request() and calls == [True]
    ticket.clock.discard(ticket)


def test_placeholder_merge_uses_actual_adjacency_and_preserves_policy_edges(
    staged_capture,
):
    import time

    capture, boundary, _current, _receipts, _completed, _acknowledged = staged_capture
    for epoch in (0, 0, 1, 0):
        assert capture.ingest_fenced_frames(16, epoch)
    capture.routing_writer_barrier(current=lambda: True, deadline=time.monotonic() + 2)
    events = capture.placeholder_events
    assert [
        (e["start_sample"], e["sample_count"], e["policy_epoch"]) for e in events
    ] == [(0, 32, 0), (32, 16, 1), (48, 16, 0)]
    assert all(e["state"] == "written" for e in events)
    boundary.flush_events()
    assert capture.drain_buffer() is None


def test_staging_capacity_failure_is_fenced_and_requests_one_recovery(staged_capture):
    import time

    capture, boundary, _current, _receipts, _completed, _acknowledged = staged_capture
    assert boundary.admit_intake(capture._clock, current=lambda: True)
    ticket = capture._clock.prepare(160, audible=True)
    boundary._intake_pending = {i: (ticket, time.monotonic()) for i in range(600)}
    boundary._delivery.active = True
    try:
        assert not boundary.stage_ticket(ticket, boundary.epoch)
        assert boundary.take_recovery_request()
        assert not boundary.stage_ticket(ticket, boundary.epoch)
        assert not boundary.take_recovery_request()
        assert boundary.close_requested and not boundary.known
    finally:
        boundary._delivery.active = False
        boundary._intake_pending.clear()
        ticket.clock.discard(ticket)


def test_legacy_paused_queue_overflow_never_releases_raw_stt(capture):
    original = capture._write_queue
    full = queue.Queue(maxsize=1)
    full.put(None)
    capture._write_queue = full
    try:
        capture.pause()
        capture.ingest_frames(np.full(16, 0.9, np.float32))
        assert capture.drain_buffer() is None
        assert capture.frames_dropped == 1
    finally:
        capture._write_queue = original
    failed_stop(capture)

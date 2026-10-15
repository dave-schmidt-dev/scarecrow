"""Mic recorder -> passive source clock, driven by synthetic callbacks only."""

import logging
import queue

import numpy as np

from scarecrow.config import Config
from scarecrow.recorder import AudioRecorder
from scarecrow.source_clock_feed import PassiveSourceClock
from scarecrow.source_sample_clock import ClockContext

LOG = logging.getLogger("test")


class Sink:
    def __init__(self):
        self.frames = 0

    def tell(self):
        return self.frames

    def write(self, data):
        self.frames += len(data)


def context(rate=48000):
    return ClockContext(
        "rec-1",
        1,
        "mic",
        "1",
        "audio.wav",
        "epoch",
        rate,
        ("ch0",),
        "a" * 64,
        None,
        None,
        "mic-1",
    )


def recorder(tmp_path, bound=True, queue_size=None):
    rec = AudioRecorder(tmp_path / "audio.wav", 48000, 1, cfg=Config())
    rec._sound_file = Sink()
    if queue_size is not None:
        rec._write_queue = queue.Queue(maxsize=queue_size)
    if bound:
        rec.bind_source_clock(context())
        rec._clock = PassiveSourceClock(rec._clock_context)
    rec._recording = True
    return rec


def feed(rec, frames=480, value=1000):
    rec._callback(np.full((frames, 1), value, dtype=np.int16), frames, None, None)


def write_all(rec):
    while not rec._write_queue.empty():
        rec._write_item(rec._write_queue.get_nowait(), LOG)


def spans(rec):
    return list(rec.drain_buffer_with_spans().span_map.spans)


def test_positions_are_published_only_after_the_writer_acknowledges(tmp_path):
    rec = recorder(tmp_path)
    feed(rec)
    feed(rec)
    early = spans(rec)
    assert [s.archive_sample_start for s in early] == [None, None]  # not yet written
    feed(rec)
    feed(rec)
    write_all(rec)
    later = spans(rec)
    assert [s.archive_sample_start for s in later] == [960, 1440]
    assert all(s.evidence_kind == "archive_write_ack" for s in later)
    assert all(
        s.availability == "partial" and s.monotonic_start_ns is None for s in later
    )
    assert rec._sound_file.frames == 1920


def test_pause_gap_and_full_queue_stay_explicit_unknown(tmp_path):
    rec = recorder(tmp_path, queue_size=3)
    feed(rec)
    rec._paused = True
    feed(rec)  # silence occupies archive positions, no buffer entry
    rec._paused = False
    feed(rec)  # first chunk after the gap
    write_all(rec)
    feed(rec)  # contiguous again
    feed(rec)
    feed(rec)
    feed(rec)  # queue (size 3) now full -> dropped from archive
    write_all(rec)
    got = spans(rec)
    assert got[0].archive_sample_start == 0
    assert got[1].evidence_kind == "archive_discontinuity"
    assert got[1].archive_sample_start is None
    assert [g.archive_sample_start for g in got[2:5]] == [1440, 1920, 2400]
    assert got[5].evidence_kind == "callback_gap"
    assert got[5].archive_sample_start is None


def test_failed_write_is_unknown_and_unbound_recorder_is_legacy(tmp_path):
    rec = recorder(tmp_path)
    feed(rec)
    rec._sound_file = None  # writer lost its file: nothing durably written
    write_all(rec)
    (span,) = spans(rec)
    assert span.archive_sample_start is None
    legacy = recorder(tmp_path, bound=False)
    feed(legacy)
    (unknown,) = spans(legacy)
    assert unknown.evidence_kind != "archive_write_ack"
    assert unknown.context.recording_id == "unknown"


def test_resolved_spans_flow_into_a_batch_turn(tmp_path):
    from scarecrow.batch_jobs.turn_clock import freeze_job_spans

    rec = recorder(tmp_path)
    feed(rec)
    feed(rec)
    write_all(rec)
    drain = rec.drain_buffer_with_spans()
    frozen = freeze_job_spans(drain.span_map, len(drain.audio), 16000)
    assert [s.archive_sample_start for s in frozen.spans] == [0, 480]


def test_executor_binds_the_mic_clock_only_with_a_live_recording(tmp_path):
    from scarecrow.capture_executor import HeadlessCaptureExecutor
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.session import Session

    def factory(**kw):
        return AudioRecorder(kw["output_path"], kw["sample_rate"], 1, cfg=kw["cfg"])

    session = Session(base_dir=tmp_path)
    bare = HeadlessCaptureExecutor(recorder_factory=factory)
    assert bare._make_recorder(session)._clock_context is None
    owner = HeadlessCaptureExecutor(recorder_factory=factory)
    RuntimeCoordinator(capture=owner, recordings_root=tmp_path)
    owner._register_session_address(session)
    ctx = owner._make_recorder(session)._clock_context
    assert ctx.recording_id == session.session_dir.name and ctx.source == "mic"
    owner.live_turn_sink.end()
    session.finalize()


def test_failed_write_never_publishes_positions_beyond_the_file(tmp_path):
    rec = recorder(tmp_path)
    sink = rec._sound_file
    feed(rec)
    feed(rec)
    feed(rec)
    rec._sound_file = None  # first queued write fails: nothing written
    rec._write_item(rec._write_queue.get_nowait(), LOG)
    rec._sound_file = sink
    write_all(rec)
    feed(rec)  # reserved after the failure was acknowledged
    write_all(rec)
    got = spans(rec)
    assert sink.frames == 1440
    assert got[0].archive_sample_start is None
    assert got[1].evidence_kind == "archive_discontinuity"
    published = [s for s in got if s.archive_sample_start is not None]
    assert [s.archive_sample_start for s in published] == [480, 960]
    assert all(
        s.archive_sample_start + s.sample_count <= sink.frames for s in published
    )


def test_acknowledgements_survive_until_their_drain_resolves(tmp_path):
    rec = recorder(tmp_path)
    for _ in range(600):
        feed(rec)
    write_all(rec)
    got = spans(rec)
    assert [s.archive_sample_start for s in got] == [i * 480 for i in range(600)]


def test_real_cursor_short_write_and_absent_measurement(tmp_path):
    rec = recorder(tmp_path)
    sink = rec._sound_file

    def short(data):
        sink.frames += len(data) // 2

    sink.write = short
    feed(rec)
    write_all(rec)
    assert sink.frames == 240
    assert spans(rec)[0].archive_sample_start is None
    sink.write = lambda data: setattr(sink, "frames", sink.frames + len(data))
    feed(rec)
    write_all(rec)
    assert spans(rec)[0].archive_sample_start is None  # gap after partial write
    feed(rec)
    write_all(rec)
    assert spans(rec)[0].archive_sample_start == 720
    sink.tell = lambda: 1200.0  # floats do not prove integral archive positions
    feed(rec)
    write_all(rec)
    assert spans(rec)[0].archive_sample_start is None


def test_reservation_exists_before_writer_can_consume_queue_item(tmp_path):
    rec = recorder(tmp_path)

    class ImmediateQueue:
        def put_nowait(self, item):
            rec._write_item(item, LOG)

    rec._write_queue = ImmediateQueue()
    feed(rec)
    assert spans(rec)[0].archive_sample_start == 0


def test_queue_ticket_cannot_cross_resource_and_consumed_ids_are_bounded():
    import pytest

    from scarecrow.source_sample_clock import CallbackExtent

    clock = PassiveSourceClock(context())
    other = PassiveSourceClock(context())
    ticket = clock.prepare(480, audible=True)
    with pytest.raises(ValueError):
        other.acknowledge(ticket, 0, 480, True)
    clock.acknowledge(ticket, 0, 480, True)
    assert clock.ledger.minted(clock.latest_ack)
    with pytest.raises(ValueError):
        clock.acknowledge(ticket, 0, 480, True)
    for i in range(9000):
        ticket = clock.prepare(1, audible=False)
        clock.acknowledge(ticket, 480 + i, 1, True)
    assert not clock.ledger._used and not clock.ledger._callbacks
    assert not clock.ledger._reservations and not clock._tickets
    with pytest.raises(ValueError):
        clock.ledger.receive(CallbackExtent(context(), "cb-1", 480))


def test_system_audio_exact_spans_include_placeholder_writer_positions(tmp_path):
    from scarecrow.sys_audio import SystemAudioCapture

    system = SystemAudioCapture(tmp_path / "audio_sys.wav", sample_rate=48000)
    system.bind_source_clock(
        context().__class__(
            **{
                **context().wire_identity(),
                "source": "sys",
                "audio_asset_id": "audio_sys",
            },
            resource_incarnation="sys-1",
        )
    )
    system._sound_file = Sink()
    system._recording = True
    pcm = np.full(480, 0.01, dtype=np.float32)
    system.ingest_frames(pcm)
    while not system._write_queue.empty():
        system._write_item(system._write_queue.get_nowait())
    assert system.drain_buffer_with_spans().span_map.spans[0].archive_sample_start == 0
    from dataclasses import dataclass

    @dataclass
    class Placeholder:
        sample_rate: int = 48000
        sample_count: int = 480

    assert system.ingest_placeholder(Placeholder())
    system._write_item(system._write_queue.get_nowait())
    assert system.placeholder_events[0]["state"] == "written"
    system.ingest_frames(pcm)
    system._write_item(system._write_queue.get_nowait())
    assert (
        system.drain_buffer_with_spans().span_map.spans[0].archive_sample_start is None
    )
    system.ingest_frames(pcm)
    system._write_item(system._write_queue.get_nowait())
    assert (
        system.drain_buffer_with_spans().span_map.spans[0].archive_sample_start == 1440
    )


def test_owner_binds_fresh_segment_and_resource_epochs(tmp_path):
    from scarecrow.capture_executor import HeadlessCaptureExecutor
    from scarecrow.capture_executor.source_clocks import bind_source_clock
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.session import Session
    from scarecrow.sys_audio import SystemAudioCapture

    owner = HeadlessCaptureExecutor()
    RuntimeCoordinator(capture=owner, recordings_root=tmp_path)
    session = Session(base_dir=tmp_path)
    owner._register_session_address(session)
    resources = []
    for source, segment in (("mic", 1), ("sys", 1), ("mic", 2), ("sys", 2)):
        path = (
            session.audio_path_for_segment(segment)
            if source == "mic"
            else session.audio_sys_path_for_segment(segment)
        )
        resource = (
            AudioRecorder(path, 48000, 1, cfg=Config())
            if source == "mic"
            else SystemAudioCapture(path, sample_rate=48000)
        )
        bind_source_clock(owner, resource, session, source, segment=segment)
        ctx = resource._clock_context
        assert ctx.segment_id == str(segment) and ctx.audio_asset_id == path.stem
        assert resource._archive_registry is session.archive_registry
        resources.append(ctx)
    assert len({ctx.clock_epoch_id for ctx in resources}) == 4
    assert len({ctx.resource_incarnation for ctx in resources}) == 4
    owner.live_turn_sink.end()
    session.finalize()


def test_owner_factory_wrappers_cover_controls_and_topology_replacements(tmp_path):
    from scarecrow.capture_executor import HeadlessCaptureExecutor
    from scarecrow.capture_executor.source_clocks import bind_source_factories
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.session import Session
    from scarecrow.sys_audio import SystemAudioCapture

    owner = HeadlessCaptureExecutor(sys_capture_factory=SystemAudioCapture)
    RuntimeCoordinator(capture=owner, recordings_root=tmp_path)
    session = Session(base_dir=tmp_path)
    owner._register_session_address(session)
    bind_source_factories(owner, session)
    system = owner._sys_capture_factory(
        output_path=session.audio_sys_path_for_segment(3), sample_rate=48000
    )
    assert system._clock_context.segment_id == "3"
    assert system._clock_context.audio_asset_id == "audio_sys_seg3"
    assert system._archive_registry is session.archive_registry
    bind_source_factories(owner, session)  # no closure stacking or stale owner
    system2 = owner._sys_capture_factory(
        output_path=session.audio_sys_path_for_segment(4), sample_rate=48000
    )
    assert system2._clock_context.segment_id == "4"
    assert system2._clock_context.clock_epoch_id != system._clock_context.clock_epoch_id
    owner.live_turn_sink.end()
    session.finalize()


def test_factory_rebinds_next_recording_and_preserves_positional_calls(tmp_path):
    from scarecrow.capture_executor import HeadlessCaptureExecutor
    from scarecrow.capture_executor.source_clocks import bind_source_factories
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.session import Session

    original_calls = []

    def original(output_path, sample_rate=48000, **kwargs):
        original_calls.append(output_path)
        return AudioRecorder(output_path, sample_rate, 1, cfg=Config())

    owner = HeadlessCaptureExecutor(recorder_factory=original)
    RuntimeCoordinator(capture=owner, recordings_root=tmp_path)
    for _ in range(2):
        session = Session(base_dir=tmp_path)
        owner._register_session_address(session)
        bind_source_factories(owner, session)
        resource = owner._recorder_factory(session.audio_path, 48000)
        assert resource._clock_context.recording_id == session.session_dir.name
        owner._bind_mic_clock(resource, session, Config())
        assert resource._archive_registry is session.archive_registry
        owner.live_turn_sink.end()
        session.finalize()
    assert len(original_calls) == 2

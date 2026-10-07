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
    rec._recording = True
    rec._sound_file = Sink()
    if queue_size is not None:
        rec._write_queue = queue.Queue(maxsize=queue_size)
    if bound:
        rec.bind_source_clock(context())
        rec._clock = PassiveSourceClock(rec._clock_context)
    return rec


def feed(rec, frames=480, value=1000):
    rec._callback(np.full((frames, 1), value, dtype=np.int16), frames, None, None)


def write_all(rec):
    while not rec._write_queue.empty():
        _tag, data = rec._write_queue.get_nowait()
        rec._write_chunk(data, LOG)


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
    _tag, data = rec._write_queue.get_nowait()
    rec._write_chunk(data, LOG)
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

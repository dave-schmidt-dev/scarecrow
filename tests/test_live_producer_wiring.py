"""Headless Voices source-clock producer: drains -> turns -> live events."""

import functools
import json
from dataclasses import replace

import numpy as np
import pytest

from scarecrow.audio_util import ChunkBuffer
from scarecrow.batch_jobs import BatchCoordinatorBindings, _BatchCoordinatorCore
from scarecrow.batch_jobs.live_sink import LiveSessionBinder
from scarecrow.batch_jobs.span_ledger import SpanLedger
from scarecrow.batch_jobs.turn_clock import ELAPSED_ONLY_EVIDENCE
from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.config import Config
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.recording_document_live import LiveRecording
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.runtime_protocol import EventName
from scarecrow.session import Session
from scarecrow.source_span_buffer import FrozenSpanMap, SourceSpan
from tests.test_source_span_buffer import span

RATE = 16000


class Transcriber:
    consecutive_failures = 0
    unavailable_until = 0.0
    core = None

    def transcribe_batch(self, audio, elapsed, *, source):
        self.core._on_result("hello there", elapsed, source=source)
        return "hello there"


class Cap:
    """Capture fake backed by the real ChunkBuffer, with and without spans."""

    def __init__(self, with_spans=True, rid="recording", legacy=False):
        self.rid, self.legacy = rid, legacy
        self.buffer = ChunkBuffer(RATE, RATE, input_format="float32")
        if not with_spans:
            self.drain_buffer_with_spans = None  # legacy capture: no span drain

    def feed(self, start, count=160):
        chunk = np.full(count, 0.5, np.float32)
        if self.legacy:  # what the recorders do today: no clock supplied
            self.buffer.append(chunk, 0.5)
            return
        (env,) = span(start, count, RATE).envelopes
        env = replace(env, context=replace(env.context, recording_id=self.rid))
        self.buffer.append_with_spans(chunk, 0.5, SourceSpan((env,)))

    def drain_buffer_with_spans(self):
        return self.buffer.drain_buffer_with_spans()

    def drain_buffer_with_energies(self):
        return self.buffer.drain_buffer_with_energies()


def core_with(on_turn, on_transcript=lambda *a, **k: None):
    transcriber = Transcriber()
    core = _BatchCoordinatorCore(
        BatchCoordinatorBindings(
            transcriber=transcriber,
            on_transcript=on_transcript,
            on_warning=lambda *a, **k: None,
            on_error=lambda *a, **k: None,
            post_to_ui=lambda cb, *a, **k: cb(*a, **k),
            cfg=Config(),
            mic_muted=lambda: False,
            sys_muted=lambda: False,
            rotation_guard=lambda: False,
            on_turn=on_turn,
        )
    )
    transcriber.core = core
    return core


def finish(core):
    for f in list(core._jobs.futures):
        f.result(timeout=5)
    core._jobs.close(wait=True)


def live_events(runtime):
    return [
        e.payload for e in runtime.drain_events() if e.name is EventName.RECORDING_LIVE
    ]


def test_drain_spans_reach_the_turn_instead_of_unknown():
    turns = []
    core = core_with(turns.append)
    mic = Cap()
    mic.feed(0)
    mic.feed(160)
    core._boundary_drain_unconditional(mic, None, 3)
    finish(core)
    (turn,) = turns
    assert [s.archive_sample_start for s in turn.span_map.spans] == [0, 160]
    assert turn.span_map.spans[0].evidence_kind != ELAPSED_ONLY_EVIDENCE


def test_legacy_capture_without_span_drain_stays_explicit_unknown():
    turns = []
    core = core_with(turns.append)
    mic = Cap(with_spans=False)
    mic.feed(0)
    core._boundary_drain_unconditional(mic, None, 3)
    finish(core)
    (span_,) = turns[0].span_map.spans
    assert span_.archive_sample_start is None
    assert span_.evidence_kind == ELAPSED_ONLY_EVIDENCE


def test_ledger_merges_pending_with_fresh_drain_and_marks_unmapped_unknown():
    ledger = SpanLedger()
    a, b, c = (np.ones(160, np.float32) for _ in range(3))
    ledger.attach(a, FrozenSpanMap(span(0, 160, RATE).envelopes))
    ledger.attach(b, FrozenSpanMap(span(160, 160, RATE).envelopes))
    merged = ledger.concat([a, b], RATE)
    assert [s.archive_sample_start for s in ledger.of(merged).spans] == [0, 160]
    mixed = ledger.concat([a, c], RATE)  # c never drained with spans
    assert ledger.of(mixed) is None  # unstitchable -> explicit unknown at submit
    assert ledger.take(merged) is not None and ledger.of(merged) is None
    del c
    assert ledger.concat([np.ones(2, np.float32)], RATE) is not None


def test_no_runtime_means_no_sink():
    owner = HeadlessCaptureExecutor()
    assert owner.live_turn_sink is None


def bound(tmp_path):
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    binder = LiveSessionBinder(runtime.live_publisher)
    session = Session(base_dir=tmp_path)
    rid = session.session_dir.name
    binder.begin(rid, rid, session)
    return runtime, binder, session, rid


def transcript_event(text="hello there", elapsed=0, source="mic"):
    return {
        "type": "transcript",
        "elapsed": elapsed,
        "timestamp": "2026-10-02T01:02:03",
        "text": text,
        "source": source,
    }


def test_end_to_end_live_event_equals_persisted_event(tmp_path):
    owner = HeadlessCaptureExecutor()
    runtime = RuntimeCoordinator(capture=owner, recordings_root=tmp_path)
    assert isinstance(owner.live_turn_sink, LiveSessionBinder)
    session = Session(base_dir=tmp_path)
    owner._session = session
    owner._register_session_address(session)
    rid = session.session_dir.name
    assert rid in runtime.live_publisher._streams

    core = core_with(
        owner.live_turn_sink,
        functools.partial(owner._on_batch_transcript, session=session),
    )
    mic = Cap(rid=rid)
    mic.feed(0)
    core._boundary_drain_unconditional(mic, None, 5)
    finish(core)
    session.force_flush()

    events = live_events(runtime)
    kinds = [e["kind"] for e in events]
    assert kinds.count("delta") == 4  # session_start, divider, transcript, span map
    assert events[-1]["delta"]["status"] == "updated"
    persisted = [
        json.loads(line)
        for line in session.transcript_path.read_text().splitlines()
        if json.loads(line).get("type") == "transcript"
    ]
    assert len(persisted) == 1
    live = runtime.live_publisher._streams[rid].projector.live
    live_lines = [json.loads(x) for x in live.source_bytes().decode().splitlines()]
    dividers = [event for event in live_lines if event.get("type") == "divider"]
    assert len(dividers) == 1 and dividers[0]["elapsed"] == 0
    assert live_lines[-1] == persisted[0]  # field equality incl. timestamp
    assert live.source_bytes() == session.transcript_path.read_bytes()
    transcript_line = next(
        i for i, event in enumerate(live_lines) if event == persisted[0]
    )
    span_map = live.machine.effective()[live._turn_ids[transcript_line]]["span_map"]
    assert span_map["spans"][0]["archive_sample_start"] == 0

    owner.live_turn_sink.end()
    assert rid not in runtime.live_publisher._streams
    session.finalize()


def test_live_prefix_digest_and_entry_ids_equal_document_read(tmp_path):
    runtime, _binder, session, rid = bound(tmp_path)
    session.append_event(transcript_event("first", 1))
    session.write_segment_boundary(2, 3)
    session.append_event(
        {"type": "note", "text": "a note", "timestamp": "2026-10-02T01:02:04"}
    )
    session.append_event(transcript_event("unicode \u00e9 \u2014 ok", 4, "sys"))
    session.write_end_header()
    session.force_flush()
    live = runtime.live_publisher._streams[rid].projector.live
    doc = RecordingDocumentStore(tmp_path).load_document(rid)
    assert live.count == len(session.transcript_path.read_text().splitlines()) == 6
    assert live.prefix_digest == doc.source_sha256
    assert [e.entry_id for e in live.materialize().entries] == [
        e.entry_id for e in doc.entries
    ]
    assert [e.text for e in live.materialize().entries] == [e.text for e in doc.entries]
    session.finalize()


def test_failed_transcript_write_is_neither_mirrored_nor_published(tmp_path):
    runtime, binder, session, rid = bound(tmp_path)
    live_events(runtime)
    session.force_flush()

    class Broken:
        def write(self, _data):
            raise OSError("disk full")

        def flush(self):
            raise OSError("disk full")

        def close(self):
            pass

    session._transcript_file = Broken()
    assert session.append_event(transcript_event("lost")) is False
    assert live_events(runtime) == []
    live = runtime.live_publisher._streams[rid].projector.live
    assert live.count == 1  # only the session_start line
    turns = []
    core = core_with(lambda t: turns.append(binder(t)))
    mic = Cap(rid=rid)
    mic.feed(0)
    core._boundary_drain_unconditional(mic, None, 0)
    finish(core)
    assert turns == [{"kind": "unpersisted", "recording_id": rid}]


def test_flush_final_turns_reach_on_turn(tmp_path):
    runtime, binder, session, rid = bound(tmp_path)
    live_events(runtime)
    got = []
    core = core_with(
        lambda t: got.append(binder(t)),
        lambda text, elapsed, **kw: session.append_event(
            transcript_event(text, elapsed, kw.get("source", "mic"))
        ),
    )
    mic = Cap(legacy=True)
    mic.feed(0)
    mic.drain_buffer = lambda: mic.buffer.drain_buffer()
    core._bindings.transcriber.transcribe_batch = lambda audio, elapsed, **kw: (
        "final words"
    )
    core._flush_final(mic, None, include_ui=False)
    assert [g["kind"] for g in got] == ["delta"]
    live = runtime.live_publisher._streams[rid].projector.live
    (span_,) = live.machine.effective()["line-1"]["span_map"]["spans"]
    assert span_["recording_id"] == rid and span_["archive_sample_start"] is None
    session.finalize()


def test_legacy_unknown_spans_publish_bound_to_the_recording(tmp_path):
    runtime, binder, session, rid = bound(tmp_path)
    results = []
    core = core_with(
        lambda t: results.append(binder(t)),
        lambda text, elapsed, **kw: session.append_event(
            transcript_event(text, elapsed)
        ),
    )
    mic = Cap(legacy=True)
    mic.feed(0)
    core._boundary_drain_unconditional(mic, None, 2)
    finish(core)
    assert results[0]["kind"] == "delta"
    live = runtime.live_publisher._streams[rid].projector.live
    (span_,) = live.machine.effective()["line-1"]["span_map"]["spans"]
    assert span_["recording_id"] == rid and span_["archive_sample_start"] is None
    assert span_["unknown_reason"]
    session.finalize()


def test_resync_on_document_reread_and_on_reconnect(tmp_path):
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    pub = runtime.live_publisher
    pub.attach(LiveRecording("r1"), "addr1")
    pub.attach(LiveRecording("r2"), "addr2")
    first = pub.resync_for_read("addr1")
    assert first["kind"] == "resync" and first["reason"] == "document_read"
    assert pub.resync_for_read("unknown") is None
    all_ = pub.resync_all()
    assert {p["recording_id"] for p in all_} == {"r1", "r2"}
    assert all(p["reason"] == "reconnect" for p in all_)
    seqs = [e["seq"] for e in live_events(runtime) if e["recording_id"] == "r1"]
    assert seqs == [1, 2]
    pub.detach("r1")
    assert pub.resync_all() and pub.resync_for_read("r1") is None


def test_client_reconnect_triggers_live_resync():
    import socket
    import threading
    import time
    from pathlib import Path

    from scarecrow.native_bridge import (
        BRIDGE_PROTOCOL,
        BRIDGE_VERSION,
        NativeBridgeServer,
        encode_frame,
    )
    from tests._native_bridge_support import recv_frame, recv_until

    path = Path("/tmp") / f"scarecrow-live-resync-{time.time_ns()}.sock"
    server = NativeBridgeServer(path, handshake_timeout=1.0, idle_timeout=2.0)
    server.runtime.live_publisher.attach(LiveRecording("r1"), "addr1")
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2.0)
    client.connect(str(path))
    try:
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "versions": [BRIDGE_VERSION],
                    "type": "hello",
                }
            )
        )
        assert recv_frame(client)["type"] == "hello_ack"
        frame = recv_until(
            client, lambda f: f.get("event") == EventName.RECORDING_LIVE.value
        )
        assert frame["payload"]["kind"] == "resync"
        assert frame["payload"]["reason"] == "reconnect"
        assert frame["payload"]["recording_id"] == "r1"
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


class RecordingDetector:
    """Detector double: records hand-offs and lifecycle calls."""

    def __init__(self):
        self.calls, self.lifecycle = [], []

    def begin(self, session_dir):
        self.lifecycle.append(("begin", session_dir))

    def end(self):
        self.lifecycle.append(("end",))

    def submit(self, entry_id, source, pcm, sample_rate):
        self.calls.append((entry_id, source, len(pcm), sample_rate))
        return True


def test_executor_attaches_live_speaker_detector_by_flag(tmp_path):
    from scarecrow.live_speaker_detection import LiveSpeakerDetector

    owner = HeadlessCaptureExecutor()
    RuntimeCoordinator(capture=owner, recordings_root=tmp_path)
    assert isinstance(owner.live_turn_sink.detector, LiveSpeakerDetector)
    off = HeadlessCaptureExecutor(cfg=Config(LIVE_SPEAKER_DETECTION=False))
    RuntimeCoordinator(capture=off, recordings_root=tmp_path / "off")
    assert off.live_turn_sink.detector is None


def test_persisted_turn_pcm_reaches_detector_with_document_entry_id(tmp_path):
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    det = RecordingDetector()
    binder = LiveSessionBinder(runtime.live_publisher, detector=det)
    session = Session(base_dir=tmp_path)
    rid = session.session_dir.name
    binder.begin(rid, rid, session)
    assert det.lifecycle == [("end",), ("begin", session.session_dir)]
    core = core_with(
        binder,
        lambda text, elapsed, **kw: session.append_event(
            transcript_event(text, elapsed, kw.get("source", "mic"))
        ),
    )
    mic = Cap(rid=rid)
    mic.feed(0)
    mic.feed(160)
    core._boundary_drain_unconditional(mic, None, 3)
    finish(core)
    session.force_flush()
    doc = RecordingDocumentStore(tmp_path).load_document(rid)
    (entry,) = [e for e in doc.entries if e.entry_type == "transcript"]
    assert det.calls == [(entry.entry_id, "mic", 320, RATE)]
    assert core._jobs.published == {} or all(
        t.pcm is None for t in core._jobs.published.values()
    )
    binder.end()
    assert det.lifecycle[-1] == ("end",)
    session.finalize()


def test_authoritative_journal_survives_live_projection_eviction(tmp_path):
    import time

    from scarecrow.batch_jobs.turn_clock import BatchTurn
    from scarecrow.session.archive_turn_spans import load_archive_turn_spans
    from scarecrow.source_sample_clock import ClockContext, ClockEnvelope
    from scarecrow.source_span_buffer import FrozenSpanMap

    runtime, binder, session, rid = bound(tmp_path)
    live = runtime.live_publisher._streams[rid].projector.live
    # Force the existing projection's normal bounded eviction at a small budget;
    # the independent journal retains every accepted turn beyond that boundary.
    live.machine.max_bytes = 4096
    live.machine.delta_budget = 1024
    expected = []
    for i in range(40):
        while session.archive_turn_journal._pending_turns > 12:
            time.sleep(0.001)
        event = transcript_event(f"synthetic-{i}", i)
        session.append_event(event)
        turn_id = f"line-{live.count - 1}"
        ctx = ClockContext(
            rid,
            1,
            "mic",
            "1",
            "audio",
            f"epoch-{i}",
            RATE,
            ("ch0",),
            "a" * 64,
            None,
            None,
            f"resource-{i}",
        )
        span_map = FrozenSpanMap(
            (
                ClockEnvelope(
                    ctx,
                    160,
                    i * 160,
                    availability="partial",
                    evidence_kind="archive_write_ack",
                ),
            )
        )
        binder(BatchTurn("mic", event["text"], i, span_map))
        expected.append(turn_id)
    assert len(live.machine.effective()) < len(expected)
    binder.end(deadline=time.monotonic() + 3)
    durable = load_archive_turn_spans(session.session_dir, rid)
    assert list(durable) == expected
    assert all(
        durable[key]["source_digest"] == live._line_digests[key] for key in expected
    )
    session.finalize()


def test_active_reattach_is_idempotent_closed_reattach_rejects_before_mutation(
    tmp_path,
):
    import pytest

    from scarecrow.session.archive_spans import ArchiveSpanError
    from scarecrow.session.archive_turn_spans import JOURNAL_NAME

    runtime, binder, session, rid = bound(tmp_path)
    journal, live = session.archive_turn_journal, binder._live
    session.append_event(transcript_event("synthetic", 1))
    prefix = live.source_bytes()
    binder.begin(rid, rid, session)
    assert binder._live is live and live.source_bytes() == prefix
    assert session.archive_turn_journal is journal and journal.worker_alive
    binder.end()
    before = (session.session_dir / JOURNAL_NAME).read_bytes()
    with pytest.raises(ArchiveSpanError, match="closed"):
        binder.begin(rid, rid, session)
    assert binder._session is None and binder._live is None
    assert (session.session_dir / JOURNAL_NAME).read_bytes() == before
    assert rid not in runtime.live_publisher._streams
    session.finalize()


def test_turn_admission_seals_before_drain_and_late_turns_never_touch_disk(
    tmp_path, monkeypatch
):
    import threading
    import time
    from pathlib import Path

    from scarecrow.batch_jobs.turn_clock import BatchTurn
    from scarecrow.session.archive_turn_spans import (
        MARKER_NAME,
        load_archive_turn_spans,
    )

    runtime, binder, session, rid = bound(tmp_path)
    event = transcript_event("synthetic", 1)
    session.append_event(event)
    env = span(0, 160, RATE).envelopes[0]
    env = replace(env, context=replace(env.context, recording_id=rid))
    turn = BatchTurn("mic", event["text"], 1, FrozenSpanMap((env,)))
    entered, release, drained = threading.Event(), threading.Event(), threading.Event()
    original = runtime.live_publisher.update

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(2)
        return original(*args, **kwargs)

    monkeypatch.setattr(runtime.live_publisher, "update", blocked)
    thread = threading.Thread(target=lambda: binder(turn))
    thread.start()
    assert entered.wait(1)
    drain = threading.Thread(
        target=lambda: (
            session.drain_archive_spans(time.monotonic() + 2),
            drained.set(),
        )
    )
    drain.start()
    assert not drained.wait(0.03)
    release.set()
    thread.join(2)
    drain.join(2)
    assert drained.is_set() and not session.archive_turn_journal.worker_alive
    assert not (session.session_dir / MARKER_NAME).exists()
    rows = load_archive_turn_spans(session.session_dir, rid)
    assert len(rows) == 1

    def no_io(*args, **kwargs):
        raise AssertionError("late turn attempted filesystem IO")

    with monkeypatch.context() as late:
        late.setattr(Path, "open", no_io)
        late.setattr(Path, "write_text", no_io)
        assert binder(turn)["kind"] == "sealed"
        assert (
            session.archive_turn_journal.submit(
                "late", "b" * 64, next(iter(rows.values()))["span_map"]
            )
            == "closed"
        )
    assert not (session.session_dir / MARKER_NAME).exists()
    binder.end()
    session.finalize()


@pytest.mark.parametrize("failure", ["invalid_map", "missing_digest", "journal_error"])
def test_ancillary_archive_failure_preserves_publication_observer_detector(
    tmp_path, monkeypatch, failure
):
    import time
    from types import SimpleNamespace

    from scarecrow.batch_jobs import live_sink as module
    from scarecrow.batch_jobs.live_sink import LiveTurnSink, PersistedEvents
    from scarecrow.batch_jobs.turn_clock import BatchTurn
    from scarecrow.session.archive_turn_spans import MARKER_NAME

    session = Session(base_dir=tmp_path)
    session.begin_archive_spans("recording")
    live = LiveRecording("recording")
    live._line_digests["line-1"] = "b" * 64
    persisted = PersistedEvents()
    event = transcript_event("synthetic", 1)
    persisted.record(event, "line-1")
    published, observed, detected = [], [], []

    def publish(*args, **kwargs):
        published.append((args, kwargs))
        return {"kind": "delta"}

    publisher = SimpleNamespace(update=publish)
    detector = SimpleNamespace(
        submit=lambda *args, **kwargs: detected.append((args, kwargs))
    )
    sink = LiveTurnSink(
        publisher,
        live,
        persisted,
        lambda *args: observed.append(args),
        detector,
        session.archive_turn_journal,
    )
    span_map = FrozenSpanMap(span(0, 160, RATE).envelopes)
    original = span_map.to_dict()
    if failure == "invalid_map":
        original = {"frozen": True, "spans": [{"invalid": True}], "digest": "invalid"}
    elif failure == "missing_digest":
        live._line_digests.pop("line-1")
    else:

        def broken(*args, **kwargs):
            raise OSError("synthetic journal hand-off failure")

        monkeypatch.setattr(session.archive_turn_journal, "submit", broken)
    monkeypatch.setattr(module, "span_map_for_recording", lambda *args: original)
    turn = BatchTurn(
        "mic", event["text"], 1, span_map, pcm=np.zeros(160), sample_rate=RATE
    )
    result = sink(turn)
    assert result == {"kind": "delta", "archive_span_status": "unavailable"}
    assert published[0][0][2] == {"span_map": original}
    assert observed == [(turn, "line-1")]
    assert detected[0][0][:2] == ("line_1", "mic")
    assert session.archive_turn_journal.unavailable_reason
    assert session.drain_archive_spans(time.monotonic() + 2) is False
    assert (session.session_dir / MARKER_NAME).exists()
    session.finalize()


def test_routing_epoch_switch_uses_same_asset_measured_writer_cursor(tmp_path):
    import threading
    import time
    from types import SimpleNamespace

    import soundfile as sf

    from scarecrow.session.archive_spans import ArchiveRegistry, load_archive_spans
    from scarecrow.source_sample_clock import ClockContext
    from scarecrow.sys_audio import SystemAudioCapture
    from scarecrow.system_routing_boundary import SystemRoutingBoundary

    session = SimpleNamespace(session_dir=tmp_path, _mutation_lock=threading.RLock())
    registry = ArchiveRegistry(session, "recording")
    context = ClockContext(
        "recording",
        1,
        "sys",
        "1",
        "audio_sys",
        "epoch-1",
        RATE,
        ("ch0",),
        "0" * 64,
        "0",
        None,
        "resource-1",
    )
    capture = SystemAudioCapture(tmp_path / "audio_sys.wav", sample_rate=RATE)
    capture.bind_source_clock(context, registry)
    boundary = SystemRoutingBoundary()
    boundary.bind(capture, generation=1, segment=1)
    capture.start()
    try:
        # Fenced input retains exact paired archive length with no raw leakage.
        capture.ingest_frames(np.full(173, 0.9, np.float32))
        assert capture.drain_buffer() is None
        cursor = capture.routing_writer_barrier(
            current=lambda: True, deadline=time.monotonic() + 2
        )
        assert cursor == 173
        next_context = replace(context, clock_epoch_id="epoch-2", routing_revision="1")
        cursor = capture.routing_writer_barrier(
            current=lambda: True, deadline=time.monotonic() + 2, context=next_context
        )
        assert cursor == 173 and capture._clock_context is next_context
        boundary.revision = 1
        completed = threading.Event()
        receipts = []

        def acked(envelope):
            receipts.append(envelope)
            completed.set()

        assert boundary.admit_intake(
            capture._clock, current=lambda: True, acknowledged=acked
        )
        capture.ingest_frames(np.full(160, 0.25, np.float32))
        assert completed.wait(1)
        assert receipts[0].archive_sample_start == 173
        assert receipts[0].context == next_context
        assert capture.drain_buffer_with_spans().span_map.spans == (receipts[0],)
        boundary.quiesce("same asset policy edit")
        last_context = replace(
            next_context, clock_epoch_id="epoch-3", routing_revision="2"
        )
        assert (
            capture.routing_writer_barrier(
                current=lambda: True,
                deadline=time.monotonic() + 2,
                context=last_context,
            )
            == 333
        )
        capture.ingest_frames(np.full(11, 0.9, np.float32))
    finally:
        capture.stop()
    reloaded = load_archive_spans(tmp_path, "recording")
    assert len(reloaded["assets"]) == 1
    asset = reloaded["assets"][0]
    assert asset["written_frames"] == 344
    assert asset["contexts"] == [
        c.wire_identity() for c in (context, next_context, last_context)
    ]
    samples, _ = sf.read(capture._output_path, dtype="int16")
    assert not np.any(samples[:173]) and np.all(samples[173:333] == 8192)
    assert not np.any(samples[333:])
    from scarecrow.session.archive_spans import validate_archive_interval

    assert validate_archive_interval(tmp_path, reloaded, receipts[0])[1:] == (173, 333)


@pytest.mark.parametrize("failure", ["stale", "publication"])
def test_routing_epoch_failure_retains_old_clock_and_cannot_promote_complete(
    tmp_path,
    monkeypatch,
    failure,
):
    import threading
    import time
    from types import SimpleNamespace

    from scarecrow.session.archive_spans import ArchiveRegistry, ArchiveSpanError
    from scarecrow.source_sample_clock import ClockContext
    from scarecrow.sys_audio import SystemAudioCapture
    from scarecrow.system_audio_terminal import SystemAudioTerminalError
    from scarecrow.system_routing_boundary import SystemRoutingBoundary

    session = SimpleNamespace(session_dir=tmp_path, _mutation_lock=threading.RLock())
    registry = ArchiveRegistry(session, "recording")
    context = ClockContext(
        "recording",
        1,
        "sys",
        "1",
        "audio_sys",
        "epoch-1",
        RATE,
        ("ch0",),
        "0" * 64,
        "0",
        None,
        "resource-1",
    )
    capture = SystemAudioCapture(tmp_path / "audio_sys.wav", sample_rate=RATE)
    capture.bind_source_clock(context, registry)
    boundary = SystemRoutingBoundary()
    boundary.bind(capture, generation=1, segment=1)
    capture.start()
    if failure == "publication":
        monkeypatch.setattr(
            registry, "_publish", lambda: (_ for _ in ()).throw(OSError("disk"))
        )
    with pytest.raises((RuntimeError, OSError, ArchiveSpanError)):
        capture.routing_writer_barrier(
            current=lambda: failure != "stale",
            deadline=time.monotonic() + 2,
            context=replace(context, clock_epoch_id="epoch-2", routing_revision="1"),
        )
    assert capture._clock_context is context and not boundary.reference_ready
    assert capture.drain_buffer() is None
    if failure == "publication":
        with pytest.raises(SystemAudioTerminalError):
            capture.stop()
        assert not capture.is_durably_closed
        assert registry.assets["audio_sys"]["terminal_status"] == "incomplete"
    else:
        capture.stop()

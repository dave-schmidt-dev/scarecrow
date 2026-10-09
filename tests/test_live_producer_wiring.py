"""Headless Voices source-clock producer: drains -> turns -> live events."""

import functools
import json
from dataclasses import replace

import numpy as np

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

"""Batch jobs freeze span maps before queueing and carry them to live turns."""

import threading

import numpy as np
import pytest

from benchmarks._pipeline_qualification.manifest import validate_span_map
from scarecrow.batch_jobs import BatchCoordinatorBindings, _BatchCoordinatorCore
from scarecrow.batch_jobs.live_sink import LiveTurnSink, PersistedEvents
from scarecrow.batch_jobs.turn_clock import ELAPSED_ONLY_EVIDENCE, BatchTurn
from scarecrow.config import Config
from scarecrow.native_runtime.live_publication import LivePublisher
from scarecrow.recording_document_history import history_bytes
from scarecrow.recording_document_live import LiveRecording, LiveTurn
from scarecrow.recording_document_projection import project_recording_document
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_machine_projection import MachineStream
from scarecrow.source_sample_clock import ClockContext, ClockEnvelope
from scarecrow.source_span_buffer import FrozenSpanMap

RID = "synthetic"


def ctx(**kw):
    values = dict(
        recording_id=RID,
        capture_generation=0,
        source="mic",
        segment_id="1",
        audio_asset_id="asset",
        clock_epoch_id="epoch",
        sample_rate=16000,
        channel_layout=("mono",),
        config_digest="a" * 64,
        routing_revision="r1",
        aec_revision="a1",
        resource_incarnation="dev",
    )
    values.update(kw)
    return ClockContext(**values)


def span_map(i, count=160):
    start = i * count
    ns = start * 1_000_000_000 // 16000
    end = (start + count) * 1_000_000_000 // 16000
    return FrozenSpanMap(
        (
            ClockEnvelope(
                ctx(),
                count,
                start,
                1_000_000_000 + ns,
                1_000_000_000 + end,
                "available",
            ),
        )
    )


class Transcriber:
    consecutive_failures = 0
    unavailable_until = 0.0

    def __init__(self):
        self.core = None

    def transcribe_batch(self, audio, elapsed, *, source, with_tokens=False):
        self.core._on_result("hello", elapsed, source=source)
        return "hello"


def coordinator(turns):
    transcriber = Transcriber()
    core = _BatchCoordinatorCore(
        BatchCoordinatorBindings(
            transcriber=transcriber,
            on_transcript=lambda *a, **k: None,
            on_warning=lambda *a, **k: None,
            on_error=lambda *a, **k: None,
            post_to_ui=lambda cb, *a, **k: cb(*a, **k),
            cfg=Config(),
            mic_muted=lambda: False,
            sys_muted=lambda: False,
            rotation_guard=lambda: False,
            on_turn=turns.append if turns is not None else None,
        )
    )
    transcriber.core = core
    return core


def finish(core):
    for f in list(core._jobs.futures):
        f.result(timeout=5)
    core._jobs.close(wait=True)


def test_job_freezes_span_map_and_result_carries_it():
    turns = []
    core = coordinator(turns)
    sm = span_map(0)
    assert core._submit("mic", np.ones(160, dtype=np.float32), 7, sm)
    finish(core)
    assert len(turns) == 1 and isinstance(turns[0], BatchTurn)
    assert turns[0].span_map.digest == sm.digest
    assert turns[0].span_map.spans[0].archive_sample_start == 0


def test_elapsed_only_job_carries_explicit_unknown():
    turns = []
    core = coordinator(turns)
    assert core._submit("sys", np.ones(100, dtype=np.float32), 99)
    finish(core)
    (span,) = turns[0].span_map.spans
    assert span.archive_sample_start is None and span.sample_count == 100
    assert span.evidence_kind == ELAPSED_ONLY_EVIDENCE


def test_no_sink_leaves_tui_path_unchanged():
    core = coordinator(None)
    assert core._submit("mic", np.ones(10, dtype=np.float32), 0)
    finish(core)


def test_sink_failure_is_contained():
    def boom(turn):
        raise RuntimeError("sink down")

    core = coordinator([])
    core._bindings.on_turn = boom
    assert core._submit("mic", np.ones(10, dtype=np.float32), 0)
    finish(core)


def test_real_producer_churn_roundtrips_history_validator(tmp_path):
    """600 turns, each with its frozen span map, through the real sink."""
    live = LiveRecording(RID, machine=MachineStream(delta_bytes=8192, recording_id=RID))
    events = []
    publisher = LivePublisher(lambda **e: events.append(e))
    publisher.attach(live, RID)
    persisted = PersistedEvents()
    sink = LiveTurnSink(publisher, live, persisted)
    for i in range(600):
        event = {
            "type": "transcript",
            "elapsed": i,
            "timestamp": "2026-10-02T00:00:00",
            "text": f"words {i}",
            "source": "mic",
        }
        publisher.append(
            RID,
            LiveTurn(f"t{i}", event),
            generation=0,
            expected_count=live.count,
            expected_prefix_digest=live.prefix_digest,
        )
        persisted.record(event, f"t{i}")
        result = sink(BatchTurn("mic", f"words {i}", i, span_map(i)))
        assert result["kind"] == "delta", result
    assert live.count == 600 and live.machine.revision >= 600
    assert live.machine.compacted_revision > 0  # byte-driven compaction ran
    directory = tmp_path / RID
    directory.mkdir()
    (directory / "transcript.jsonl").write_bytes(live.source_bytes())
    store = RecordingDocumentStore(tmp_path)
    store.update_machine_state(RID, live.machine.to_state())
    doc = RecordingDocumentStore(tmp_path).load_document(RID)  # validator runs
    assert history_bytes(doc.history) == history_bytes([])
    stream = MachineStream.replay(doc.machine_state, recording_id=RID)
    assert stream.effective() == live.machine.effective()
    for fields in list(stream.effective().values())[:5]:
        validate_span_map(fields["span_map"])
    assert (
        project_recording_document(doc)["projection_digest"]
        == (live.project()["projection_digest"])
    )


def test_changed_span_map_digest_is_rejected():
    live = LiveRecording(RID)
    bad = span_map(0).to_dict()
    bad["digest"] = "0" * 64
    from scarecrow.recording_document import DocumentValidationError
    from scarecrow.recording_document_live import LiveTurn

    with pytest.raises(DocumentValidationError):
        live.append_turn(
            LiveTurn(
                "t0",
                {"type": "transcript", "text": "x", "source": "mic", "elapsed": 0},
                span_map=bad,
            ),
            generation=0,
            expected_count=0,
            expected_prefix_digest=live.prefix_digest,
        )
    assert threading.active_count() >= 1


class FlushTranscriber(Transcriber):
    def transcribe_batch(
        self,
        audio,
        elapsed,
        *,
        emit_callback,
        max_retries,
        source="mic",
        with_tokens=False,
    ):
        return "tail"


def test_final_flush_publishes_the_recorders_real_span_map(tmp_path):
    from tests.test_source_clock_feed import feed, recorder, write_all

    turns = []
    core = coordinator(turns)
    core._bindings.transcriber = FlushTranscriber()
    mic = recorder(tmp_path)
    feed(mic)
    feed(mic)
    write_all(mic)
    core._flush_final(mic, None, include_ui=False)
    core._jobs.close(wait=True)
    (turn,) = turns
    assert [s.archive_sample_start for s in turn.span_map.spans] == [0, 480]
    assert all(s.evidence_kind == "archive_write_ack" for s in turn.span_map.spans)


class FakePublisher:
    def attach(self, live, address):
        pass

    def detach(self, recording_id):
        pass

    def update(self, recording_id, turn_id, fields, *, generation):
        return {"kind": "delta", "turn_id": turn_id}


class FakeSession:
    def observe_events(self, callback):
        self.callback = callback


def test_new_recording_never_applies_prior_session_line_ids():
    from scarecrow.batch_jobs.live_sink import LiveSessionBinder

    binder = LiveSessionBinder(FakePublisher())
    binder.begin("rec-a", "a", FakeSession())
    event = {"type": "transcript", "text": "hi", "source": "mic", "elapsed": 3}
    binder._persisted.record(event, "line-0")  # persisted, span map still pending
    binder.begin("rec-b", "b", FakeSession())
    result = binder(BatchTurn("mic", "hi", 3, span_map(0)))
    assert result["kind"] == "unpersisted"


def _assert_detection_pcm(turns, audio):
    assert turns, "no turn reached the live sink"
    for turn in turns:
        assert turn.pcm is not None, f"{turn.source} turn lost its detection PCM"
        assert len(turn.pcm) == len(audio)


def test_final_flush_turns_carry_detection_pcm():
    from tests.test_batching import AUDIO, FakeRecorder

    turns = []
    core = coordinator(turns)
    core._bindings.transcriber = FlushTranscriber()
    tail = FakeRecorder(drain_buffer_result=AUDIO)
    core._flush_final(tail, FakeRecorder(drain_buffer_result=AUDIO), include_ui=False)
    core._jobs.close(wait=True)
    assert [turn.source for turn in turns] == ["mic", "sys"]
    _assert_detection_pcm(turns, AUDIO)
    submitted = []

    class Detector:
        def submit(self, entry_id, source, pcm, rate, **_extra):
            submitted.append((source, len(pcm)))

    persisted = PersistedEvents()
    sink = LiveTurnSink(FakePublisher(), LiveRecording(RID), persisted, Detector())
    for i, turn in enumerate(turns):
        event = {"source": turn.source, "elapsed": turn.elapsed, "text": turn.text}
        persisted.record(event, f"line-{i}")
        sink(turn)
    assert sink.no_pcm == 0
    assert submitted == [("mic", len(AUDIO)), ("sys", len(AUDIO))]


def test_detection_pcm_ledger_is_reaped_with_its_job():
    from tests.test_batching import AUDIO

    core = coordinator([])
    for elapsed in range(5):
        assert core._submit("mic", AUDIO, elapsed)
        core._mic_future.result(timeout=5)
    assert set(core._jobs.pcm) == set(core._jobs.spans) <= core._jobs.futures
    assert len(core._jobs.pcm) <= 1, "finished jobs kept their PCM"
    finish(core)


def test_terminal_tail_and_staged_turns_carry_detection_pcm():
    from tests.test_batch_terminal_integrity import coordinator as terminal
    from tests.test_batch_terminal_integrity import terminate
    from tests.test_batching import AUDIO, FakeRecorder

    cap, _transcripts, turns = terminal()
    core = cap._impl
    core._bindings.transcriber.transcribe_batch = lambda *_a, **_k: "staged"
    cap.submit("mic", AUDIO, 1)
    core._mic_future.result(timeout=1)
    assert not turns, "the worker published; nothing left for terminal staging"
    outcome = terminate(cap, None, FakeRecorder(drain_buffer_result=AUDIO))
    assert outcome.ok
    assert [turn.source for turn in turns] == ["mic", "sys"]
    _assert_detection_pcm(turns, AUDIO)

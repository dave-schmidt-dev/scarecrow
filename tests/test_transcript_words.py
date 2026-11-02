"""Word timings: piece aggregation and their flow into events and projection."""

from __future__ import annotations

import functools
import json
from pathlib import Path
from unittest.mock import patch

import numpy as np

from scarecrow.batch_jobs import BatchCoordinatorBindings, _BatchCoordinatorCore
from scarecrow.batch_jobs.live_sink import LiveSessionBinder
from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.config import Config
from scarecrow.recording_document import RecordingDocument
from scarecrow.recording_document_io import load_source_entries
from scarecrow.recording_document_projection import project_recording_document
from scarecrow.session import Session
from scarecrow.transcriber import Transcriber, TranscriberBindings
from scarecrow.transcript_words import aggregate_words

TEXT = "It was this observation."
TOKENS = [
    {"start": 0.32, "end": 0.56, "text": " It"},
    {"start": 0.56, "end": 0.8, "text": " was"},
    {"start": 0.8, "end": 1.04, "text": " this"},
    {"start": 1.04, "end": 1.36, "text": " obser"},
    {"start": 1.36, "end": 1.44, "text": "v"},
    {"start": 1.44, "end": 1.6, "text": "ation"},
    {"start": 1.6, "end": 1.72, "text": "."},
]
EXPECTED_WORDS = [
    [0.32, 0.56, "It"],
    [0.56, 0.8, "was"],
    [0.8, 1.04, "this"],
    [1.04, 1.72, "observation."],
]
FROZEN_WORDS = tuple(tuple(word) for word in EXPECTED_WORDS)


class FakePublisher:
    def __init__(self):
        self.updates = []

    def attach(self, live, address):
        pass

    def detach(self, recording_id):
        pass

    def append(
        self, recording_id, turn, *, generation, expected_count, expected_prefix_digest
    ):
        return {"kind": "delta"}

    def update(self, recording_id, turn_id, fields, *, generation):
        self.updates.append((turn_id, fields))
        return {"kind": "delta", "turn_id": turn_id}

    def resync(self, recording_id, reason):
        pass


class FakeDetector:
    def __init__(self):
        self.jobs = []

    def begin(self, session_dir):
        pass

    def end(self):
        pass

    def submit(self, entry_id, source, pcm, sample_rate, words=None):
        self.jobs.append(
            {
                "entry_id": entry_id,
                "source": source,
                "sample_rate": sample_rate,
                "words": words,
            }
        )
        return True


class FakeCapture:
    def drain_buffer(self):
        return np.ones(16000, dtype=np.float32)


def make_core(session, binder):
    owner = HeadlessCaptureExecutor()
    owner._session = session
    transcriber = Transcriber()
    core = _BatchCoordinatorCore(
        BatchCoordinatorBindings(
            transcriber=transcriber,
            on_transcript=functools.partial(
                owner._on_batch_transcript, session=session
            ),
            on_warning=lambda *a, **k: None,
            on_error=lambda *a, **k: None,
            post_to_ui=lambda callback, *a, **k: callback(*a, **k),
            cfg=Config(),
            mic_muted=lambda: False,
            sys_muted=lambda: False,
            rotation_guard=lambda: False,
            on_turn=binder,
        )
    )
    # Production wiring (capture_executor/monitoring.py): worker results reach
    # the coordinator through the transcriber's batch callbacks.
    transcriber.bind(
        TranscriberBindings(
            on_batch_result=lambda text, elapsed: core._on_result(
                text, elapsed, source="mic"
            ),
            on_sys_batch_result=lambda text, elapsed: core._on_result(
                text, elapsed, source="sys"
            ),
        )
    )
    return core


def finish(core):
    for future in list(core._jobs.futures):
        future.result(timeout=5)
    core._jobs.close(wait=True)


def transcript_events(session):
    return [
        json.loads(line)
        for line in session.transcript_path.read_text().splitlines()
        if json.loads(line).get("type") == "transcript"
    ]


def bind_live(session, detector):
    binder = LiveSessionBinder(FakePublisher(), detector=detector)
    rid = session.session_dir.name
    binder.begin(rid, rid, session)
    return binder


def test_subword_and_punctuation_pieces_aggregate_into_words() -> None:
    assert aggregate_words(TEXT, TOKENS) == EXPECTED_WORDS


def test_starts_are_non_decreasing_and_within_their_ends() -> None:
    words = aggregate_words(TEXT, TOKENS)
    assert words is not None
    for start, end, _text in words:
        assert start <= end
    starts = [word[0] for word in words]
    assert starts == sorted(starts)


def test_zero_duration_whole_word_is_preserved() -> None:
    tokens = [
        {"start": 0.0, "end": 0.5, "text": " One"},
        {"start": 0.5, "end": 0.5, "text": " brief"},
        {"start": 0.5, "end": 1.0, "text": " word."},
    ]
    assert aggregate_words("One brief word.", tokens) == [
        [0.0, 0.5, "One"],
        [0.5, 0.5, "brief"],
        [0.5, 1.0, "word."],
    ]


def test_zero_duration_piece_is_accepted() -> None:
    tokens = [
        {"start": 0.0, "end": 0.5, "text": " hel"},
        {"start": 0.5, "end": 0.5, "text": "lo"},
    ]
    assert aggregate_words("hello", tokens) == [[0.0, 0.5, "hello"]]


def test_punctuation_piece_attaches_to_previous_word() -> None:
    words = aggregate_words(TEXT, TOKENS)
    assert words is not None
    assert words[-1] == [1.04, 1.72, "observation."]


def test_reconstruction_mismatch_omits_words(caplog) -> None:
    tokens = [{"start": 0.0, "end": 0.5, "text": " hello"}]
    with caplog.at_level("DEBUG", logger="scarecrow.transcript_words"):
        assert aggregate_words("goodbye", tokens) is None
    assert "reconstruct" in caplog.text


def test_out_of_order_pieces_are_omitted(caplog) -> None:
    tokens = [
        {"start": 0.5, "end": 0.9, "text": " one"},
        {"start": 0.1, "end": 0.4, "text": " two"},
    ]
    with caplog.at_level("DEBUG", logger="scarecrow.transcript_words"):
        assert aggregate_words("one two", tokens) is None


def test_token_less_daemon_warns_once_across_two_batches(caplog) -> None:
    warnings: list[str] = []
    transcriber = Transcriber(TranscriberBindings(on_warning=warnings.append))
    responses = [{"text": "one"}, {"text": "two"}]
    with (
        patch(
            "scarecrow.transcriber.client.stt_pcm",
            side_effect=lambda *a, **k: responses.pop(0),
        ),
        caplog.at_level("WARNING", logger="scarecrow.transcriber"),
    ):
        transcriber.transcribe_batch(
            np.zeros(16000, dtype=np.float32), 0, with_tokens=True
        )
        transcriber.transcribe_batch(
            np.zeros(16000, dtype=np.float32), 1, with_tokens=True
        )

    assert len(warnings) == 1
    assert "split_unavailable" in warnings[0]
    assert caplog.text.count("split_unavailable") == 1


def test_tokens_reach_event_detection_and_projection(tmp_path) -> None:
    detector = FakeDetector()
    session = Session(base_dir=tmp_path)
    binder = bind_live(session, detector)
    core = make_core(session, binder)

    with patch(
        "scarecrow.transcriber.client.stt_pcm",
        return_value={"text": TEXT, "tokens": TOKENS},
    ):
        assert core._submit("mic", np.ones(16000, dtype=np.float32), 3)
        finish(core)
    session.force_flush()

    (event,) = transcript_events(session)
    assert event["words"] == EXPECTED_WORDS

    (job,) = detector.jobs
    assert job["words"] == FROZEN_WORDS

    source_sha256, entries = load_source_entries(session.session_dir)
    entry = next(item for item in entries if item.text == TEXT)
    assert entry.words == FROZEN_WORDS
    document = RecordingDocument(
        session_id=session.session_dir.name,
        source_sha256=source_sha256,
        entries=entries,
    )
    projection = project_recording_document(document)
    projected = next(item for item in projection["entries"] if item["text"] == TEXT)
    assert projected["words"] == EXPECTED_WORDS

    binder.end()
    session.finalize()


def test_words_survive_the_stop_flush(tmp_path) -> None:
    detector = FakeDetector()
    session = Session(base_dir=tmp_path)
    binder = bind_live(session, detector)
    core = make_core(session, binder)

    with patch(
        "scarecrow.transcriber.client.stt_pcm",
        return_value={"text": TEXT, "tokens": TOKENS},
    ):
        core._flush_final(FakeCapture(), None, include_ui=False)
        core._jobs.close(wait=True)
    session.force_flush()

    (event,) = transcript_events(session)
    assert event["words"] == EXPECTED_WORDS

    _, entries = load_source_entries(session.session_dir)
    entry = next(item for item in entries if item.text == TEXT)
    assert entry.words == FROZEN_WORDS

    binder.end()
    session.finalize()


def test_transcript_event_without_words_round_trips_unchanged(
    tmp_path: Path,
) -> None:
    """An event with no word timings gains no ``words`` key on the way back."""
    from scarecrow.recording_document import RecordingEntry
    from scarecrow.recording_document_io import load_source_entries

    raw = {
        "type": "transcript",
        "elapsed": 3,
        "timestamp": "2026-10-09T12:00:00",
        "text": "hello world",
        "source": "mic",
    }
    session_dir = tmp_path / "no_words"
    session_dir.mkdir()
    encoded = (json.dumps(raw) + "\n").encode("utf-8")
    (session_dir / "transcript.jsonl").write_bytes(encoded)

    _, entries = load_source_entries(session_dir)
    (entry,) = entries
    assert entry.words is None
    assert "words" not in entry.to_dict()
    assert RecordingEntry.from_dict(entry.to_dict()) == entry
    assert (session_dir / "transcript.jsonl").read_bytes() == encoded


def test_transcript_event_words_round_trip_and_project(tmp_path: Path) -> None:
    """Word timings survive the source parse, entry round trip and projection."""
    from scarecrow.recording_document import RecordingDocument, RecordingEntry
    from scarecrow.recording_document_io import load_source_entries
    from scarecrow.recording_document_projection import project_recording_document

    words = [[0.0, 0.5, "hello"], [0.5, 1.0, "world"]]
    raw = {
        "type": "transcript",
        "elapsed": 3,
        "timestamp": "2026-10-09T12:00:00",
        "text": "hello world",
        "source": "mic",
        "words": words,
    }
    session_dir = tmp_path / "with_words"
    session_dir.mkdir()
    (session_dir / "transcript.jsonl").write_text(json.dumps(raw) + "\n")

    source_sha256, entries = load_source_entries(session_dir)
    (entry,) = entries
    assert entry.words == ((0.0, 0.5, "hello"), (0.5, 1.0, "world"))
    assert entry.to_dict()["words"] == words
    assert RecordingEntry.from_dict(entry.to_dict()) == entry

    document = RecordingDocument(
        session_id=session_dir.name, source_sha256=source_sha256, entries=entries
    )
    projection = project_recording_document(document)
    (projected,) = [
        item for item in projection["entries"] if item["entry_type"] == "transcript"
    ]
    assert projected["words"] == words

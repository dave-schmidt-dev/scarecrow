"""Live speaker detection: clustering, naming, human-wins gate, failure, wiring."""

from __future__ import annotations

import logging
import os
import queue
import shutil
import subprocess
import threading
import time
import wave

import numpy as np
import pytest

import scarecrow.live_speaker_detection as detection
from scarecrow.batch_jobs.live_sink import NO_PCM_LOG, LiveSessionBinder
from scarecrow.batch_jobs.turn_clock import BatchTurn
from scarecrow.config import Config
from scarecrow.live_speaker_changes import (
    change_word_indexes,
    find_change_times,
    snap_to_word_gaps,
)
from scarecrow.live_speaker_detection import (
    LOST_WORK_LOG,
    NOTICE,
    LiveSpeakerDetector,
    ProcessEmbedder,
    select_speech_window,
)
from scarecrow.live_speaker_labels import append_op, fold, read_ops
from scarecrow.live_speaker_runtime import detector_for_runtime
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.recording_document_io import load_source_entries
from scarecrow.session import Session
from scarecrow.speaker_library import SampleMeta, SpeakerLibrary, migrate_library
from scarecrow.speaker_library.primitives import EMBEDDING_MODEL_ID
from tests.helpers import wait_until

RATE = 16000


def tone(seconds: float, amp: float = 0.3) -> np.ndarray:
    t = np.arange(int(seconds * RATE)) / RATE
    return (amp * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def unit(index: int, dim: int = 256) -> np.ndarray:
    vec = np.zeros(dim)
    vec[index] = 1.0
    return vec


def varied_voice(primary: int, variation: int) -> np.ndarray:
    """Synthetic unit vector with cosine 0.60 to its talker's base vector."""
    vec = np.zeros(256)
    vec[primary] = 0.6
    vec[variation] = 0.8
    return vec


class FakeEmbedder:
    """Returns scripted vectors in submission order; records window lengths."""

    def __init__(self, vectors, gate: threading.Event | None = None):
        self.vectors, self.gate = list(vectors), gate
        self.windows: list[int] = []
        self.closed = False

    def embed(self, pcm, sample_rate):
        if self.gate is not None:
            self.gate.wait(5)
        self.windows.append(len(pcm))
        return self.vectors.pop(0)

    def close(self):
        self.closed = True


class MarkerEmbedder:
    """Vector A for positive-mean PCM, B for negative-mean PCM (marker stub)."""

    def __init__(self):
        self.windows: list[int] = []
        self.closed = False

    def embed(self, pcm, sample_rate):
        self.windows.append(len(pcm))
        return unit(0) if float(np.mean(pcm)) > 0.0 else unit(1)

    def close(self):
        self.closed = True


SPLIT_WORDS = (
    (0.0, 0.5, "we"),
    (0.6, 1.2, "need"),
    (1.3, 2.35, "this"),
    (2.45, 3.0, "then"),
    (3.1, 4.2, "that"),
)


def marked_pcm(seconds: float, boundary: float = 2.4) -> np.ndarray:
    """Constant +0.3 before ``boundary``, -0.3 after: the marker stub's input."""
    pcm = np.full(int(seconds * RATE), -0.3, np.float32)
    pcm[: int(boundary * RATE)] = 0.3
    return pcm


def detector(embedder, library=None, **kw) -> LiveSpeakerDetector:
    return LiveSpeakerDetector(
        embedder_factory=lambda: embedder, library_loader=lambda: library, **kw
    )


def wait_for(predicate, timeout: float = 5.0) -> None:
    wait_until(predicate, timeout=timeout)


def detects(path) -> list[dict]:
    return [op for op in read_ops(path)[0] if op["op"] == "detect"]


def run(det, path, items, expected_embeddings, expected_ops=None):
    det._queue_size = max(det._queue_size, len(items))
    det.begin(path)
    for entry_id, pcm in items:
        assert det.submit(entry_id, "mic", pcm, RATE)
    wait_for(lambda: det.embeddings >= expected_embeddings)
    want = expected_embeddings if expected_ops is None else expected_ops
    wait_for(lambda: len(detects(path)) >= want)


def library_with(tmp_path, name: str, vector: np.ndarray) -> SpeakerLibrary:
    path = tmp_path / "known_speakers.json"
    lib = SpeakerLibrary.load(path)
    meta = SampleMeta(
        "2026-01-01_00-00-00", "2026-01-01", 10.0, None, lib.embedding_model
    )
    assert lib.admit(name, vector, meta).ok
    lib.save()
    return SpeakerLibrary.load(path)


def test_orthogonal_embeddings_yield_two_clusters(tmp_path):
    det = detector(FakeEmbedder([unit(0), unit(1), unit(0), unit(1), unit(0), unit(1)]))
    run(
        det,
        tmp_path,
        [(f"line_{i}", tone(2)) for i in range(6)],
        6,
    )
    det.end()
    ops, _ = read_ops(tmp_path)
    state = fold(ops, [(f"line_{i}", "mic") for i in range(6)])
    assignments = state.assignments
    assert assignments["line_0"] == assignments["line_2"] == assignments["line_4"]
    assert assignments["line_1"] == assignments["line_3"] == assignments["line_5"]
    assert assignments["line_0"] != assignments["line_1"]
    assert all("SPEAKER_" not in sid for sid in state.speakers)
    assert all("name" not in op for op in detects(tmp_path))


def test_short_turn_variation_stabilizes_two_voices_and_promotes_third(tmp_path):
    vectors = [
        unit(0),
        unit(1),
        varied_voice(0, 10),
        varied_voice(1, 11),
        unit(0),
        unit(1),
        unit(2),
        varied_voice(2, 12),
        unit(2),
        unit(3),  # one-off outlier remains unattributed
    ]
    det = detector(FakeEmbedder([*vectors, unit(0)]))
    det.begin(tmp_path)
    active = det._session
    items = [(f"turn_{i}", tone(1.2)) for i in range(len(vectors))]

    def submit_and_drain(index):
        entry_id, pcm = items[index]
        assert det.submit(entry_id, "mic", pcm, RATE)
        wait_for(
            lambda: (
                det.embeddings >= index + 1
                and active.jobs.empty()
                and det._in_flight == 0
            )
        )

    for index in range(4):
        submit_and_drain(index)
    provisional_ops = read_ops(tmp_path)[0]
    provisional = fold(
        provisional_ops, [(entry_id, "mic") for entry_id, _ in items[:4]]
    )
    voice_a = provisional.assignments["turn_0"]
    voice_b = provisional.assignments["turn_1"]
    assert provisional.assignments["turn_2"] == voice_a
    assert provisional.assignments["turn_3"] == voice_b
    assert provisional.speakers[voice_a]["name"] == "Speaker 1"
    assert provisional.speakers[voice_b]["name"] == "Speaker 2"
    assert provisional.speakers[voice_a]["provisional"] is True
    assert provisional.speakers[voice_b]["provisional"] is True
    assert active.clusters.get("mic", []) == []

    for index in range(4, len(vectors)):
        submit_and_drain(index)
    ops = read_ops(tmp_path)[0]
    final = fold(ops, [(entry_id, "mic") for entry_id, _ in items])
    voice_c = final.assignments["turn_6"]
    assert final.assignments["turn_4"] == final.assignments["turn_0"]
    assert final.assignments["turn_5"] == final.assignments["turn_1"]
    assert final.assignments["turn_8"] == voice_c
    assert len(active.clusters["mic"]) == 3
    assert [final.speakers[sid]["name"] for sid in (voice_a, voice_b, voice_c)] == [
        "Speaker 1",
        "Speaker 2",
        "Speaker 3",
    ]
    assert all(
        final.speakers[sid]["provisional"] is False
        for sid in (voice_a, voice_b, voice_c)
    )
    outlier = final.assignments["turn_9"]
    assert outlier.startswith("ls:unknown:")
    assert outlier not in final.speakers

    entries = [(entry_id, "mic") for entry_id, _ in items]
    append_op(
        tmp_path, {"op": "label", "speaker_id": voice_a, "name": "AP"}, entries=entries
    )
    append_op(
        tmp_path,
        {"op": "label", "speaker_id": voice_b, "name": "Matt"},
        entries=entries,
    )
    assert det.submit("turn_10", "mic", tone(1.2), RATE)
    wait_for(
        lambda: (
            det.embeddings >= len(vectors) + 1
            and active.jobs.empty()
            and det._in_flight == 0
        )
    )
    det.end()
    renamed = fold(read_ops(tmp_path)[0], [*entries, ("turn_10", "mic")])
    assert renamed.speakers[voice_a]["name"] == "AP"
    assert renamed.speakers[voice_a]["human"] is True
    assert renamed.speakers[voice_b]["name"] == "Matt"


def test_high_tier_library_match_names_the_speaker(tmp_path):
    lib = library_with(tmp_path, "Alice", unit(3))
    det = detector(FakeEmbedder([unit(3)]), library=lib)
    run(det, tmp_path, [("line_1", tone(2))], 1)
    det.end()
    (op,) = detects(tmp_path)
    assert op["name"] == "Alice"


def test_schema_two_library_yields_no_name(tmp_path):
    library_with(tmp_path, "Alice", unit(3))
    migrate_library(tmp_path / "known_speakers.json")
    lib = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    assert lib.schema_version == 2 and lib.embedding_model == EMBEDDING_MODEL_ID
    det = detector(FakeEmbedder([unit(3)]), library=lib)
    run(det, tmp_path, [("line_1", tone(2))], 1)
    det.end()
    (op,) = detects(tmp_path)
    assert "name" not in op


def test_below_change_threshold_detect_leaves_human_correction(tmp_path):
    det = detector(FakeEmbedder([unit(0), unit(1), unit(1)]))
    run(det, tmp_path, [("line_1", tone(2))], 1)
    human = append_op(
        tmp_path,
        {"op": "assign", "entry_id": "line_1", "scope": "following"},
        entries=[("line_1", "mic")],
        create_new=True,
    )["speaker_id"]
    assert det.submit("line_2", "mic", tone(2), RATE)  # new voice: below bar
    wait_for(lambda: det.embeddings == 2)
    assert det.submit("line_3", "mic", tone(2), RATE)  # same voice again: 1.0
    wait_for(lambda: len(detects(tmp_path)) >= 2)
    det.end()
    ops = read_ops(tmp_path)[0]
    assert [op["entry_id"] for op in detects(tmp_path)] == ["line_1", "line_3"]
    entries = [("line_1", "mic"), ("line_2", "mic"), ("line_3", "mic")]
    state = fold(ops, entries)
    assert state.assignments["line_2"] == human  # human correction unchanged
    assert state.assignments["line_3"] != human  # confident detect may move


def test_under_one_second_of_speech_yields_no_embedding(tmp_path):
    embedder = FakeEmbedder([unit(0)])
    det = detector(embedder)
    short = np.concatenate([tone(0.8), np.zeros(RATE * 2, np.float32)])
    run(det, tmp_path, [("line_1", short), ("line_2", tone(2))], 1)
    det.end()
    assert embedder.windows == [2 * RATE]
    assert [op["entry_id"] for op in detects(tmp_path)] == ["line_2"]


def test_window_is_the_loudest_region(tmp_path):
    pcm = np.concatenate([tone(5, 0.05), tone(6, 0.5), tone(5, 0.05)])
    window = select_speech_window(pcm, RATE)
    assert len(window) == 6 * RATE
    assert float(np.abs(window).max()) == pytest.approx(0.5, abs=1e-3)
    assert select_speech_window(np.zeros(RATE * 3, np.float32), RATE) is None


def test_full_queue_counts_drops_without_blocking(tmp_path):
    gate = threading.Event()
    det = detector(FakeEmbedder([unit(0)] * 8, gate), queue_size=4)
    det.begin(tmp_path)
    assert det.submit("line_0", "mic", tone(2), RATE)
    wait_for(lambda: det._session.jobs.empty())  # worker holds job 0 at the gate
    started = time.monotonic()
    results = [det.submit(f"line_{i}", "mic", tone(2), RATE) for i in range(1, 7)]
    assert time.monotonic() - started < 0.5
    assert results == [True] * 4 + [False] * 2
    assert det.dropped == 2
    gate.set()
    det.end()


def bound_binder(tmp_path, det):
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    binder = LiveSessionBinder(runtime.live_publisher, detector=det)
    session = Session(base_dir=tmp_path)
    rid = session.session_dir.name
    binder.begin(rid, rid, session)
    return binder, session


def persist_turn(binder, session, text, elapsed, pcm):
    event = {
        "type": "transcript",
        "elapsed": elapsed,
        "timestamp": "2026-10-02T01:02:03",
        "text": text,
        "source": "mic",
    }
    assert session.append_event(event)
    return binder(BatchTurn("mic", text, elapsed, None, pcm, RATE))


def test_crashing_embedder_keeps_every_line_and_notices_once(tmp_path):
    class Crashing(FakeEmbedder):
        def embed(self, pcm, sample_rate):
            raise RuntimeError("child died")

    notices: list[str] = []
    embedder = Crashing([])
    det = detector(embedder, on_notice=notices.append)
    binder, session = bound_binder(tmp_path, det)
    for i in range(3):
        persist_turn(binder, session, f"turn {i}", i, tone(2))
    wait_for(lambda: notices)
    persist_turn(binder, session, "turn 3", 3, tone(2))  # after the failure
    session.force_flush()
    _, entries = load_source_entries(session.session_dir)
    assert [e.text for e in entries if e.entry_type == "transcript"] == [
        "turn 0",
        "turn 1",
        "turn 2",
        "turn 3",
    ]
    binder.end()  # must not raise
    det.end()
    assert notices == [NOTICE] and embedder.closed
    assert detects(session.session_dir) == []
    session.finalize()


def _failure_session(tmp_path) -> tuple[LiveSpeakerDetector, detection._Session]:
    det = detector(FakeEmbedder([]))
    return det, detection._Session(session_dir=tmp_path, jobs=queue.Queue())


def _assert_logs_repr_and_traceback(caplog, exc) -> None:
    (record,) = [r for r in caplog.records if r.name == detection.__name__]
    assert "RuntimeError()" in record.getMessage()
    assert record.exc_info[1] is exc


def test_fail_logs_exception_repr_and_traceback(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger=detection.__name__)
    det, state = _failure_session(tmp_path)
    exc = RuntimeError()  # no message: %s would render empty
    det._fail(state, exc)
    _assert_logs_repr_and_traceback(caplog, exc)


def test_skipped_turn_logs_exception_repr_and_traceback(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger=detection.__name__)
    det, state = _failure_session(tmp_path)
    exc = RuntimeError()
    assert det._skip_failed_turn(state, exc) is True
    _assert_logs_repr_and_traceback(caplog, exc)


def test_detect_entry_id_is_the_document_entry_id(tmp_path):
    snapshots: list[int] = []
    det = detector(FakeEmbedder([unit(0)]), on_snapshot=lambda: snapshots.append(1))
    binder, session = bound_binder(tmp_path, det)
    persist_turn(binder, session, "hello", 1, tone(2))
    # The journal write precedes the callback on the detector worker.
    wait_for(lambda: len(detects(session.session_dir)) == 1 and snapshots == [1])
    session.force_flush()
    _, entries = load_source_entries(session.session_dir)
    (transcript,) = [e for e in entries if e.entry_type == "transcript"]
    assert detects(session.session_dir)[0]["entry_id"] == transcript.entry_id
    assert snapshots == [1]
    binder.end()
    session.finalize()


def test_state_resets_between_sessions(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    det = detector(FakeEmbedder([unit(0), unit(0)]))
    run(det, first, [("line_1", tone(2))], 1)
    det.end()
    assert det._session is None
    run(det, second, [("line_1", tone(2))], 2, expected_ops=1)
    det.end()
    ops = detects(second)
    second_state = fold(read_ops(second)[0], [("line_1", "mic")])
    second_id = second_state.assignments["line_1"]
    assert second_id.startswith("ls:unknown:")
    assert second_id not in second_state.speakers
    assert all(op["entry_id"] == "line_1" for op in ops)


def test_flag_off_builds_nothing():
    assert detector_for_runtime(object(), Config(LIVE_SPEAKER_DETECTION=False)) is None
    det = detector_for_runtime(object(), Config())
    assert isinstance(det, LiveSpeakerDetector) and det._embedder.current is None


def test_split_line_yields_split_and_two_sub_detects(tmp_path):
    det = detector(MarkerEmbedder())
    det.begin(tmp_path)
    assert det.submit("line_1", "mic", marked_pcm(5.0), RATE, SPLIT_WORDS)
    wait_for(lambda: len(detects(tmp_path)) == 2)
    det.end()
    ops = read_ops(tmp_path)[0]
    splits = [op for op in ops if op["op"] == "split"]
    assert [op["entry_id"] for op in splits] == ["line_1"]
    assert splits[0]["at_words"] == [3]
    sub = detects(tmp_path)
    assert [op["entry_id"] for op in sub] == ["line_1~1", "line_1~2"]
    assert sub[0]["speaker_id"] != sub[1]["speaker_id"]


def test_single_speaker_line_stays_whole(tmp_path):
    det = detector(MarkerEmbedder())
    det.begin(tmp_path)
    pcm = np.full(5 * RATE, 0.3, np.float32)
    assert det.submit("line_1", "mic", pcm, RATE, SPLIT_WORDS)
    wait_for(lambda: len(detects(tmp_path)) == 1)
    det.end()
    assert [op["op"] for op in read_ops(tmp_path)[0]] == ["detect"]
    assert detects(tmp_path)[0]["entry_id"] == "line_1"


def test_short_line_is_never_split(tmp_path):
    det = detector(MarkerEmbedder())
    det.begin(tmp_path)
    assert det.submit("line_1", "mic", marked_pcm(2.5, boundary=1.2), RATE, SPLIT_WORDS)
    wait_for(lambda: len(detects(tmp_path)) == 1)
    det.end()
    assert [op["op"] for op in read_ops(tmp_path)[0]] == ["detect"]


def test_truncated_pcm_is_never_split(tmp_path):
    det = detector(MarkerEmbedder())
    det.begin(tmp_path)
    words = tuple((i * 7.5, i * 7.5 + 6.0, f"w{i}") for i in range(4))
    assert det.submit("line_1", "mic", marked_pcm(30.0, boundary=15.0), RATE, words)
    wait_for(lambda: len(detects(tmp_path)) == 1)
    det.end()
    assert [op["op"] for op in read_ops(tmp_path)[0]] == ["detect"]


def test_split_disabled_never_splits(tmp_path):
    det = detector(MarkerEmbedder(), split_enabled=False)
    det.begin(tmp_path)
    assert det.submit("line_1", "mic", marked_pcm(5.0), RATE, SPLIT_WORDS)
    wait_for(lambda: len(detects(tmp_path)) == 1)
    det.end()
    assert [op["op"] for op in read_ops(tmp_path)[0]] == ["detect"]


def test_change_word_indexes_no_change_is_empty():
    words = ((0.0, 1.0, "a"), (1.5, 2.5, "b"))
    assert change_word_indexes([unit(0)] * 6, words, 5.0, similarity=0.9) == []


def test_change_word_indexes_snaps_one_change_to_nearest_gap():
    a, b = unit(0), unit(1)
    words = ((0.0, 0.9, "a"), (1.0, 1.9, "b"), (2.0, 2.9, "c"), (3.0, 4.0, "d"))
    vectors = [a, a, a, a, b, b]
    assert find_change_times(vectors, 5.25, similarity=0.45) == [3.375]
    assert snap_to_word_gaps([3.0], words) == [3]
    assert change_word_indexes(vectors, words, 5.25, similarity=0.45) == [3]


def test_change_word_indexes_respects_min_side():
    a, b = unit(0), unit(1)
    words = ((0.0, 0.4, "a"), (0.5, 1.0, "b"))
    assert change_word_indexes([a, b, b], words, 2.5, similarity=0.9) == []


def test_change_word_indexes_caps_at_three():
    a, b = unit(0), unit(1)
    vectors = [a if (index // 2) % 2 == 0 else b for index in range(16)]
    words = tuple((i * 1.0, i * 1.0 + 0.8, f"w{i}") for i in range(10))
    at_words = change_word_indexes(vectors, words, 12.0, similarity=0.9)
    assert 0 < len(at_words) <= 3
    assert at_words == sorted(set(at_words))


def _cached_model() -> bool:
    try:
        from huggingface_hub import try_to_load_from_cache

        return isinstance(
            try_to_load_from_cache(EMBEDDING_MODEL_ID, "pytorch_model.bin"), str
        )
    except Exception:
        return False


def _say(tmp_path, voice: str, text: str) -> np.ndarray:
    aiff, wav = tmp_path / f"{voice}.aiff", tmp_path / f"{voice}.wav"
    subprocess.run(["say", "-v", voice, "-o", str(aiff), text], check=True)
    subprocess.run(
        ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", str(aiff), str(wav)],
        check=True,
    )
    with wave.open(str(wav)) as handle:
        raw = handle.readframes(handle.getnframes())
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32767.0


@pytest.mark.skipif(
    not os.environ.get("SCARECROW_HOST_TESTS")
    or not _cached_model()
    or not (shutil.which("say") and shutil.which("afconvert")),
    reason="host-only: needs SCARECROW_HOST_TESTS, the cached model, and say",
)
def test_host_real_pcm_embeds_with_cached_model(tmp_path):
    text = "The quick brown fox jumps over the lazy dog near the river bank."
    a, b = _say(tmp_path, "Samantha", text), _say(tmp_path, "Daniel", text)
    a2 = _say(tmp_path, "Samantha", "Please call Stella and ask her to bring things.")
    embedder = ProcessEmbedder()
    try:
        vectors = [
            embedder.embed(select_speech_window(x, RATE), RATE) for x in (a, a2, b)
        ]
    finally:
        started = time.monotonic()
        embedder.close()
        assert time.monotonic() - started < 3.0
    units = [v / np.linalg.norm(v) for v in vectors]
    same, cross = float(units[0] @ units[1]), float(units[0] @ units[2])
    print(f"same-voice cosine={same:.3f} cross-voice cosine={cross:.3f}")
    assert all(v.shape == (256,) and np.isfinite(v).all() for v in vectors)
    assert same > cross


def test_session_dir_renamed_at_stop_is_quiet(tmp_path):
    notices: list[str] = []
    gone = tmp_path / "renamed-away"
    det = detector(FakeEmbedder([unit(0)]), on_notice=notices.append)
    det.begin(gone)  # the directory no longer exists at the old path
    assert det.submit("line_1", "mic", tone(2), RATE)
    wait_for(lambda: det.embeddings == 1)
    time.sleep(0.05)  # let the worker reach the journal append
    det.end()
    assert notices == [] and not gone.exists()


def test_runtime_factory_hooks_emit_snapshot_and_notice(tmp_path):
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    assert callable(getattr(runtime, "handle_live_speaker_op", None))

    class FakeRuntime:
        def __init__(self):
            self.calls = []

        def handle_live_speaker_op(self, payload):
            self.calls.append(payload)

        def emit_status(self, message, **kw):
            self.calls.append((message, kw))

    fake = FakeRuntime()
    det = detector_for_runtime(fake, Config())
    det._on_snapshot()
    det._on_notice(NOTICE)
    assert fake.calls == [{"op": "snapshot"}, (NOTICE, {"warning": True})]


class StopGate:
    """Holds the worker at one hook point until ``end()`` invalidates its session."""

    def __init__(self, det: LiveSpeakerDetector):
        self.det, self.reached = det, threading.Event()

    def hold(self) -> None:
        state = self.det._session
        self.reached.set()
        wait_for(lambda: self.det._session is not state)

    def end(self) -> None:
        wait_for(self.reached.is_set)
        self.det.end()


class HeldEmbedder(FakeEmbedder):
    """Holds each embed call at the stop gate, then answers ``unit(0)``."""

    def __init__(self):
        super().__init__([unit(0)] * 8)
        self.stop: StopGate | None = None

    def embed(self, pcm, sample_rate):
        self.stop.hold()
        return super().embed(pcm, sample_rate)


def lost_logs(caplog) -> list[tuple]:
    """(queued, invalidated, lost_segments) of each lost-work warning."""
    return [r.args for r in caplog.records if r.msg == LOST_WORK_LOG]


def test_end_counts_queued_and_invalidated_detection_work(
    tmp_path, caplog, monkeypatch
):
    caplog.set_level(logging.WARNING, logger=detection.__name__)
    paths = [tmp_path / name for name in ("embedded", "dequeued", "startup", "split")]
    for path in paths:
        path.mkdir()

    def finish(det: LiveSpeakerDetector, path, gate: StopGate, *job) -> tuple:
        det.begin(path)
        assert det.submit(*job)
        gate.end()
        return lost_logs(caplog)[-1]

    # Three jobs wait in the queue while the first is discarded after embedding.
    held = HeldEmbedder()
    det = detector(held, stop_timeout=10.0)
    held.stop = embedded = StopGate(det)
    det.begin(paths[0])
    assert det.submit("line_0", "mic", tone(2), RATE)
    wait_for(embedded.reached.is_set)
    queued = [det.submit(f"line_{i}", "mic", tone(2), RATE) for i in (1, 2, 3)]
    assert queued == [True] * 3
    embedded.end()
    counts = [lost_logs(caplog)[-1]]

    # Invalidated between the dequeue and the current-session check.
    unused = FakeEmbedder([unit(0)])
    det = detector(unused, stop_timeout=10.0)
    dequeued, current = StopGate(det), det._current

    def current_after_stop(state) -> bool:
        if not dequeued.reached.is_set():
            dequeued.hold()
        return current(state)

    det._current = current_after_stop
    counts.append(finish(det, paths[1], dequeued, "line_0", "mic", tone(2), RATE))

    # Invalidated while the embedding child starts.
    started = FakeEmbedder([unit(0)])

    def starting_embedder() -> FakeEmbedder:
        startup.hold()
        return started

    det = LiveSpeakerDetector(
        embedder_factory=starting_embedder,
        library_loader=lambda: None,
        stop_timeout=10.0,
    )
    startup = StopGate(det)
    counts.append(finish(det, paths[2], startup, "line_0", "mic", tone(2), RATE))

    # Invalidated after the split op is journaled, before any sub-entry detect.
    det = detector(MarkerEmbedder(), stop_timeout=10.0)
    split, append = StopGate(det), detection.append_op

    def append_then_hold(session_dir, op, **kw):
        written = append(session_dir, op, **kw)
        if op["op"] == "split":
            split.hold()
        return written

    monkeypatch.setattr(detection, "append_op", append_then_hold)
    job = ("line_1", "mic", marked_pcm(5.0), RATE, SPLIT_WORDS)
    counts.append(finish(det, paths[3], split, *job))

    assert counts == [(3, 1, 1), (0, 1, 1), (0, 1, 1), (0, 1, 2)]
    assert sum(c[1] for c in counts) == 4 and sum(c[2] for c in counts) == 5
    assert len(lost_logs(caplog)) == 4
    assert held.windows == [2 * RATE] and unused.windows == []
    assert started.closed and started.windows == []
    assert all(detects(path) == [] for path in paths)
    assert [op["op"] for op in read_ops(paths[3])[0]] == ["split"]


def test_completed_detection_logs_no_lost_work(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger=detection.__name__)
    det = detector(MarkerEmbedder())
    det.begin(tmp_path)
    assert det.submit("line_1", "mic", marked_pcm(5.0), RATE, SPLIT_WORDS)
    wait_for(lambda: len(detects(tmp_path)) == 2 and det._in_flight == 0)
    det.end()
    assert lost_logs(caplog) == []


def test_pcm_less_final_turns_are_counted_at_session_end(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="scarecrow.batch_jobs.live_sink")
    det = detector(FakeEmbedder([unit(0)]))
    binder, session = bound_binder(tmp_path, det)
    persist_turn(binder, session, "turn 0", 0, tone(2))
    persist_turn(binder, session, "final a", 1, None)
    persist_turn(binder, session, "final b", 2, None)
    wait_for(lambda: len(detects(session.session_dir)) == 1)
    binder.end()
    binder.end()  # a second end logs nothing more
    assert [r.args for r in caplog.records if r.msg == NO_PCM_LOG] == [(2,)]
    session.finalize()

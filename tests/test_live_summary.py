"""Live summary scheduler, sidecar, name substitution, and snapshot command.

Every generator here is fake: no GGUF is loaded and no real signals are sent
(``signal_fn`` records them). The tests cover the refresh triggers, the
STOP/CONT admission around STT and detection, abandoned refreshes, the strict
output contract, atomic sidecar replacement, fold-based name substitution,
pass A rebuilds after an assign, pass B failure after a delete, and the
``live_summary_snapshot`` bridge command.
"""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from pathlib import Path

import numpy as np

from scarecrow.live_speaker_detection import LiveSpeakerDetector
from scarecrow.live_speaker_labels import append_op
from scarecrow.live_summary import (
    PASS_A_SYSTEM,
    PASS_A_SYSTEM_UNATTRIBUTED,
    PASS_B_SYSTEM,
    REFRESH_INTERVAL_SECONDS,
    SUSPEND_ABANDON_SECONDS,
    WORD_TRIGGER,
    LiveSummaryScheduler,
    parse_sections,
)
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import CommandName, EventName, RuntimeCommand
from scarecrow.transcriber import Transcriber

RATE = 16000


def tone(seconds: float, amp: float = 0.3) -> np.ndarray:
    t = np.arange(int(seconds * RATE)) / RATE
    return (amp * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def words(count: int) -> str:
    return " ".join(f"w{i}" for i in range(count))


def sections(overview: str) -> dict[str, object]:
    return {
        "overview": overview,
        "key_points": [],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
    }


def batch(overview_add: str) -> dict[str, object]:
    """An append-contract pass A answer carrying only an overview sentence."""
    return {
        "overview_add": overview_add,
        "key_points": [],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
    }


def transcript_event(text: str, source: str = "mic") -> dict[str, object]:
    return {
        "type": "transcript",
        "text": text,
        "source": source,
        "elapsed": 0.0,
        "timestamp": "2026-10-09T00:00:00",
    }


def note_event(
    text: str, annotation_id: str = "ann1", tag: str = "TASK"
) -> dict[str, object]:
    return {
        "type": "note",
        "tag": tag,
        "text": text,
        "annotation_id": annotation_id,
        "source": "native",
        "timestamp": "2026-10-09T00:00:00",
    }


def delete_event(annotation_id: str = "ann1") -> dict[str, object]:
    return {
        "type": "annotation_delete",
        "annotation_id": annotation_id,
        "operation_id": f"op-{annotation_id}",
        "text": "",
        "source": "native",
        "timestamp": "2026-10-09T00:00:01",
    }


def make_session(tmp_path: Path) -> Path:
    directory = tmp_path / "session"
    directory.mkdir()
    (directory / "transcript.jsonl").touch()
    return directory


def append_event(directory: Path, event: dict[str, object]) -> None:
    with open(directory / "transcript.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def wait_for(predicate, timeout: float = 6.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.005)


class Signals:
    """Recording signal_fn: never touches a real process."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, int]] = []
        self._lock = threading.Lock()

    def __call__(self, pid: int, sig: int) -> None:
        with self._lock:
            self.calls.append((pid, sig))

    def count(self, call: tuple[int, int]) -> int:
        with self._lock:
            return self.calls.count(call)


class FakeChild:
    """Scripted generation child; records prompts and peak concurrency."""

    def __init__(self, responses=None, gate: threading.Event | None = None) -> None:
        self.pid = 43210
        self.responses = list(responses or [])
        self.gate = gate
        self.prompts: list[tuple[str, str]] = []
        self.closed = False
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def generate(
        self, system_prompt: str, user_content: str, *, timeout: float | None = None
    ) -> str:
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            self.prompts.append((system_prompt, user_content))
            if self.gate is not None:
                assert self.gate.wait(5), "generation gate never released"
            if self.closed:
                raise EOFError("child killed")
            response = (
                self.responses.pop(0)
                if self.responses
                else json.dumps(batch("running"))
            )
            if isinstance(response, BaseException):
                raise response
            return response
        finally:
            with self._lock:
                self.active -= 1

    def close(self) -> None:
        self.closed = True
        if self.gate is not None:
            self.gate.set()


class FakeDetector:
    def __init__(self) -> None:
        self.is_busy = False

    def busy(self) -> bool:
        return self.is_busy


class FakeTranscriber:
    def __init__(self) -> None:
        self.pending = 0

    def pending_batches(self) -> int:
        return self.pending


class GatedEmbedder:
    """Embedding backend that blocks until the test releases it."""

    def __init__(self, gate: threading.Event) -> None:
        self.gate = gate

    def embed(self, pcm, sample_rate):
        assert self.gate.wait(5), "embedding gate never released"
        return np.ones(256)

    def close(self) -> None:
        pass


def scheduler_for(
    child: FakeChild,
    signals: Signals | None = None,
    detector=None,
    transcriber=None,
    **kwargs,
) -> tuple[LiveSummaryScheduler, Signals]:
    signals = signals or Signals()
    kwargs.setdefault("poll_interval", 0.01)
    kwargs.setdefault("refresh_interval", 5.0)
    scheduler = LiveSummaryScheduler(
        gguf_path=Path("model.gguf"),
        detector=detector if detector is not None else FakeDetector(),
        transcriber=transcriber if transcriber is not None else FakeTranscriber(),
        spawn_fn=lambda _path: child,
        signal_fn=signals,
        **kwargs,
    )
    return scheduler, signals


def start(scheduler: LiveSummaryScheduler, directory: Path, events: list):
    def content_event(payload):
        # Existing content assertions ignore transition-only activity snapshots.
        if payload["revision"] > (events[-1]["revision"] if events else 0):
            events.append(payload)

    scheduler.begin(directory, content_event)


def sidecar(directory: Path) -> dict:
    return json.loads((directory / "live_summary.json").read_text(encoding="utf-8"))


def pass_a_prompts(child: FakeChild) -> list[str]:
    return [
        text
        for system, text in child.prompts
        if system in (PASS_A_SYSTEM, PASS_A_SYSTEM_UNATTRIBUTED)
    ]


def rewrite_prompts(child: FakeChild) -> list[str]:
    return [
        text for system, text in child.prompts if "Return the full JSON summary" in text
    ]


def pass_b_prompts(child: FakeChild) -> list[str]:
    return [text for system, text in child.prompts if system == PASS_B_SYSTEM]


def parse_sections_contract() -> None:
    valid = json.dumps(sections("ok"))
    assert parse_sections(valid) == sections("ok")
    assert parse_sections("") is None
    assert parse_sections("no json here") is None
    assert parse_sections('{"overview": 3}') is None
    assert parse_sections('{"overview": "x", "key_points": [1]}') is None


# ---------------------------------------------------------------------------
# Triggers
# ---------------------------------------------------------------------------


def test_constants_match_owner_contract() -> None:
    assert REFRESH_INTERVAL_SECONDS == 30.0
    assert WORD_TRIGGER == 75
    assert SUSPEND_ABANDON_SECONDS == 60.0


def test_refresh_after_word_threshold(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    summary = json.dumps(batch("first"))
    child = FakeChild([summary, summary])
    scheduler, _ = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, transcript_event(words(75)))
        wait_for(lambda: events)
        assert events[0]["status"] == "ok"
        assert events[0]["revision"] == 1
        assert sidecar(directory)["sections"]["overview"] == "first"
    finally:
        scheduler.end()


def test_refresh_after_interval_with_new_words(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    summary = json.dumps(batch("interval"))
    child = FakeChild([summary, summary])
    scheduler, _ = scheduler_for(child, refresh_interval=0.15)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, transcript_event(words(5)))
        assert not events  # below the word trigger
        wait_for(lambda: events)
        assert sidecar(directory)["sections"]["overview"] == "interval"
    finally:
        scheduler.end()


def test_annotation_change_triggers_immediate_pass_b(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    child = FakeChild()
    scheduler, _ = scheduler_for(child, refresh_interval=30.0)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, transcript_event(words(75)))
        wait_for(lambda: events)
        append_event(directory, note_event("SECRET_TASK_BODY"))
        started = time.monotonic()
        wait_for(lambda: len(events) == 2)
        assert time.monotonic() - started < 5.0
        assert pass_b_prompts(child)  # annotation-only runs pass B alone
        assert "SECRET_TASK_BODY" in pass_b_prompts(child)[-1]
        assert len(pass_a_prompts(child)) == 1
    finally:
        scheduler.end()


# ---------------------------------------------------------------------------
# Admission / yield
# ---------------------------------------------------------------------------


def test_child_sigstopped_for_pending_stt(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    gate = threading.Event()
    child = FakeChild(gate=gate)
    transcriber = FakeTranscriber()
    scheduler, signals = scheduler_for(child, transcriber=transcriber)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, transcript_event(words(75)))
        wait_for(lambda: child.prompts)  # refresh in flight, child blocked
        transcriber.pending = 1
        wait_for(lambda: signals.count((child.pid, signal.SIGSTOP)) == 1)
        transcriber.pending = 0
        wait_for(lambda: signals.count((child.pid, signal.SIGCONT)) == 1)
        gate.set()
        wait_for(lambda: events)
    finally:
        scheduler.end()


def test_child_sigstopped_for_detector_job_in_flight(tmp_path: Path) -> None:
    detector_dir = tmp_path / "detector"
    detector_dir.mkdir()
    embed_gate = threading.Event()
    detector = LiveSpeakerDetector(
        embedder_factory=lambda: GatedEmbedder(embed_gate),
        library_loader=lambda: None,
    )
    detector.begin(detector_dir)
    generation_gate = threading.Event()
    child = FakeChild(gate=generation_gate)
    scheduler, signals = scheduler_for(child, detector=detector)
    directory = make_session(tmp_path)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, transcript_event(words(75)))
        wait_for(lambda: child.prompts)  # generation already in flight
        assert detector.submit("line_0", "mic", tone(2), RATE)
        wait_for(lambda: detector.busy() and detector._session.jobs.empty())
        wait_for(lambda: signals.count((child.pid, signal.SIGSTOP)) == 1)
        embed_gate.set()
        wait_for(lambda: not detector.busy())
        wait_for(lambda: signals.count((child.pid, signal.SIGCONT)) == 1)
        generation_gate.set()
        wait_for(lambda: events)
    finally:
        generation_gate.set()
        detector.end()
        scheduler.end()


def test_detector_busy_with_empty_queue_and_job_in_flight(tmp_path: Path) -> None:
    directory = tmp_path / "detector"
    directory.mkdir()
    gate = threading.Event()
    detector = LiveSpeakerDetector(
        embedder_factory=lambda: GatedEmbedder(gate), library_loader=lambda: None
    )
    detector.begin(directory)
    try:
        assert detector.submit("line_0", "mic", tone(2), RATE)
        wait_for(lambda: detector.busy() and detector._session.jobs.empty())
        gate.set()
        wait_for(lambda: not detector.busy())
    finally:
        detector.end()


def test_refresh_abandoned_after_suspend_limit(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    gate = threading.Event()
    child = FakeChild(gate=gate)
    fresh = FakeChild()
    fresh.pid = child.pid + 1
    spawned = [child, fresh]
    transcriber = FakeTranscriber()
    signals = Signals()
    scheduler = LiveSummaryScheduler(
        gguf_path=Path("model.gguf"),
        detector=FakeDetector(),
        transcriber=transcriber,
        spawn_fn=lambda _path: spawned.pop(0),
        signal_fn=signals,
        poll_interval=0.01,
        refresh_interval=5.0,
        suspend_limit=0.1,
    )
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, transcript_event(words(75)))
        wait_for(lambda: child.prompts)
        transcriber.pending = 1
        wait_for(lambda: scheduler.abandoned == 1)
        # The abandoned child is killed, never resumed while STT is busy.
        wait_for(lambda: signals.count((child.pid, signal.SIGKILL)) == 1)
        assert signals.count((child.pid, signal.SIGCONT)) == 0
        assert child.closed
        transcriber.pending = 0
        wait_for(lambda: events)  # a fresh child serves the next refresh
        assert len(events) == 1
        assert scheduler.revision == 1
        assert len(fresh.prompts) == 1  # pass A only: no annotations, no pass B
    finally:
        scheduler.end()


def test_single_generation_in_flight_under_bursty_triggers(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    gate = threading.Event()
    child = FakeChild(gate=gate)
    scheduler, _ = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, transcript_event(words(75)))
        wait_for(lambda: child.prompts)
        assert len(child.prompts) == 1  # one generation in flight
        for _ in range(3):
            append_event(directory, transcript_event(words(75)))
            append_event(
                directory, note_event("burst", annotation_id=f"a{len(events)}")
            )
        time.sleep(0.1)
        assert len(child.prompts) == 1  # still exactly one in flight
        gate.set()
        wait_for(lambda: events)
        wait_for(lambda: scheduler.revision >= 1)
        time.sleep(0.1)
        assert child.max_active == 1
        assert scheduler.revision <= 2  # bursty triggers coalesce to one follow-up
    finally:
        scheduler.end()


# ---------------------------------------------------------------------------
# Output contract and sidecar
# ---------------------------------------------------------------------------


def test_invalid_output_keeps_stored_sections(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    child = FakeChild(
        [
            json.dumps(batch("PASS_A_ONE")),
            "not json at all",
        ]
    )
    scheduler, _ = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, transcript_event(words(75)))
        wait_for(lambda: events)
        assert events[0]["status"] == "ok"
        assert events[0]["sections"]["overview"] == "PASS_A_ONE"
        append_event(directory, transcript_event(words(75)))
        wait_for(lambda: len(events) == 2)
        assert events[1]["status"] == "invalid_output"
        assert events[1]["sections"]["overview"] == "PASS_A_ONE"
        document = sidecar(directory)
        assert document["status"] == "invalid_output"
        assert document["stored_state"]["overview"] == "PASS_A_ONE"
    finally:
        scheduler.end()


def test_sidecar_written_atomically(tmp_path: Path, monkeypatch) -> None:
    directory = make_session(tmp_path)
    child = FakeChild()
    scheduler, _ = scheduler_for(child)
    events: list = []
    calls: list[tuple[Path, Path]] = []
    original = os.replace

    def spy_replace(source, destination):
        calls.append((Path(source), Path(destination)))
        return original(source, destination)

    monkeypatch.setattr(os, "replace", spy_replace)
    start(scheduler, directory, events)
    try:
        append_event(directory, transcript_event(words(75)))
        wait_for(lambda: events)
        assert calls
        source, destination = next(
            (a, b) for a, b in calls if b.name == "live_summary.json"
        )
        assert source.parent == directory
        assert destination == directory / "live_summary.json"
        assert not list(directory.glob(".live_summary-*"))
        document = sidecar(directory)
        assert set(document) == {
            "schema",
            "revision",
            "updated_at",
            "status",
            "sections",
            "stored_state",
            "activity",
            "warnings",
            "summary_gaps",
            "annotation_status",
            "seed_sections",
        }
    finally:
        scheduler.end()


def test_parse_sections_strict_contract() -> None:
    parse_sections_contract()


# ---------------------------------------------------------------------------
# Speaker names and pass A staleness
# ---------------------------------------------------------------------------


def test_label_op_rebases_existing_summary_attribution(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    overview = "Talked with the speaker about the plan"
    child = FakeChild(
        [
            json.dumps(batch(overview)),
            json.dumps(
                {
                    "overview": "Talked with the speaker about the plan",
                    "overview_speaker_ids": ["ls:mic"],
                    "rewrites": [],
                }
            ),
        ]
    )
    scheduler, _ = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, transcript_event(words(75)))
        wait_for(lambda: events)
        assert events[0]["sections"]["overview"] == overview
        model_calls = len(child.prompts)
        append_op(directory, {"op": "label", "speaker_id": "ls:mic", "name": "Alice"})
        wait_for(
            lambda: (
                len(child.prompts) >= model_calls + 1
                and events[-1]["sections"]["overview"].startswith("Alice:")
            )
        )
        assert len(child.prompts) == model_calls + 1  # rebase existing attribution
        assert events[-1]["sections"]["overview"] == (
            "Alice: Talked with the speaker about the plan"
        )
        document = sidecar(directory)
        assert document["stored_state"]["overview"] == (
            "[S:ls:mic]: Talked with the speaker about the plan"
        )
    finally:
        scheduler.end()


def test_assign_preserves_history_and_sticky_warning(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    append_event(directory, transcript_event("alpha bravo charlie"))
    child = FakeChild()
    scheduler, _ = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, transcript_event(words(75)))
        wait_for(lambda: events)
        prior = sidecar(directory)["stored_state"]
        append_op(
            directory,
            {
                "op": "assign",
                "entry_id": "line_0",
                "scope": "turn",
            },
            create_new=True,
        )
        wait_for(lambda: scheduler._seen_ops == 1)
        assert sidecar(directory)["stored_state"] == prior
        append_event(directory, transcript_event(words(75), source="sys"))
        wait_for(lambda: len(pass_a_prompts(child)) == 2)
        wait_for(lambda: not scheduler._in_flight)
        assert rewrite_prompts(child) == []
        assert "alpha bravo" not in pass_a_prompts(child)[-1]
        assert "attribution_may_lag" in sidecar(directory)["warnings"]
        assert sidecar(directory)["stored_state"] == prior
    finally:
        scheduler.end()


def test_deleting_last_annotation_displays_stored_without_model_call(
    tmp_path: Path,
) -> None:
    directory = make_session(tmp_path)
    append_event(directory, note_event("TASK_DELETE_ME"))
    child = FakeChild(
        [json.dumps(batch("TRANSCRIPT_ONLY")), json.dumps(sections("WITH_TASK"))]
    )
    scheduler, _ = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    try:
        append_event(directory, transcript_event(words(75)))
        wait_for(lambda: events)
        assert events[0]["sections"]["overview"] == "TRANSCRIPT_ONLY WITH_TASK"
        model_calls = len(child.prompts)
        append_event(directory, delete_event())
        wait_for(lambda: len(events) == 2)
        assert len(child.prompts) == model_calls
        assert events[1]["status"] == "ok"
        assert events[1]["sections"]["overview"] == "TRANSCRIPT_ONLY"
        assert "TASK_DELETE_ME" not in json.dumps(events[1]["sections"])
        assert "TASK_DELETE_ME" not in json.dumps(sidecar(directory)["stored_state"])
    finally:
        scheduler.end()


# ---------------------------------------------------------------------------
# Bridge command, transcriber counter, and teardown
# ---------------------------------------------------------------------------


class _FakeCapture:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.session_started_at = 1000.0

    def stop(self) -> str:
        return "closed"


def test_live_summary_snapshot_reemits_sidecar(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    document = {
        "revision": 4,
        "updated_at": 123.0,
        "status": "ok",
        "sections": sections("hello"),
        "stored_state": sections("hello"),
    }
    (directory / "live_summary.json").write_text(json.dumps(document), encoding="utf-8")
    coordinator = RuntimeCoordinator(
        capture=_FakeCapture(str(directory)), recordings_root=tmp_path
    )
    try:
        coordinator.drain_events()
        command = RuntimeCommand(
            name=CommandName.LIVE_SUMMARY_SNAPSHOT, request_id="req"
        )
        response = coordinator.dispatch(command)
        assert response.ok is True
        assert response.payload == {"ok": True, "revision": 4}
        emitted = [
            event
            for event in coordinator.drain_events()
            if event.name is EventName.LIVE_SUMMARY
        ]
        assert len(emitted) == 1
        assert emitted[0].payload["sections"]["overview"] == "hello"
        assert emitted[0].payload["session_id"] == str(directory)
        other = tmp_path / "other"
        other.mkdir()
        (other / "live_summary.json").write_text(json.dumps(document), encoding="utf-8")
        foreign = coordinator.dispatch(
            RuntimeCommand(
                name=CommandName.LIVE_SUMMARY_SNAPSHOT,
                request_id="req-foreign",
                payload={"session_id": str(other)},
            )
        )
        assert foreign.ok is False
        (directory / "live_summary.json").unlink()
        response = coordinator.dispatch(command)
        assert response.payload == {"ok": True, "revision": 0}
        assert [
            event
            for event in coordinator.drain_events()
            if event.name is EventName.LIVE_SUMMARY
        ] == []
    finally:
        coordinator.shutdown()


def test_live_summary_snapshot_strips_envelope_protocol() -> None:
    command = RuntimeCommand.from_message(
        {
            "command": "live_summary_snapshot",
            "protocol": "scarecrow.mac.document",
            "payload": {"session_id": "somewhere"},
        }
    )
    assert command.payload == {"session_id": "somewhere"}


def test_transcriber_pending_batches_counts_in_flight(monkeypatch) -> None:
    gate = threading.Event()
    transcriber = Transcriber()

    def blocked(audio):
        assert gate.wait(5), "transcription gate never released"
        return "text"

    monkeypatch.setattr(transcriber, "_transcribe_parakeet", blocked)
    thread = threading.Thread(
        target=lambda: transcriber.transcribe_batch(
            np.zeros(RATE, dtype=np.float32), batch_elapsed=30
        )
    )
    thread.start()
    try:
        wait_for(lambda: transcriber.pending_batches() == 1)
    finally:
        gate.set()
        thread.join(5)
    assert transcriber.pending_batches() == 0


def test_end_kills_child_and_never_writes_summary_md(tmp_path: Path) -> None:
    directory = make_session(tmp_path)
    child = FakeChild()
    scheduler, signals = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    append_event(directory, transcript_event(words(75)))
    wait_for(lambda: events)
    scheduler.end()
    assert signals.count((child.pid, signal.SIGKILL)) == 1
    assert child.closed is True
    assert not (directory / "summary.md").exists()
    published = len(events)
    scheduler.end()
    assert len(events) == published

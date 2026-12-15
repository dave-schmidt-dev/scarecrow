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
import pytest

from scarecrow.live_speaker_detection import LiveSpeakerDetector
from scarecrow.live_speaker_labels import append_op
from scarecrow.live_summary import (
    REFRESH_INTERVAL_SECONDS,
    SUSPEND_ABANDON_SECONDS,
    WORD_TRIGGER,
    LiveSummaryScheduler,
    parse_sections,
)
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import CommandName, EventName, RuntimeCommand
from scarecrow.transcriber import Transcriber
from tests._live_summary_scheduler_rig import (
    RATE,
    FakeChild,
    FakeDetector,
    FakeTranscriber,
    GatedEmbedder,
    Signals,
    append_event,
    batch,
    delete_event,
    make_session,
    manual_scheduler,
    note_event,
    paired_policy_receipt,
    pass_a_prompts,
    pass_b_prompts,
    rewrite_prompts,
    scheduler_for,
    sections,
    sidecar,
    start,
    tone,
    transcript_event,
    wait_for,
    words,
)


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
        assert not list(directory.glob(".*.tmp"))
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
        assert sidecar(directory)["stored_state"]["overview"] == overview
        prior_revision = events[-1]["revision"]
        attributed_overview = f"[S:ls:mic]: {overview}"
        model_calls = len(child.prompts)
        append_op(directory, {"op": "label", "speaker_id": "ls:mic", "name": "Alice"})
        wait_for(
            lambda: (
                len(child.prompts) >= model_calls + 1
                and events[-1]["revision"] > prior_revision
                and sidecar(directory)["stored_state"]["overview"]
                == attributed_overview
            )
        )
        assert len(child.prompts) == model_calls + 1  # rebase existing attribution
        assert events[-1]["sections"]["overview"] == overview
        names, canonical = scheduler._name_index()
        assert names["ls:mic"] == "Alice" and canonical("ls:mic") == "ls:mic"
        assert scheduler._stored_state["overview"] == attributed_overview
        document = sidecar(directory)
        assert document["stored_state"]["overview"] == attributed_overview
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

    entered = threading.Event()

    def blocked(audio, **_kwargs):
        entered.set()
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
        assert entered.wait(5), "the stub was never reached"
        assert transcriber.pending_batches() == 1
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


@pytest.mark.parametrize("busy_source", ["stt", "detector"])
def test_scheduling_seam_keeps_pending_work_singleflight_and_stop_fence(
    tmp_path, monkeypatch, busy_source
):
    rig = manual_scheduler(tmp_path, monkeypatch)
    scheduler = rig.scheduler
    append_event(rig.directory, transcript_event(words(100)))
    append_event(rig.directory, note_event("first task"))
    scheduler._read_transcript()
    if busy_source == "stt":
        rig.transcriber.pending = 1
    else:
        rig.detector.is_busy = True
    scheduler._maybe_start_refresh()
    assert not rig.workers and scheduler._annotation_dirty
    assert len(scheduler._pending_lines) == 1
    rig.transcriber.pending, rig.detector.is_busy = 0, False
    scheduler._maybe_start_refresh()
    assert len(rig.workers) == 1 and scheduler._in_flight
    append_event(rig.directory, transcript_event(words(100)))
    append_event(rig.directory, note_event("second task", "ann2"))
    scheduler._read_transcript()
    pending = list(scheduler._pending_lines)
    notes = list(scheduler._annotation_events)
    scheduler._maybe_start_refresh()
    assert len(rig.workers) == 1
    scheduler.end()
    rig.workers[0].run()  # late worker from the stopped generation
    assert scheduler._pending_lines == pending and scheduler._annotation_events == notes
    assert scheduler.revision == 0 and not rig.child.prompts
    assert not (rig.directory / "live_summary.json").exists()


def test_scheduling_seam_suspension_resume_and_expiry_preserve_content(
    tmp_path, monkeypatch
):
    rig = manual_scheduler(tmp_path, monkeypatch)
    scheduler = rig.scheduler
    append_event(rig.directory, transcript_event(words(100)))
    append_event(rig.directory, note_event("pending task"))
    scheduler._read_transcript()
    pending, notes = list(scheduler._pending_lines), list(scheduler._annotation_events)
    scheduler._child, scheduler._in_flight = rig.child, True
    generation = scheduler._generation
    rig.transcriber.pending = 1
    scheduler._poll_admission()
    assert (
        scheduler._child_stopped
        and rig.signals.count((rig.child.pid, signal.SIGSTOP)) == 1
    )
    rig.clock.advance(10)
    rig.transcriber.pending = 0
    scheduler._poll_admission()
    assert not scheduler._child_stopped and scheduler._suspended_total == 10
    rig.transcriber.pending = 1
    scheduler._poll_admission()
    rig.clock.advance(SUSPEND_ABANDON_SECONDS + 1)
    scheduler._poll_admission()
    assert scheduler.abandoned == 1 and rig.child.closed
    scheduler._execute_refresh(generation)
    assert scheduler._pending_lines == pending and scheduler._annotation_events == notes
    assert (
        scheduler.revision == 0 and not (rig.directory / "live_summary.json").exists()
    )
    scheduler.end()


@pytest.mark.parametrize("damage", ["missing", "unfinished", "identity", "unavailable"])
def test_policy_selection_requires_finished_measured_baseline(damage):
    from benchmarks.gpu_efficiency import select_schedule_policy

    baseline = paired_policy_receipt(100)
    if damage == "missing":
        baseline = None
    elif damage == "unfinished":
        baseline["trials"][0]["execution_status"] = "INCOMPLETE"
    elif damage == "identity":
        baseline["trials"][0].pop("runtime_identity_hash")
    else:
        baseline["trials"][0]["device_samples"] = []
    candidate = {
        "policy": dict(duty_factor=3, refresh_interval_seconds=30, word_trigger=75),
        "receipt": paired_policy_receipt(),
    }
    result = select_schedule_policy(baseline, [candidate])
    assert result["selected_policy"] == "BASELINE" and not result["applied"]


@pytest.mark.parametrize(
    "damage",
    [
        "work",
        "coverage",
        "model",
        "config",
        "loss",
        "stt",
        "age",
        "unavailable",
        "unfinished",
        "one_pair",
        "five_percent",
        "runtime",
        "multiple_settings",
        "unknown_policy",
    ],
)
def test_policy_selection_rejects_incomparable_or_no_gain_receipts(damage):
    from benchmarks.gpu_efficiency import select_schedule_policy

    receipt = paired_policy_receipt()
    policy = dict(duty_factor=3, refresh_interval_seconds=30, word_trigger=75)
    trial = receipt["trials"][1]
    field = {
        "work": "completed_work",
        "coverage": "summary_coverage_hash",
        "model": "model_hash",
        "config": "config_hash",
    }.get(damage)
    if field:
        trial[field] = 9 if damage == "work" else "f" * 64
    elif damage == "loss":
        trial["lost_work"] = 1
    elif damage in {"stt", "age"}:
        trial[
            "stt_lag_p95_seconds" if damage == "stt" else "summary_age_p95_seconds"
        ] *= 1.051
    elif damage == "unavailable":
        trial["device_samples"] = []
    elif damage == "unfinished":
        trial["execution_status"] = "INCOMPLETE"
    elif damage in {"one_pair", "five_percent"}:
        for sample in trial["device_samples"]:
            sample["power_mw"] = 100 if damage == "one_pair" else 95
    elif damage == "runtime":
        trial["runtime_identity_hash"] = "f" * 64
    elif damage == "multiple_settings":
        policy["word_trigger"] = 100
    else:
        policy["model"] = "rejected"
    result = select_schedule_policy(
        paired_policy_receipt(100), [{"policy": policy, "receipt": receipt}]
    )
    assert result["selected_policy"] == "BASELINE" and not result["applied"]


@pytest.mark.parametrize(
    "reverse,tie", [(False, False), (True, False), (False, True), (True, True)]
)
def test_policy_selection_is_lowest_cost_deterministic_and_never_applies(reverse, tie):
    from benchmarks.gpu_efficiency import select_schedule_policy
    from scarecrow.live_summary import DUTY_FACTOR

    baseline = paired_policy_receipt(100)
    duty = dict(duty_factor=3, refresh_interval_seconds=30, word_trigger=75)
    cadence = dict(duty_factor=2, refresh_interval_seconds=45, word_trigger=75)
    candidates = [
        {"policy": duty, "receipt": paired_policy_receipt(80 if tie else 85)},
        {"policy": cadence, "receipt": paired_policy_receipt(80)},
    ]
    if reverse:
        candidates.reverse()
    result = select_schedule_policy(baseline, candidates)
    assert result["selected_policy"] == "CANDIDATE" and result["policy"] == cadence
    assert result["eligible_candidate_count"] == 2 and not result["applied"]
    assert (DUTY_FACTOR, REFRESH_INTERVAL_SECONDS, WORD_TRIGGER) == (2.0, 30.0, 75)

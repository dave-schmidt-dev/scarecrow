"""Synthetic archive-owner lifecycle for explicit summary regeneration."""

import json
import threading
import time
from dataclasses import replace
from pathlib import Path

from scarecrow.capture_executor.core import HeadlessCaptureExecutor
from scarecrow.native_runtime import RuntimeCoordinator, summary_regeneration
from scarecrow.native_runtime.primitives import NullCaptureOwner
from scarecrow.native_runtime.summary_regeneration import _summary_job
from scarecrow.prior_context.block import FENCE_CLOSE, FENCE_OPEN, HEADER
from scarecrow.prior_context.identity import recording_key
from scarecrow.prior_context.store import CONFIRMED, Link, record_decision
from scarecrow.runtime_protocol import CommandName, RuntimeCommand, RuntimeErrorCode
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.live_draft import load_live_draft
from scarecrow.summarizer.targeted_edits import publish_human_revision
from tests._prior_context_support import make_recording
from tests.test_summary_requests import ExistingOwner, FakeCompletion, synthetic


class Capture(NullCaptureOwner):
    begin_archive_model_job = HeadlessCaptureExecutor.begin_archive_model_job
    drain_archive_model_job = HeadlessCaptureExecutor.drain_archive_model_job
    release_archive_resident_model = (
        HeadlessCaptureExecutor.release_archive_resident_model
    )

    def __init__(self):
        super().__init__()
        self._lock = threading.RLock()
        self._recording = False
        self._post_processing_pending = False
        self._pipeline_thread = None
        self.live_summary_scheduler = None


class Child:
    def __init__(self, output=None, hold=None, failure=None):
        self.output = output or (
            "## Summary\n\nSynthetic regenerated summary.\n\n"
            "## Key Points\n\n- Synthetic fixture."
        )
        self.hold = hold
        self.failure = failure
        self.entered = threading.Event()
        self.closed = False

    def generate(self, _system, _user, **_kwargs):
        self.entered.set()
        if self.hold:
            self.hold.wait(3)
        if self.closed:
            raise InterruptedError("cancelled")
        if self.failure:
            raise self.failure
        return self.output

    def terminate_and_reap(self, _timeout):
        self.closed = True
        if self.hold:
            self.hold.set()
        return True


def fixture(tmp_path):
    store, session, job = synthetic(tmp_path)
    transcript = session / "transcript.jsonl"
    start = {"type": "session_start", "timestamp": "2026-10-20T16:00:00Z"}
    transcript.write_text(json.dumps(start) + "\n" + transcript.read_text())
    receipt = replace(job.selection.receipt, runtime="llama-cpp-python")
    runtime = RuntimeCoordinator(
        capture=Capture(),
        recordings_root=tmp_path,
        component_processing_owner=ExistingOwner(FakeCompletion()),
    )
    runtime._component_selection = replace(job.selection, receipt=receipt)
    return runtime, session, store


def capture_passive_admission(runtime, monkeypatch):
    """Capture the frozen admission without starting an inference job."""
    captured = []
    persist = summary_regeneration.persist_admission

    def capture(store, admission):
        captured.append(admission)
        return persist(store, admission)

    monkeypatch.setattr(summary_regeneration, "persist_admission", capture)
    runtime.start_archive_job = lambda intent: runtime.archive_job_status(intent)
    return captured


def request(runtime, session, *, intent="regen", trigger="explicit", digest=None):
    snapshot = runtime.document_store.snapshot_for_job(
        session.name, runtime.document_store.load_document(session.name).revision
    )
    return runtime.dispatch(
        RuntimeCommand(
            CommandName.RECORDING_SUMMARY_REGENERATE,
            "regen-request",
            payload={
                "recording_id": session.name,
                "expected_revision": snapshot.to_dict()["revision"],
                "expected_input_digest": digest or snapshot.input_digest,
                "intent_id": intent,
                "trigger": trigger,
                "context_budget": 16384,
            },
        )
    )


def finished(runtime, intent="regen"):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = runtime.archive_job_status(intent)
        with runtime._archive_jobs_lock:
            reaped = runtime._archive_jobs[intent]["reaped"]
        if status["state"] not in {"running", "admitted", "deferred"} and reaped:
            return status
        time.sleep(0.01)
    raise AssertionError("summary regeneration owner did not finish and reap")


def test_sealed_trigger_preserves_legacy_unknown_summary(tmp_path):
    runtime, session, _store = fixture(tmp_path)
    try:
        response = request(runtime, session, trigger="sealed_transcript")
        assert response.ok
        assert response.payload["state"] == "preserved"
        assert response.payload["error"] == "selected_summary_preserved"
        assert runtime._archive_jobs == {}
        assert not (session / "summary_versions").exists()
    finally:
        runtime.shutdown()


def test_sealed_trigger_preserves_selected_human_summary(tmp_path):
    runtime, session, store = fixture(tmp_path)
    from scarecrow.summarizer.targeted_edits import publish_human_revision

    human = publish_human_revision(
        store,
        session.name,
        session / "summary.md",
        "Human-maintained summary.",
        expected_revision=0,
        admission_id="human-summary",
        select=True,
    )
    assert human.selection == "selected"
    try:
        response = request(runtime, session, trigger="sealed_transcript")
        assert response.ok
        assert response.payload["state"] == "preserved"
        assert runtime._archive_jobs == {}
        assert (
            runtime.document_store.load_document(session.name).summary_selection[
                "version_id"
            ]
            == "human-summary"
        )
    finally:
        runtime.shutdown()


def test_passive_admission_coalesces_same_recording_input(tmp_path):
    runtime, session, _store = fixture(tmp_path)
    calls = []
    original = runtime.start_archive_job

    def deferred(intent_id):
        calls.append(intent_id)
        return runtime.archive_job_status(intent_id)

    runtime.start_archive_job = deferred
    try:
        first = request(runtime, session, intent="first")
        assert first.ok and first.payload["state"] == "admitted"
        same = request(runtime, session, intent="first")
        other = request(runtime, session, intent="other")
        assert same.ok and same.payload["intent_id"] == "first"
        assert other.ok and other.payload["intent_id"] == "first"
        assert calls == ["first", "first"]
        assert runtime.component_processing_owner.jobs == []
        assert runtime.component_processing_owner.llm.calls == []
        assert not (session / "summary_versions").exists()
    finally:
        runtime.start_archive_job = original
        runtime.shutdown()


def test_lost_coalesced_submit_replays_its_cancelled_owner(tmp_path, monkeypatch):
    runtime, session, _store = fixture(tmp_path)
    capture_passive_admission(runtime, monkeypatch)
    try:
        first = request(runtime, session, intent="first")
        coalesced = request(runtime, session, intent="lost-reply")
        assert first.ok and first.payload["intent_id"] == "first"
        assert coalesced.ok and coalesced.payload["intent_id"] == "first"
        assert len(runtime._archive_jobs) == 1

        assert runtime.cancel_archive_job("first")["state"] == "cancelled"
        replay = request(runtime, session, intent="lost-reply")
        assert replay.ok
        assert replay.payload["intent_id"] == "first"
        assert replay.payload["state"] == "cancelled"
        assert len(runtime._archive_jobs) == 1

        collision = request(runtime, session, intent="lost-reply", digest="d" * 64)
        assert not collision.ok
        assert len(runtime._archive_jobs) == 1

        fresh = request(runtime, session, intent="fresh")
        assert fresh.ok
        assert fresh.payload["intent_id"] == "fresh"
        assert len(runtime._archive_jobs) == 2
    finally:
        runtime.shutdown()


def test_regeneration_selects_only_after_successful_generation(tmp_path):
    runtime, session, _store = fixture(tmp_path)
    (session / "summary.md").unlink()
    child = Child()
    runtime._archive_model_child_factory = lambda *_args: child
    try:
        response = request(runtime, session)
        assert response.ok, response
        status = finished(runtime)
        assert status["state"] == "completed"
        document = runtime.document_store.load_document(session.name)
        assert document.summary_selection["version_id"] == "regen"
        result = json.loads(Path(status["result_path"]).read_text())
        assert result["kind"] == "summary_regeneration"
        assert result["summary"]["version_id"] == "regen"
        assert child.closed
    finally:
        runtime.shutdown()


def test_cancel_reaps_child_and_does_not_select_generated_version(tmp_path):
    runtime, session, _store = fixture(tmp_path)
    (session / "summary.md").unlink()
    hold = threading.Event()
    child = Child(hold=hold)
    runtime._archive_model_child_factory = lambda *_args: child
    try:
        assert request(runtime, session).ok
        assert child.entered.wait(2)
        assert runtime.cancel_archive_job("regen")["state"] == "cancelled"
        assert finished(runtime)["state"] == "cancelled"
        assert (
            runtime.document_store.load_document(session.name).summary_selection == {}
        )
        assert child.closed
    finally:
        hold.set()
        runtime.shutdown()


def test_cancelled_deferred_summary_rejects_late_start_without_adopting_permit(
    tmp_path,
):
    runtime, session, _store = fixture(tmp_path)
    begin_calls = []
    child_calls = []
    original_begin = runtime.capture.begin_archive_model_job
    original_lane = runtime._archive_lane_available
    original_factory = runtime._archive_model_child_factory
    runtime.capture.begin_archive_model_job = lambda callback: (
        begin_calls.append(callback) or True
    )
    runtime._archive_lane_available = lambda: False
    runtime._archive_model_child_factory = lambda *_args: child_calls.append(True)
    try:
        admitted = request(runtime, session)
        assert admitted.ok and admitted.payload["state"] == "deferred"
        assert runtime.cancel_archive_job("regen")["state"] == "cancelled"
        with runtime._archive_jobs_lock:
            assert runtime._archive_jobs["regen"].get("permit") is None

        runtime._archive_lane_available = lambda: True
        late = runtime.start_archive_job("regen")

        assert late["state"] == "cancelled"
        assert begin_calls == []
        assert child_calls == []
        assert (
            runtime.document_store.load_document(session.name).summary_selection == {}
        )
        with runtime._archive_jobs_lock:
            assert runtime._archive_jobs["regen"].get("permit") is None
    finally:
        runtime.capture.begin_archive_model_job = original_begin
        runtime._archive_lane_available = original_lane
        runtime._archive_model_child_factory = original_factory
        runtime.shutdown()


def test_source_change_during_generation_blocks_summary_selection(tmp_path):
    runtime, session, _store = fixture(tmp_path)
    (session / "summary.md").unlink()
    hold = threading.Event()
    child = Child(hold=hold)
    runtime._archive_model_child_factory = lambda *_args: child
    try:
        assert request(runtime, session).ok
        assert child.entered.wait(2)
        with (session / "transcript.jsonl").open("a") as stream:
            stream.write(json.dumps({"type": "note", "text": "changed"}) + "\n")
        hold.set()
        assert finished(runtime)["state"] == "failed"
        assert (
            runtime.document_store.load_document(session.name).summary_selection == {}
        )
        assert not (session / "archive_jobs/regen/result.json").exists()
    finally:
        hold.set()
        runtime.shutdown()


def test_human_summary_selected_during_generation_is_not_overwritten(tmp_path):
    runtime, session, store = fixture(tmp_path)
    hold = threading.Event()
    child = Child(hold=hold)
    runtime._archive_model_child_factory = lambda *_args: child
    try:
        assert request(runtime, session).ok
        assert child.entered.wait(2)
        from scarecrow.summarizer.targeted_edits import publish_human_revision

        human = publish_human_revision(
            store,
            session.name,
            session / "summary.md",
            "Human-selected summary.",
            expected_revision=0,
            admission_id="human-during-regeneration",
            select=True,
        )
        assert human.selection == "selected"
        hold.set()
        assert finished(runtime)["state"] == "failed"
        assert (
            runtime.document_store.load_document(session.name).summary_selection[
                "version_id"
            ]
            == "human-during-regeneration"
        )
        assert not (session / "archive_jobs/regen/result.json").exists()
    finally:
        hold.set()
        runtime.shutdown()


def test_generation_failure_keeps_previous_selected_summary(tmp_path):
    runtime, session, store = fixture(tmp_path)
    admission = admit_generation(
        store,
        session.name,
        0,
        runtime._archive_job_binding(),
        admission_id="previous",
        context_budget=16384,
    )
    previous = generate_summary_version(
        store, admission, owner=ExistingOwner(FakeCompletion()), select=True
    ).version
    before = runtime.document_store.load_document(session.name)
    child = Child(failure=RuntimeError("synthetic generation failure"))
    runtime._archive_model_child_factory = lambda *_args: child
    try:
        response = request(runtime, session, intent="failed")
        assert response.ok, response
        assert finished(runtime, "failed")["state"] == "failed"
        after = runtime.document_store.load_document(session.name)
        assert before.summary_selection["version_id"] == previous.version_id
        assert after.summary_selection["version_id"] == previous.version_id
        assert (session / "summary.md").exists()
    finally:
        runtime.shutdown()


def test_stale_regeneration_digest_is_rejected_before_admission(tmp_path):
    runtime, session, _store = fixture(tmp_path)
    try:
        response = request(runtime, session, digest="0" * 64)
        assert not response.ok
        assert response.error_code is RuntimeErrorCode.STALE
        assert runtime._archive_jobs == {}
    finally:
        runtime.shutdown()


def test_slow_summary_regeneration_admission_does_not_block_status_or_stop(
    tmp_path,
):
    runtime, session, _store = fixture(tmp_path)
    release = threading.Event()
    entered = threading.Event()
    original = runtime.document_store.snapshot_for_job

    def slow_snapshot(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=10)
        return original(*args, **kwargs)

    runtime.document_store.snapshot_for_job = slow_snapshot
    try:
        snapshot = original(session.name, 0)
        handle = runtime.dispatch_operation(
            RuntimeCommand(
                CommandName.RECORDING_SUMMARY_REGENERATE,
                "slow-regeneration",
                payload={
                    "recording_id": session.name,
                    "expected_revision": 0,
                    "expected_input_digest": snapshot.input_digest,
                    "intent_id": "slow-regeneration",
                    "trigger": "explicit",
                    "context_budget": 16384,
                },
            )
        )
        assert entered.wait(timeout=2)
        assert not handle.done
        for name in (CommandName.STATUS, CommandName.STOP):
            started = time.monotonic()
            response = runtime.dispatch_operation(
                RuntimeCommand(name, f"live-{name.value}"), deadline=1.0
            ).wait(timeout=1.0)
            assert time.monotonic() - started < 1.0
            assert response.result.request_id == f"live-{name.value}"
        assert not handle.done
    finally:
        release.set()
        runtime.document_store.snapshot_for_job = original
        if "handle" in locals():
            handle.wait(timeout=5)
        runtime.shutdown()


def test_regeneration_without_links_matches_plain_admission(tmp_path, monkeypatch):
    runtime, session, _store = fixture(tmp_path)
    template = runtime.component_template_snapshot()
    baseline = admit_generation(
        runtime.document_store,
        session.name,
        0,
        _summary_job(runtime),
        admission_id="regen",
        context_budget=16384,
        context="",
        task_guidance="",
        live_draft=load_live_draft(session),
        template=template,
    )
    captured = capture_passive_admission(runtime, monkeypatch)
    try:
        response = request(runtime, session)
        assert response.ok, response
        assert len(captured) == 1
        assert captured[0].canonical_json == baseline.canonical_json
        assert "prior_context" not in captured[0].to_dict()
        assert runtime.component_processing_owner.jobs == []
        assert runtime.component_processing_owner.llm.calls == []
    finally:
        runtime.shutdown()


def test_regeneration_freezes_linked_prior_context_and_evidence(tmp_path, monkeypatch):
    runtime, session, _store = fixture(tmp_path)
    earlier = make_recording(
        tmp_path,
        "2026-10-10_09-00-00_launch-budget",
        title="Launch budget review",
        lines=[(None, "The vendor quote is pending approval.")],
        summary="We reviewed the launch budget. The vendor quote is pending.",
        points=("Freeze the vendor list",),
        tasks=(("(Ana) Get the vendor quote", False),),
    )
    key = recording_key(earlier)
    record_decision(session, Link(key, CONFIRMED, address=earlier.name))
    captured = capture_passive_admission(runtime, monkeypatch)
    try:
        response = request(runtime, session)
        assert response.ok, response
        assert len(captured) == 1
        value = captured[0].to_dict()
        assert HEADER in value["context"]
        assert FENCE_OPEN in value["context"] and FENCE_CLOSE in value["context"]
        assert "Launch budget review" in value["context"]
        assert "Freeze the vendor list" in value["context"]
        assert value["prior_context"]["used_link_keys"] == [key]
        assert value["prior_context"]["chars"] > 0
        assert runtime.component_processing_owner.jobs == []
        assert runtime.component_processing_owner.llm.calls == []
    finally:
        runtime.shutdown()


def test_regeneration_rejects_selection_change_during_prior_context_assembly(
    tmp_path, monkeypatch
):
    runtime, session, store = fixture(tmp_path)
    captured = capture_passive_admission(runtime, monkeypatch)
    from scarecrow.prior_context import admission as prior_context_admission

    original = prior_context_admission.admission_block

    def change_selection_during_assembly(*args, **kwargs):
        block = original(*args, **kwargs)
        current = store.load_document(session.name)
        publish_human_revision(
            store,
            session.name,
            session / "summary.md",
            "Human summary selected while regeneration was assembling context.",
            expected_revision=current.revision,
            admission_id="race-human",
            select=True,
        )
        return block

    monkeypatch.setattr(
        prior_context_admission,
        "admission_block",
        change_selection_during_assembly,
    )
    try:
        response = request(runtime, session, trigger="explicit")
        assert not response.ok
        assert response.error_code is RuntimeErrorCode.STALE
        assert store.load_document(session.name).summary_selection["version_id"] == (
            "race-human"
        )
        assert captured == []
        assert runtime._archive_jobs == {}
        assert runtime.component_processing_owner.jobs == []
        assert runtime.component_processing_owner.llm.calls == []
    finally:
        runtime.shutdown()

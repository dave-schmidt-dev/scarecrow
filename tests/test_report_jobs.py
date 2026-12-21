"""Report commands use the actual shared owner with synthetic local children."""

import json
import threading
import time

import pytest

from scarecrow.runtime_protocol import RuntimeCommand
from tests.test_archive_component_jobs import Child, fixture


def command(runtime, name, payload):
    return runtime.dispatch(
        RuntimeCommand.from_message({"command": name, "payload": payload})
    )


def request(runtime, session, intent="report1"):
    snap = runtime.document_store.snapshot_for_job(session.name, 0)
    return {
        "recording_id": session.name,
        "expected_revision": 0,
        "expected_source_sha256": snap["source_digest"],
        "expected_projection_digest": snap.projection_digest,
        "intent_id": intent,
        "template_id": "meeting-report",
        "goal": "Synthetic goal",
        "cadence": None,
        "user_initiated": True,
    }


def output(runtime, session):
    snap = runtime.document_store.snapshot_for_job(session.name, 0)
    ref = snap["effective_transcript"][0]["entry_id"]
    return json.dumps(
        {
            "sections": [
                {
                    "id": "summary",
                    "claims": [
                        {"text": "raw fixture", "source_refs": [ref], "owner": None}
                    ],
                }
            ]
        }
    )


def terminal(runtime, intent="report1"):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        reply = command(runtime, "recording_report_status", {"intent_id": intent})
        if reply.ok and reply.payload["state"] not in {"running", "admitted"}:
            return reply
        time.sleep(0.01)
    raise AssertionError("report did not finish")


def enable_automatic_report(session):
    """Add the immutable Start opt-in to this synthetic recording."""
    existing = (session / "transcript.jsonl").read_text()
    start_event = json.dumps(
        {
            "type": "session_start",
            "schema_version": 1,
            "automatic_report": True,
            "automatic_report_template": "meeting-report",
        }
    )
    (session / "transcript.jsonl").write_text(f"{start_event}\n{existing}")


def test_real_owner_publishes_reports_and_explicit_retry_reconciles(tmp_path):
    runtime, capture, session = fixture(tmp_path)
    calls = []
    runtime._archive_model_child_factory = lambda *a: (
        calls.append(a) or Child(output(runtime, session))
    )
    before = (session / "summary.md").read_bytes()
    try:
        templates = command(runtime, "recording_report_templates", {})
        assert templates.ok and len(templates.payload["templates"]) == 4
        p = request(runtime, session)
        assert command(runtime, "recording_report_submit", p).ok
        reply = terminal(runtime)
        assert reply.payload["state"] == "completed"
        artifact = reply.payload["artifact"]
        assert (
            artifact["relative_path"]
            == "reports/" + artifact["report_id"] + "/report.md"
        )
        assert b"raw fixture" in (session / artifact["relative_path"]).read_bytes()
        assert (session / "summary.md").read_bytes() == before
        assert not (session / ".active").exists()
        assert capture._pipeline_thread is None
        assert (
            command(runtime, "recording_report_submit", p).payload["artifact"]
            == artifact
        )
        assert len(calls) == 1
    finally:
        runtime.shutdown()


def test_held_report_freezes_input_model_and_cancel_preserves_prior_bytes(tmp_path):
    runtime, _, session = fixture(tmp_path)
    release = threading.Event()
    child = Child(output(runtime, session), hold=release)
    runtime._archive_model_child_factory = lambda *a: child
    try:
        p = request(runtime, session)
        assert command(runtime, "recording_report_submit", p).ok
        assert child.entered.wait(2)
        frozen = json.loads(runtime._archive_jobs["report1"]["raw"])
        assert frozen["snapshot"]["revision"] == p["expected_revision"]
        assert frozen["job"]["generation"]["output_budget"] > 0
        assert frozen["template"]["metadata"]["cadence"] is None
        assert command(runtime, "recording_report_cancel", {"intent_id": "report1"}).ok
        release.set()
        assert terminal(runtime).payload["state"] == "cancelled"
        assert not (session / "reports").exists()
        assert (session / "summary.md").read_text() == "legacy synthetic original"
    finally:
        release.set()
        runtime.shutdown()


def test_stale_completion_and_malformed_model_preserve_earlier_report(tmp_path):
    runtime, _, session = fixture(tmp_path)
    runtime._archive_model_child_factory = lambda *a: Child(output(runtime, session))
    try:
        command(runtime, "recording_report_submit", request(runtime, session))
        good = terminal(runtime).payload["artifact"]
        prior = (session / good["relative_path"]).read_bytes()
        runtime._archive_model_child_factory = lambda *a: Child("not JSON")
        command(
            runtime, "recording_report_submit", request(runtime, session, "report2")
        )
        assert terminal(runtime, "report2").payload["state"] == "failed"
        assert (session / good["relative_path"]).read_bytes() == prior
        p = request(runtime, session, "stale")
        p["expected_projection_digest"] = "0" * 64
        assert not command(runtime, "recording_report_submit", p).ok
    finally:
        runtime.shutdown()


@pytest.mark.parametrize(
    "field,value",
    [
        ("user_initiated", False),
        ("expected_revision", True),
        ("cadence", 42),
        ("template_id", "unknown"),
    ],
)
def test_report_admission_rejects_unqualified_requests(tmp_path, field, value):
    runtime, _, session = fixture(tmp_path)
    try:
        p = request(runtime, session)
        p[field] = value
        assert not command(runtime, "recording_report_submit", p).ok
        assert not (session / "reports").exists()
    finally:
        runtime.shutdown()


def test_report_publication_refuses_symlink_namespace(tmp_path):
    runtime, _, session = fixture(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (session / "reports").symlink_to(outside, target_is_directory=True)
    runtime._archive_model_child_factory = lambda *a: Child(output(runtime, session))
    try:
        assert command(runtime, "recording_report_submit", request(runtime, session)).ok
        assert terminal(runtime).payload["state"] == "failed"
        assert list(outside.iterdir()) == []
    finally:
        runtime.shutdown()


def test_journal_visibility_change_at_publication_rejects_old_report(tmp_path):
    from scarecrow.live_speaker_labels import append_ops

    runtime, _, session = fixture(tmp_path)
    runtime._archive_model_child_factory = lambda *a: Child(output(runtime, session))
    publish = runtime._publish_archive_result
    ref = runtime.document_store.snapshot_for_job(session.name, 0)[
        "effective_transcript"
    ][0]["entry_id"]

    def changed(*args):
        append_ops(session, [{"op": "exclude", "entry_id": ref}])
        return publish(*args)

    runtime._publish_archive_result = changed
    try:
        assert command(runtime, "recording_report_submit", request(runtime, session)).ok
        assert terminal(runtime).payload["state"] == "failed"
        assert not (session / "reports").exists()
        assert (session / "summary.md").read_text() == "legacy synthetic original"
    finally:
        runtime.shutdown()


def test_automatic_report_unproven_speaker_publication_defers_visibly(tmp_path):
    from scarecrow.native_runtime.report_jobs import maybe_schedule_automatic_report
    from scarecrow.recording_live_publication import SelectedSummaryReleaseProof
    from scarecrow.session_layout import NATIVE_PIPELINE

    runtime, _, session = fixture(tmp_path)
    try:
        # Prepend session_start with automatic_report opt-in
        existing = (session / "transcript.jsonl").read_text()
        start_event = json.dumps(
            {
                "type": "session_start",
                "version": 1,
                "session_id": session.name,
                "automatic_report": True,
                "automatic_report_template": "meeting-report",
            }
        )
        (session / "transcript.jsonl").write_text(f"{start_event}\n{existing}")

        # Store an unconsumed publication proof in pipeline checkpoint
        proof = SelectedSummaryReleaseProof(
            recording_id=session.name,
            source_sha256="a" * 64,
            version_id="ver-1",
            manifest_digest="b" * 64,
            selection_digest="c" * 64,
            input_digest="d" * 64,
            revision=0,
            journal_present=False,
            journal_digest=None,
            configured_default_identity=None,
        )
        (NATIVE_PIPELINE.at(session)).write_text(
            json.dumps(
                {"version": 2, "selected_summary_release_proof": proof.to_payload()}
            )
        )

        intent = maybe_schedule_automatic_report(runtime, session.name)
        assert intent == f"auto-report-{session.name}"

        # Unconsumed proof without skip leaves the job deferred with visible error
        status = command(
            runtime, "recording_report_status", {"recording_id": session.name}
        )
        assert status.ok
        assert status.payload["state"] == "deferred"
        assert status.payload["error"] == "speaker_publication_unproven"
    finally:
        runtime.shutdown()


def test_automatic_report_explicit_skip_and_duplicate_completion(tmp_path):
    from scarecrow.native_runtime.report_jobs import maybe_schedule_automatic_report

    runtime, _, session = fixture(tmp_path)
    runtime._archive_model_child_factory = lambda *a: Child(output(runtime, session))
    try:
        enable_automatic_report(session)

        intent = maybe_schedule_automatic_report(
            runtime,
            session.name,
            summary_skipped=True,
            speaker_publication_completed=True,
        )
        assert intent == f"auto-report-{session.name}"

        reply = terminal(runtime, intent)
        assert reply.payload["state"] == "completed"
        artifact = reply.payload["artifact"]
        assert artifact is not None

        # Duplicate schedule / completion returns the same report
        intent2 = maybe_schedule_automatic_report(runtime, session.name)
        assert intent2 == intent
        status = command(
            runtime, "recording_report_status", {"recording_id": session.name}
        )
        assert status.ok
        assert status.payload["state"] == "completed"
        assert status.payload["artifact"]["sha256"] == artifact["sha256"]
    finally:
        runtime.shutdown()


def test_automatic_report_requires_success_receipt_even_without_pending_proof(tmp_path):
    from scarecrow.native_runtime.automatic_reports import report_status_for_recording
    from scarecrow.native_runtime.report_jobs import maybe_schedule_automatic_report

    runtime, _, session = fixture(tmp_path)
    try:
        enable_automatic_report(session)
        intent = maybe_schedule_automatic_report(runtime, session.name)
        status = report_status_for_recording(runtime, session.name)
        assert intent == status["intent_id"]
        assert status["intent_digest"]
        assert status["state"] == "deferred"
        assert status["error"] == "speaker_publication_unproven"
    finally:
        runtime.shutdown()


def test_pending_automatic_report_stays_durably_deferred_on_start(tmp_path):
    from scarecrow.native_runtime.automatic_reports import report_status_for_recording
    from scarecrow.native_runtime.report_jobs import maybe_schedule_automatic_report

    runtime, _, session = fixture(tmp_path)
    try:
        enable_automatic_report(session)
        runtime._archive_start_pending = True
        intent = maybe_schedule_automatic_report(
            runtime, session.name, speaker_publication_completed=True
        )
        assert intent == f"auto-report-{session.name}"

        runtime.drain_archive_jobs_for_start()
        status = report_status_for_recording(runtime, session.name)
        assert status["state"] == "deferred"
        assert status["recording_id"] == session.name
        assert status["intent_id"] == intent
        assert status["intent_digest"]
    finally:
        runtime.shutdown()


@pytest.mark.parametrize(
    ("failure", "expected_error"),
    [
        ("template", "automatic_report_template_unavailable"),
        ("model", "qualified_existing_local_owner_required"),
    ],
)
def test_automatic_report_missing_prerequisite_is_visible(
    tmp_path, failure, expected_error
):
    from scarecrow.native_runtime.automatic_reports import report_status_for_recording
    from scarecrow.native_runtime.report_jobs import maybe_schedule_automatic_report

    runtime, _, session = fixture(tmp_path)
    try:
        enable_automatic_report(session)
        if failure == "template":
            rows = (session / "transcript.jsonl").read_text().splitlines()
            start = json.loads(rows[0])
            start["automatic_report_template"] = "removed-template"
            rows[0] = json.dumps(start)
            (session / "transcript.jsonl").write_text("\n".join(rows) + "\n")
        else:
            runtime._component_selection = None

        intent = maybe_schedule_automatic_report(
            runtime, session.name, speaker_publication_completed=True
        )
        status = report_status_for_recording(runtime, session.name)
        assert intent == status["intent_id"]
        assert status["state"] == "failed"
        assert status["error"] == expected_error
    finally:
        runtime.shutdown()


def test_automatic_report_runs_on_the_model_that_summarized_the_recording(tmp_path):
    """With no Summarizer saved in Models, the report must still be scheduled."""
    from scarecrow.components.settings_store import Selection
    from scarecrow.native_runtime.report_jobs import maybe_schedule_automatic_report
    from tests.test_archive_title_model import make_admission

    runtime, _, session = fixture(tmp_path)
    try:
        enable_automatic_report(session)
        make_admission(runtime, session)
        runtime._component_selection = Selection()
        runtime._archive_model_child_factory = lambda *_: Child(
            output(runtime, session)
        )

        intent = maybe_schedule_automatic_report(
            runtime, session.name, speaker_publication_completed=True
        )
        assert terminal(runtime, intent).payload["state"] == "completed"
    finally:
        runtime.shutdown()


def test_automatic_report_deferral_survives_restart_and_resumes_after_publication(
    tmp_path,
):
    from scarecrow.native_runtime.automatic_reports import (
        persist_auto_speaker_publication,
        report_status_for_recording,
    )
    from scarecrow.native_runtime.report_jobs import maybe_schedule_automatic_report

    runtime, _, session = fixture(tmp_path)
    runtime._archive_model_child_factory = lambda *a: Child(output(runtime, session))
    try:
        enable_automatic_report(session)
        intent = maybe_schedule_automatic_report(runtime, session.name)
        before = report_status_for_recording(runtime, session.name)
        assert before["state"] == "deferred"
        assert before["intent_digest"]
        with runtime._archive_jobs_lock:
            job = runtime._archive_jobs.pop(intent)
            permit = job.pop("permit", None)
        if permit is not None:
            permit.release()

        after_restart = report_status_for_recording(runtime, session.name)
        assert after_restart["state"] == "deferred"
        assert after_restart["intent_id"] == intent
        assert after_restart["intent_digest"] == before["intent_digest"]

        assert persist_auto_speaker_publication(
            session, runtime.document_store, completed=True
        )
        runtime.resume_deferred_archive_jobs()
        finished = terminal(runtime, intent)
        assert finished.payload["state"] == "completed"
        assert finished.payload["intent_digest"] == before["intent_digest"]
        assert finished.payload["artifact"] is not None
    finally:
        runtime.shutdown()


def test_preempted_automatic_report_resumes_on_lane_availability(tmp_path):
    from scarecrow.native_runtime.report_jobs import maybe_schedule_automatic_report

    runtime, _, session = fixture(tmp_path)
    hold = threading.Event()
    child = Child(output(runtime, session), hold=hold)
    runtime._archive_model_child_factory = lambda *a: child
    try:
        enable_automatic_report(session)
        intent = maybe_schedule_automatic_report(
            runtime, session.name, speaker_publication_completed=True
        )
        assert intent == f"auto-report-{session.name}"
        assert child.entered.wait(timeout=5)
        running = command(runtime, "recording_report_status", {"intent_id": intent})
        assert running.payload["state"] == "running"
        assert running.payload["recording_id"] == session.name

        # Automatic report work survives Start as a durable deferred intent.
        runtime.drain_archive_jobs_for_start()
        with runtime._archive_jobs_lock:
            job = runtime._archive_jobs[intent]
            assert job["state"] == "deferred"
            assert job.get("preempted") is True
            assert not job.get("user_cancelled")
        deferred = command(runtime, "recording_report_status", {"intent_id": intent})
        assert deferred.payload["state"] == "deferred"
        assert deferred.payload["recording_id"] == session.name

        runtime._archive_start_pending = False
        runtime._archive_model_child_factory = lambda *a: Child(
            output(runtime, session)
        )
        runtime.resume_deferred_archive_jobs()
        completed = terminal(runtime, intent)
        assert completed.payload["state"] == "completed"
        assert completed.payload["recording_id"] == session.name
    finally:
        hold.set()
        runtime.shutdown()


def test_resumed_automatic_report_failure_stays_sticky_during_recovery(
    tmp_path, monkeypatch
):
    from scarecrow.native_runtime import automatic_report_recovery
    from scarecrow.native_runtime.automatic_reports import _read_automatic_status
    from scarecrow.native_runtime.report_jobs import maybe_schedule_automatic_report

    class FailingChild(Child):
        failures = 0

        def generate(self, *args, **kwargs):
            self.entered.set()
            assert fail_now.wait(timeout=5)
            self.failures += 1
            raise ValueError("archive_output_capacity")

    runtime, _, session = fixture(tmp_path)
    runtime._automatic_report_recovery_thread.join(timeout=5)
    assert not runtime._automatic_report_recovery_thread.is_alive()
    hold = threading.Event()
    child = Child(output(runtime, session), hold=hold)
    runtime._archive_model_child_factory = lambda *a: child
    fail_now = threading.Event()
    allow_stale_recovery = threading.Event()
    try:
        enable_automatic_report(session)
        intent = maybe_schedule_automatic_report(
            runtime, session.name, speaker_publication_completed=True
        )
        assert intent == f"auto-report-{session.name}"
        assert child.entered.wait(timeout=5)

        runtime.drain_archive_jobs_for_start()
        with runtime._archive_jobs_lock:
            assert runtime._archive_jobs[intent].get("preempted") is True

        runtime._archive_start_pending = False
        failing_child = FailingChild()
        runtime._archive_model_child_factory = lambda *a: failing_child
        runtime.resume_deferred_archive_jobs()
        assert failing_child.entered.wait(timeout=5)
        assert not runtime._archive_start_pending
        with runtime._archive_jobs_lock:
            assert runtime._archive_jobs[intent].get("preempted") is not True

        status_directory = runtime._archive_directory(session.name, intent)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            persisted = _read_automatic_status(status_directory)
            if persisted and persisted["state"] == "running":
                break
            time.sleep(0.01)
        assert persisted["state"] == "running"

        read_status = automatic_report_recovery._read_automatic_status
        recovery_paused = threading.Event()
        stale_snapshot = []
        reads = 0

        def pause_after_reading_stale_status(directory):
            nonlocal reads
            status = read_status(directory)
            reads += 1
            if reads == 1:
                stale_snapshot.append(status)
                recovery_paused.set()
                assert allow_stale_recovery.wait(timeout=5)
            return status

        monkeypatch.setattr(
            automatic_report_recovery,
            "_read_automatic_status",
            pause_after_reading_stale_status,
        )
        recovery = threading.Thread(
            target=automatic_report_recovery._recover_automatic_report,
            args=(runtime, session.name, intent, status_directory),
            daemon=True,
        )
        recovery.start()
        assert recovery_paused.wait(timeout=5)
        assert stale_snapshot[0]["state"] == "running"

        # The recovery worker now holds a stale running snapshot while this
        # resumed model attempt fails and publishes its terminal state.
        fail_now.set()
        first = terminal(runtime, intent)
        assert first.ok and first.payload["state"] == "failed"
        assert first.payload["error"] == "archive_output_capacity"
        allow_stale_recovery.set()
        recovery.join(timeout=5)
        assert not recovery.is_alive()

        second = command(
            runtime, "recording_report_status", {"recording_id": session.name}
        )
        assert second.ok and second.payload["state"] == "failed"
        assert second.payload["error"] == "archive_output_capacity"
        assert failing_child.failures == 1, (
            "recovery must not restart a terminal failed report"
        )
        with runtime._archive_jobs_lock:
            job = runtime._archive_jobs[intent]
            assert job.get("preempted") is not True
            assert job["state"] == "failed"
    finally:
        fail_now.set()
        allow_stale_recovery.set()
        hold.set()
        runtime.shutdown()


def test_start_cancels_running_manual_report(tmp_path):
    runtime, _, session = fixture(tmp_path)
    hold = threading.Event()
    child = Child(output(runtime, session), hold=hold)
    runtime._archive_model_child_factory = lambda *a: child
    try:
        p = request(runtime, session, intent="manual-report")
        assert command(runtime, "recording_report_submit", p).ok
        assert child.entered.wait(timeout=5)

        runtime.drain_archive_jobs_for_start()
        with runtime._archive_jobs_lock:
            job = runtime._archive_jobs["manual-report"]
            assert job["state"] == "cancelled"
            assert job.get("preempted") is not True

        runtime._archive_start_pending = False
        runtime.resume_deferred_archive_jobs()
        with runtime._archive_jobs_lock:
            assert runtime._archive_jobs["manual-report"]["state"] == "cancelled"
    finally:
        hold.set()
        runtime.shutdown()


def test_report_status_needs_regeneration_on_template_or_model_change(tmp_path):
    from scarecrow.native_runtime.report_jobs import report_status

    runtime, _, session = fixture(tmp_path)
    runtime._archive_model_child_factory = lambda *a: Child(output(runtime, session))
    try:
        p = request(runtime, session, intent="regen-test")
        assert command(runtime, "recording_report_submit", p).ok
        terminal(runtime, "regen-test")

        st = report_status(runtime, "regen-test")
        assert st["state"] == "completed"
        assert st["needs_regeneration"] is False

        # Invalidate model binding
        runtime._component_selection = None
        st_invalid = report_status(runtime, "regen-test")
        assert st_invalid["needs_regeneration"] is True

        with runtime._archive_jobs_lock:
            runtime._archive_jobs.clear()
        discovered = command(
            runtime, "recording_report_status", {"recording_id": session.name}
        )
        assert discovered.ok, discovered
        assert discovered.payload["needs_regeneration"] is True
        assert (
            discovered.payload["needs_regeneration"] == st_invalid["needs_regeneration"]
        )
    finally:
        runtime.shutdown()


def test_verify_and_reconcile_existing_report_after_restart_and_reject_tamper(
    tmp_path,
):
    runtime, _, session = fixture(tmp_path)
    runtime._archive_model_child_factory = lambda *a: Child(output(runtime, session))
    try:
        p = request(runtime, session, intent="restart-test")
        assert command(runtime, "recording_report_submit", p).ok
        reply = terminal(runtime, "restart-test")
        report_id = reply.payload["artifact"]["report_id"]

        # Clear active in-memory runtime jobs to simulate restart
        with runtime._archive_jobs_lock:
            runtime._archive_jobs.clear()

        # Reconcile from disk
        st = command(runtime, "recording_report_status", {"recording_id": session.name})
        assert st.ok
        assert st.payload["state"] == "completed"
        assert st.payload["artifact"]["report_id"] == report_id

        # Tamper with report.md
        report_file = session / "reports" / report_id / "report.md"
        report_file.write_text("tampered content")

        st_tampered = command(
            runtime, "recording_report_status", {"recording_id": session.name}
        )
        assert st_tampered.ok
        assert st_tampered.payload["state"] == "failed"
        assert st_tampered.payload["error"] == "report_artifact_changed"
        assert st_tampered.payload["artifact"] is None
    finally:
        runtime.shutdown()

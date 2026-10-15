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

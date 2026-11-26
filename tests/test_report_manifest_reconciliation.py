"""Frozen report intent identity gates recovery and status success."""

import json

import pytest

from scarecrow.report_templates.jobs import verify_and_reconcile_report
from tests.test_report_jobs import Child, command, fixture, output, request, terminal


def _completed_report(tmp_path, intent_id):
    runtime, _capture, session = fixture(tmp_path)
    runtime._archive_model_child_factory = lambda *_args: Child(
        output(runtime, session)
    )
    payload = request(runtime, session, intent=intent_id)
    assert command(runtime, "recording_report_submit", payload).ok
    completed = terminal(runtime, intent_id)
    assert completed.payload["state"] == "completed"
    return runtime, session, completed.payload["artifact"]


def test_report_manifest_identity_is_bound_to_frozen_job(tmp_path):
    runtime, session, artifact = _completed_report(tmp_path, "manifest-identity")
    try:
        report_id = artifact["report_id"]
        bundle = session / "reports" / report_id
        manifest_path = bundle / "manifest.json"
        original_bytes = manifest_path.read_bytes()
        manifest = json.loads(original_bytes)
        frozen = json.loads(runtime._archive_jobs["manifest-identity"]["raw"])

        assert (
            verify_and_reconcile_report(
                session,
                report_id,
                expected_frozen=frozen,
                expected_intent_digest=report_id,
            )
            == artifact
        )

        changed_values = {
            "recording_id": "other-recording",
            "revision": manifest["revision"] + 1,
            "source_sha256": "0" * 64,
            "input_digest": "0" * 64,
            "projection_digest": "0" * 64,
            "template_digest": "0" * 64,
            "intent_id": "other-intent",
            "intent_digest": "0" * 64,
            "report_id": "0" * 64,
            "relative_path": "reports/other/report.md",
            "cadence": "forged cadence",
            "format": "html",
            "schema_version": 2,
        }
        for field, replacement in changed_values.items():
            changed = {**manifest, field: replacement}
            manifest_path.write_text(json.dumps(changed, sort_keys=True) + "\n")
            with pytest.raises(ValueError, match="report_artifact_changed"):
                verify_and_reconcile_report(
                    session,
                    report_id,
                    expected_frozen=frozen,
                    expected_intent_digest=report_id,
                )

        manifest_path.write_bytes(original_bytes)
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("field", ["revision", "template_digest"])
def test_recovery_rejects_tampered_manifest_before_result_write(tmp_path, field):
    intent_id = f"manifest-{field}"
    runtime, session, artifact = _completed_report(tmp_path, intent_id)
    try:
        report_id = artifact["report_id"]
        result_path = (
            runtime._archive_directory(session.name, intent_id) / "result.json"
        )
        result_path.unlink()
        manifest_path = session / "reports" / report_id / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        manifest[field] = manifest[field] + 1 if field == "revision" else "0" * 64
        manifest_path.write_text(json.dumps(manifest, sort_keys=True) + "\n")
        raw = runtime._archive_jobs[intent_id]["raw"]
        with runtime._archive_jobs_lock:
            runtime._archive_jobs.clear()

        permit = runtime.document_store.trash_fence.acquire(session.name)
        try:
            with pytest.raises(ValueError, match="report_artifact_changed"):
                runtime._register_archive_job_intent(
                    session.name, intent_id, raw, permit
                )
        finally:
            permit.release()
        assert not result_path.exists()

        with runtime._archive_jobs_lock:
            runtime._archive_jobs.clear()
        status = command(
            runtime,
            "recording_report_status",
            {"recording_id": session.name},
        )
        assert status.ok
        assert status.payload["state"] == "failed"
        assert status.payload["artifact"] is None
    finally:
        runtime.shutdown()


def test_recovery_rejects_result_metadata_mismatch(tmp_path):
    intent_id = "manifest-result"
    runtime, session, _artifact = _completed_report(tmp_path, intent_id)
    try:
        directory = runtime._archive_directory(session.name, intent_id)
        result_path = directory / "result.json"
        result = json.loads(result_path.read_text())
        result["source_revision"] += 1
        result_path.write_text(json.dumps(result, sort_keys=True) + "\n")
        raw = runtime._archive_jobs[intent_id]["raw"]
        with runtime._archive_jobs_lock:
            runtime._archive_jobs.clear()

        permit = runtime.document_store.trash_fence.acquire(session.name)
        try:
            with pytest.raises(ValueError, match="archive_result_identity"):
                runtime._register_archive_job_intent(
                    session.name, intent_id, raw, permit
                )
        finally:
            permit.release()

        with runtime._archive_jobs_lock:
            runtime._archive_jobs.clear()
        status = command(
            runtime,
            "recording_report_status",
            {"recording_id": session.name},
        )
        assert status.ok
        assert status.payload["state"] == "failed"
        assert status.payload["artifact"] is None
    finally:
        runtime.shutdown()

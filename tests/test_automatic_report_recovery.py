"""Crash recovery for opted-in automatic reports uses a bounded pending index."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from scarecrow.automatic_report_index import (
    list_pending_automatic_report_page,
    pending_report_index_directory,
    read_pending_automatic_report,
    register_pending_automatic_report,
)
from scarecrow.native_runtime.automatic_reports import (
    _automatic_report_intent_id,
    persist_auto_speaker_publication,
)
from scarecrow.recording_document_projection import project_recording_document
from scarecrow.runtime_protocol import RuntimeCommand
from scarecrow.session import Session
from scarecrow.session_layout import ARCHIVE_JOBS, NATIVE_PIPELINE, SPEAKER_OPS
from tests.test_archive_component_jobs import Child, fixture


def _command(runtime, name, payload):
    return runtime.dispatch(
        RuntimeCommand.from_message({"command": name, "payload": payload})
    )


def _enable_auto_report(session):
    transcript = session / "transcript.jsonl"
    start = {
        "type": "session_start",
        "schema_version": 1,
        "automatic_report": True,
        "automatic_report_template": "meeting-report",
    }
    transcript.write_text(json.dumps(start) + "\n" + transcript.read_text())


def _valid_report(runtime, session, claim="Synthetic claim"):
    document = runtime.document_store.load_document(session.name)
    snapshot = runtime.document_store.snapshot_for_job(session.name, document.revision)
    reference = snapshot["effective_transcript"][0]["entry_id"]
    return json.dumps(
        {
            "sections": [
                {
                    "id": "summary",
                    "claims": [
                        {
                            "text": claim,
                            "source_refs": [reference],
                            "owner": None,
                        }
                    ],
                }
            ]
        }
    )


def _wait_for_report(runtime, intent_id):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = _command(runtime, "recording_report_status", {"intent_id": intent_id})
        if status.ok and status.payload["state"] not in {"running", "admitted"}:
            return status.payload
        time.sleep(0.01)
    raise AssertionError("automatic report did not settle")


def test_opted_in_start_registers_and_rename_moves_pending_index(tmp_path):
    session = Session(
        base_dir=tmp_path,
        name="2026-11-25_10-00-00_auto",
        automatic_report=True,
        automatic_report_template="meeting-report",
    )
    old_id = session.session_dir.name
    try:
        entry = read_pending_automatic_report(tmp_path, old_id)
        assert entry is not None
        assert entry["template_id"] == "meeting-report"
        assert entry["speaker_publication_completed"] is None

        session.rename("renamed")
        new_id = session.session_dir.name
        assert read_pending_automatic_report(tmp_path, old_id) is None
        moved = read_pending_automatic_report(tmp_path, new_id)
        assert moved is not None
        assert moved["template_id"] == "meeting-report"
    finally:
        session.finalize()
        session.release_active_marker()


def test_full_pending_index_never_blocks_start_or_removes_transcript(
    tmp_path, monkeypatch
):
    import scarecrow.automatic_report_index as pending_index

    monkeypatch.setattr(pending_index, "MAX_PENDING_AUTOMATIC_REPORTS", 0)
    session = Session(
        base_dir=tmp_path,
        name="2026-11-25_10-01-00_full",
        automatic_report=True,
        automatic_report_template="meeting-report",
    )
    try:
        assert session.session_dir.is_dir()
        assert session.transcript_path.is_file()
        start = json.loads(session.transcript_path.read_text().splitlines()[0])
        assert start["automatic_report"] is True
        status_path = (
            ARCHIVE_JOBS.at(session.session_dir)
            / _automatic_report_intent_id(session.session_dir.name)
            / "status.json"
        )
        status = json.loads(status_path.read_text())
        assert status["state"] == "failed"
        assert status["error"] == "automatic_report_index_unavailable"
    finally:
        session.finalize()
        session.release_active_marker()


def test_success_receipt_recovers_after_intent_callback_crash(tmp_path):
    runtime, _, session = fixture(tmp_path)
    runtime._automatic_report_recovery_thread.join(timeout=5)
    runtime._archive_model_child_factory = lambda *_args: Child(
        _valid_report(runtime, session)
    )
    try:
        _enable_auto_report(session)
        register_pending_automatic_report(tmp_path, session.name, "meeting-report")
        # This is the durable publisher receipt written before the completion
        # callback that normally creates intent.json.
        assert persist_auto_speaker_publication(
            session, runtime.document_store, completed=True
        )
        intent_id = _automatic_report_intent_id(session.name)
        intent_path = ARCHIVE_JOBS.at(session) / intent_id / "intent.json"
        assert not intent_path.exists()

        from scarecrow.native_runtime.automatic_report_recovery import (
            _scan_automatic_reports_on_startup,
        )

        assert _scan_automatic_reports_on_startup(runtime) == 1
        status = _wait_for_report(runtime, intent_id)
        assert status["state"] == "completed"
        assert status["recording_id"] == session.name
        assert status["artifact"] is not None
        assert read_pending_automatic_report(tmp_path, session.name) is None
    finally:
        runtime.shutdown()


def test_startup_retries_released_speaker_journal_before_auto_report(tmp_path):
    from scarecrow.live_speaker_labels import append_ops
    from scarecrow.native_runtime.automatic_reports import _automatic_report_intent_id
    from scarecrow.recording_live_publication import SelectedSummaryReleaseProof

    runtime, _, session = fixture(tmp_path)
    runtime._automatic_report_recovery_thread.join(timeout=5)
    source_text = "Guest Speaker said the meeting starts at noon."
    events = [
        json.loads(line)
        for line in (session / "transcript.jsonl").read_text().splitlines()
    ]
    for event in events:
        if event.get("type") == "transcript":
            event["text"] = source_text
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    _enable_auto_report(session)
    register_pending_automatic_report(tmp_path, session.name, "meeting-report")
    entry_id = runtime.document_store.snapshot_for_job(session.name, 0)[
        "effective_transcript"
    ][0]["entry_id"]
    append_ops(
        session,
        [
            {
                "op": "detect",
                "entry_id": entry_id,
                "speaker_id": "ls:crash-window",
                "confidence": 0.98,
                "name": "Guest Speaker",
            }
        ],
    )
    journal_sha256 = hashlib.sha256(SPEAKER_OPS.at(session).read_bytes()).hexdigest()
    document = runtime.document_store.load_document(session.name)
    proof = SelectedSummaryReleaseProof(
        recording_id=session.name,
        revision=document.revision,
        source_sha256=document.source_sha256,
        version_id="synthetic-pre-release-selection",
        manifest_digest="a" * 64,
        selection_digest="b" * 64,
        input_digest="c" * 64,
        journal_present=True,
        journal_digest=journal_sha256,
        configured_default_identity=None,
    )
    checkpoint = NATIVE_PIPELINE.at(session)
    checkpoint.parent.mkdir(parents=True, exist_ok=True)
    checkpoint.write_text(
        json.dumps(
            {
                "version": 2,
                "admission": {},
                "selected_summary_release_proof": proof.to_payload(),
            }
        )
    )
    (session / ".active").write_text("{}")
    (session / ".active").unlink()

    before = project_recording_document(
        runtime.document_store.load_document(session.name)
    )
    assert before["entries"][0].get("speaker") != "Guest Speaker"
    retry_calls = []
    original_retry = runtime.speaker_summary_refresh.recover_pending_release

    def observe_retry(recording_id):
        retry_calls.append(recording_id)
        return original_retry(recording_id)

    runtime.speaker_summary_refresh.recover_pending_release = observe_retry
    generated_names = []
    children = []

    def create_child(*_args):
        current = project_recording_document(
            runtime.document_store.load_document(session.name)
        )
        names = {item["entry_id"]: item.get("speaker") for item in current["entries"]}
        generated_names.append(names[entry_id])
        child = Child(_valid_report(runtime, session, source_text))
        children.append(child)
        return child

    runtime._archive_model_child_factory = create_child
    try:
        intent_id = _automatic_report_intent_id(session.name)
        from scarecrow.native_runtime.automatic_report_recovery import (
            _scan_automatic_reports_on_startup,
        )

        assert _scan_automatic_reports_on_startup(runtime) == 1
        status = _wait_for_report(runtime, intent_id)
        assert status["state"] == "completed"
        assert retry_calls == [session.name]
        assert generated_names == ["Guest Speaker"]
        assert len(children) == 1
        assert "Guest Speaker" in children[0].requests[0].prompt
        reports = list((session / "reports").glob("*/report.md"))
        assert len(reports) == 1
        assert source_text in reports[0].read_text()
        # The queue entry is removed just after the completed status is visible.
        deadline = time.monotonic() + 3
        while (
            read_pending_automatic_report(tmp_path, session.name) is not None
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert read_pending_automatic_report(tmp_path, session.name) is None
    finally:
        runtime.shutdown()


def test_gate_persistence_failure_keeps_proof_for_publication_retry(
    tmp_path, monkeypatch
):
    from scarecrow import recording_live_publication as release
    from scarecrow.capture_executor import postprocessing
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.recording_live_publication import SelectedSummaryReleaseProof
    from tests.test_speaker_handoff_recovery import _selected_live_split_recording
    from tests.test_summary_release_currency import _ReleaseOwner

    store, session, marker, _worker, _admission, _source, _journal, _parent = (
        _selected_live_split_recording(tmp_path)
    )
    original_persist = release._persist_automatic_report_speaker_status
    original_retry = release.retry_live_speaker_publication
    persistence_attempts = []
    publication_results = []

    def fail_first_persistence(*args, **kwargs):
        persistence_attempts.append(None)
        if len(persistence_attempts) == 1:
            return False
        return original_persist(*args, **kwargs)

    def observe_publication(*args, **kwargs):
        result = original_retry(*args, **kwargs)
        publication_results.append(result)
        return result

    monkeypatch.setattr(
        release, "_persist_automatic_report_speaker_status", fail_first_persistence
    )
    monkeypatch.setattr(release, "retry_live_speaker_publication", observe_publication)
    monkeypatch.setattr(
        postprocessing, "retry_live_speaker_publication", observe_publication
    )
    owner = _ReleaseOwner(marker, store)
    assert owner.complete_postprocessing() is False
    assert owner._last_speaker_publication_completed is False
    assert publication_results[0].published is True
    assert publication_results[0].gate_persisted is False
    assert (
        store.load_document(session.name).history[-1].action == "publish_live_speakers"
    )
    checkpoint_path = session / ".native-pipeline.json"
    checkpoint = json.loads(checkpoint_path.read_text())
    assert (
        SelectedSummaryReleaseProof.from_payload(
            checkpoint.get("selected_summary_release_proof")
        )
        is not None
    )

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    resumed = []
    runtime.resume_deferred_archive_jobs = lambda: resumed.append(None)
    try:
        runtime.speaker_summary_refresh.recover_pending_release(session.name)
        assert len(persistence_attempts) == 2
        assert publication_results[1].published is True
        assert publication_results[1].gate_persisted is True
        assert resumed == [None]
        checkpoint = json.loads(checkpoint_path.read_text())
        assert "selected_summary_release_proof" not in checkpoint
    finally:
        runtime.shutdown()


def test_startup_recovery_pages_index_beyond_512_without_scanning_library(
    tmp_path, monkeypatch
):
    from scarecrow.native_runtime import automatic_report_recovery

    runtime, _, _session = fixture(tmp_path)
    runtime._automatic_report_recovery_thread.join(timeout=5)
    recovered = []
    scanned = []
    monkeypatch.setattr(
        automatic_report_recovery,
        "_recover_automatic_report",
        lambda _runtime, recording_id, _intent_id, _directory: (
            recovered.append(recording_id) or {"state": "deferred"}
        ),
    )
    import scarecrow.report_templates.jobs as report_jobs

    monkeypatch.setattr(
        report_jobs,
        "read_session_automatic_report",
        lambda session: (scanned.append(Path(session).name) or True, "meeting-report"),
    )

    indexed_ids = [f"old-{number:04d}" for number in range(513)]
    unrelated_ids = [f"unindexed-{number:04d}" for number in range(50)]
    try:
        index_directory = pending_report_index_directory(tmp_path)
        index_directory.mkdir(mode=0o700)
        for recording_id in indexed_ids + unrelated_ids:
            session_dir = tmp_path / recording_id
            session_dir.mkdir()
            if recording_id in indexed_ids:
                (index_directory / f"{recording_id}.json").write_text(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "recording_id": recording_id,
                            "template_id": "meeting-report",
                            "speaker_publication_completed": None,
                            "speaker_publication_revision": None,
                            "speaker_publication_source_sha256": None,
                        }
                    )
                )
                intent_id = _automatic_report_intent_id(recording_id)
                intent_dir = ARCHIVE_JOBS.at(session_dir) / intent_id
                intent_dir.mkdir(parents=True)
                (intent_dir / "intent.json").write_text("{}")

        first_page, cursor = list_pending_automatic_report_page(tmp_path)
        assert len(first_page) == 64
        assert cursor is not None

        assert (
            automatic_report_recovery._scan_automatic_reports_on_startup(runtime) == 513
        )
        assert set(recovered) == set(indexed_ids)
        assert set(scanned) == set(indexed_ids)
        assert len(scanned) == 513
    finally:
        runtime.shutdown()

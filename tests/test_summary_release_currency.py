"""Release-time speaker evidence preserves only a proven current summary."""

from __future__ import annotations

import json
import os
import threading
from types import SimpleNamespace

from scarecrow import recording_voice_assignments as publisher
from scarecrow.capture_executor.postprocessing import PostprocessingMixin
from scarecrow.live_speaker_labels import JOURNAL_FILENAME
from scarecrow.native_runtime.summary_versions import prepare_pipeline_admission
from scarecrow.recording_document_projection import (
    project_recording_document,
    scope_key,
)
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_effective_snapshot import effective_snapshot_for_document
from scarecrow.recording_live_publication import _summary_saw
from scarecrow.recording_summary_selection import processing_summary_lease
from scarecrow.session.active_marker import _this_process_create_time
from scarecrow.summarizer.generation import generate_summary_version
from tests.test_poststop_reconciliation import seed as seed_poststop
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


class _MarkerSession:
    def __init__(self, session_dir):
        self.session_dir = session_dir
        self.active_marker_path = session_dir / ".active"
        self.before_release = None
        self.active_marker_path.write_text(
            json.dumps(
                {
                    "owner": "local-capture",
                    "pid": os.getpid(),
                    "create_time": _this_process_create_time(),
                    "phase": "summarize",
                }
            )
        )

    def release_active_marker(self):
        if self.before_release is not None:
            self.before_release()
        self.active_marker_path.unlink(missing_ok=True)


class _ReleaseOwner(PostprocessingMixin):
    def __init__(self, session, store):
        self._session = session
        self._runtime = SimpleNamespace(document_store=store)
        self._lock = threading.RLock()
        self._terminal_condition = threading.Condition()
        self._terminal_error = None
        self._post_processing_pending = True

    @property
    def post_processing_pending(self):
        return self._post_processing_pending

    def _check_terminal_commit(self):
        if self._terminal_error is not None:
            raise self._terminal_error

    def _retain_terminal_failure(self, error):
        raise AssertionError(f"unexpected terminal failure: {error!r}")


def _selected_active_recording(tmp_path, *, same_name_override=False):
    session, _entries, _rows = seed_poststop(tmp_path, count=1)
    store = RecordingDocumentStore(tmp_path)
    if same_name_override:
        before = store.load_document(session.name)
        store.recording_voice_assign(
            session.name,
            run_id="recording-run",
            segment_id="1",
            source="sys",
            cluster_label="SPEAKER_00",
            name="Avery",
            expected_revision=before.revision,
            expected_source_sha256=before.source_sha256,
            mutation_id="existing-human-speaker",
            entry_id="line_0",
            confirm_whole_entry=True,
        )

    marker_session = _MarkerSession(session)
    job_root = tmp_path / "job-source"
    job_root.mkdir()
    _job_store, _job_session, job = synthetic(job_root)
    admission = prepare_pipeline_admission(
        store,
        SimpleNamespace(session_dir=session),
        job,
        context="frozen synthetic context",
        task_guidance="",
        live_draft="",
        context_budget=4096,
    )
    owner = ExistingOwner(FakeCompletion())
    lease_session = SimpleNamespace(session_dir=session)
    with processing_summary_lease(lease_session):
        result = generate_summary_version(
            store,
            admission,
            owner=owner,
            select=True,
            pdf_adapter=fake_pdf,
        )
    assert result.selection == "selected"
    return store, session, marker_session, owner, admission


def _selected_stale(store, session):
    doc = store.load_document(session.name)
    return project_recording_document(doc)["selected_summary_stale"]


def test_release_rebases_proven_summary_on_currency_only_publication(
    tmp_path, monkeypatch
):
    store, session, marker, _worker, _admission = _selected_active_recording(
        tmp_path, same_name_override=True
    )
    before_doc = store.load_document(session.name)
    before = project_recording_document(before_doc)
    assert not before["selected_summary_stale"]
    assert (
        scope_key("recording-run", "1", "sys", "SPEAKER_00")
        not in before["effective_mapping"]
    )
    publish = publisher.publish_live_speakers_after_release
    observations = {}

    def observe_release(path, document_store=None, *, selection_proof=None):
        released = store.load_document(session.name)
        projection = project_recording_document(released)
        observations["proof"] = selection_proof
        observations["projection"] = projection
        observations["events_match"] = _summary_saw(
            released.summary_selection, session, projection
        )
        return publish(path, document_store, selection_proof=selection_proof)

    monkeypatch.setattr(
        publisher, "publish_live_speakers_after_release", observe_release
    )
    _ReleaseOwner(marker, store).complete_postprocessing()

    assert not (session / ".active").exists()
    assert observations["proof"] is not None
    assert observations["events_match"]
    after_release = observations["projection"]
    assert after_release["input_digest"] != before["input_digest"]
    assert (
        after_release["effective_mapping"][
            scope_key("recording-run", "1", "sys", "SPEAKER_00")
        ]["name"]
        == "Avery"
    )
    current = store.load_document(session.name)
    projection = project_recording_document(current)
    assert current.revision == before_doc.revision + 1
    assert (
        current.summary_selection["version_id"]
        == before_doc.summary_selection["version_id"]
    )
    assert current.entry_voice_overrides == before_doc.entry_voice_overrides
    assert current.voice_assignments == before_doc.voice_assignments
    assert (
        current.summary_selection["current_input_digest"] == projection["input_digest"]
    )
    assert not projection["selected_summary_stale"]
    assert current.history[-1].action == "publish_live_speakers"

    native = effective_snapshot_for_document(current, session).to_dict()
    assert not native["selected_summary_stale"]

    journal = session / JOURNAL_FILENAME
    with journal.open("a") as stream:
        stream.write(
            json.dumps(
                {
                    "op": "exclude",
                    "op_id": "post-selection-exclude",
                    "entry_id": "line_0",
                }
            )
            + "\n"
        )
    changed = effective_snapshot_for_document(
        store.load_document(session.name), session
    ).to_dict()
    assert changed["selected_summary_stale"]


def test_preexisting_stale_summary_is_not_rebased_at_release(tmp_path, monkeypatch):
    store, session, marker, _worker, _admission = _selected_active_recording(tmp_path)
    (session / "speakers_segments.json").write_text(
        json.dumps({"segments": {"1": {"SPEAKER_00": "Different Name"}}})
    )
    assert _selected_stale(store, session)
    publish = publisher.publish_live_speakers_after_release
    proofs = []

    def observe_release(path, document_store=None, *, selection_proof=None):
        proofs.append(selection_proof)
        return publish(path, document_store, selection_proof=selection_proof)

    monkeypatch.setattr(
        publisher, "publish_live_speakers_after_release", observe_release
    )
    _ReleaseOwner(marker, store).complete_postprocessing()

    assert proofs == [None]
    assert _selected_stale(store, session)


def test_concurrent_edit_invalidates_release_proof_even_when_events_match(
    tmp_path, monkeypatch
):
    store, session, marker, _worker, _admission = _selected_active_recording(tmp_path)
    publish = publisher.publish_live_speakers_after_release
    observations = {}

    def same_selection_edit_before_release():
        doc = store.load_document(session.name)
        with processing_summary_lease(SimpleNamespace(session_dir=session)):
            store.select_summary_version(
                session.name,
                doc.summary_selection["version_id"],
                expected_revision=doc.revision,
                expected_source_sha256=doc.source_sha256,
                mutation_id="concurrent-summary-reselection",
            )

    marker.before_release = same_selection_edit_before_release

    def observe_release(path, document_store=None, *, selection_proof=None):
        released = store.load_document(session.name)
        observations["proof"] = selection_proof
        observations["events_match"] = _summary_saw(
            released.summary_selection,
            session,
            project_recording_document(released),
        )
        return publish(path, document_store, selection_proof=selection_proof)

    monkeypatch.setattr(
        publisher, "publish_live_speakers_after_release", observe_release
    )
    _ReleaseOwner(marker, store).complete_postprocessing()

    assert observations["proof"] is not None
    assert observations["events_match"]
    assert _selected_stale(store, session)

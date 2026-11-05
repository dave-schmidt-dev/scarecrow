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

    def observe_release(
        path, document_store=None, *, selection_proof=None, require_release_proof=False
    ):
        released = store.load_document(session.name)
        projection = project_recording_document(released)
        observations["proof"] = selection_proof
        observations["projection"] = projection
        observations["events_match"] = _summary_saw(
            released.summary_selection, session, projection
        )
        return publish(
            path,
            document_store,
            selection_proof=selection_proof,
            require_release_proof=require_release_proof,
        )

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


def test_durable_release_proof_retries_after_failure_and_reloads_native_currency(
    tmp_path, monkeypatch, caplog
):
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.recording_live_publication import SelectedSummaryReleaseProof
    from scarecrow.runtime_protocol import CommandName, RuntimeCommand

    store, session, marker, worker, _admission = _selected_active_recording(tmp_path)
    source = (session / "transcript.jsonl").read_bytes()
    journal = (session / JOURNAL_FILENAME).read_bytes()
    audio = (session / "audio_sys.wav").read_bytes()
    initial = store.load_document(session.name)
    original_publish = publisher.publish_live_speakers
    attempts = []
    fail_next = True

    def fail_first_publication(*args, **kwargs):
        nonlocal fail_next
        attempts.append("attempt")
        if fail_next:
            fail_next = False
            raise OSError("synthetic publication interruption")
        return original_publish(*args, **kwargs)

    monkeypatch.setattr(publisher, "publish_live_speakers", fail_first_publication)
    _ReleaseOwner(marker, store).complete_postprocessing()

    assert not (session / ".active").exists()
    assert store.load_document(session.name).revision == initial.revision
    checkpoint = json.loads((session / ".native-pipeline.json").read_text())
    proof = SelectedSummaryReleaseProof.from_payload(
        checkpoint.get("selected_summary_release_proof")
    )
    assert proof is not None
    calls_before_retry = len(worker.llm.calls)
    assert (session / "transcript.jsonl").read_bytes() == source
    assert (session / JOURNAL_FILENAME).read_bytes() == journal
    assert (session / "audio_sys.wav").read_bytes() == audio

    _ReleaseOwner(marker, store).complete_postprocessing()

    assert len(attempts) == 2
    assert len(worker.llm.calls) == calls_before_retry
    reopened_store = RecordingDocumentStore(tmp_path)
    current = reopened_store.load_document(session.name)
    effective = effective_snapshot_for_document(current, session).to_dict()
    assert current.revision == initial.revision + 1
    assert not effective["selected_summary_stale"]
    assert (session / "transcript.jsonl").read_bytes() == source
    assert (session / JOURNAL_FILENAME).read_bytes() == journal
    assert "selected summary comparison unavailable" not in caplog.text

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    refresh_requests = []
    runtime.speaker_summary_refresh.request = lambda *args: refresh_requests.append(
        args
    )
    try:
        current_page = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_DOCUMENT,
                "current-document-page",
                {"session_id": session.name},
            )
        )
        assert current_page.ok
        assert current_page.payload["selected_summary_stale"] is False
        assert refresh_requests == []

        # A later journal change is stale in the effective snapshot and in the
        # actual native document-page DTO after a cold store load.
        with (session / JOURNAL_FILENAME).open("a") as stream:
            stream.write(
                json.dumps(
                    {
                        "op": "label",
                        "op_id": "post-retry-label",
                        "ts": 9.0,
                        "speaker_id": "ls:10",
                        "name": "Later Name",
                    }
                )
                + "\n"
            )
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_DOCUMENT,
                "effective-document-page",
                {"session_id": session.name},
            )
        )
        assert response.ok
        assert response.payload["selected_summary_stale"] is True
        assert len(refresh_requests) == 1
    finally:
        runtime.shutdown()


def test_preexisting_stale_summary_is_not_rebased_at_release(tmp_path, monkeypatch):
    store, session, marker, _worker, _admission = _selected_active_recording(tmp_path)
    (session / "speakers_segments.json").write_text(
        json.dumps({"segments": {"1": {"SPEAKER_00": "Different Name"}}})
    )
    assert effective_snapshot_for_document(
        store.load_document(session.name), session
    ).to_dict()["selected_summary_stale"]
    publish = publisher.publish_live_speakers_after_release
    proofs = []

    def observe_release(
        path, document_store=None, *, selection_proof=None, require_release_proof=False
    ):
        proofs.append(selection_proof)
        return publish(
            path,
            document_store,
            selection_proof=selection_proof,
            require_release_proof=require_release_proof,
        )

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

    def observe_release(
        path, document_store=None, *, selection_proof=None, require_release_proof=False
    ):
        released = store.load_document(session.name)
        observations["proof"] = selection_proof
        observations["events_match"] = _summary_saw(
            released.summary_selection,
            session,
            project_recording_document(released),
        )
        return publish(
            path,
            document_store,
            selection_proof=selection_proof,
            require_release_proof=require_release_proof,
        )

    monkeypatch.setattr(
        publisher, "publish_live_speakers_after_release", observe_release
    )
    _ReleaseOwner(marker, store).complete_postprocessing()

    assert observations["proof"] is not None
    assert observations["events_match"]
    assert _selected_stale(store, session)


def test_currency_reads_only_bound_manifest_and_input(tmp_path, monkeypatch, caplog):
    from scarecrow.summarizer import versions

    store, session, _marker, _worker, _admission = _selected_active_recording(tmp_path)
    doc = store.load_document(session.name)
    projection = effective_snapshot_for_document(doc, session).to_dict()
    selected = doc.summary_selection
    bundle = session / "summary_versions" / selected["version_id"]
    read_regular = versions._read_regular
    paths = []

    def observe(path):
        paths.append(path)
        assert path.parent == bundle
        assert path.name in {"manifest.json", "input.json"}
        return read_regular(path)

    def reject_full_bundle(*_args, **_kwargs):
        raise AssertionError("currency must not load unrelated summary artifacts")

    monkeypatch.setattr(versions, "_read_regular", observe)
    monkeypatch.setattr(versions, "read_summary_version", reject_full_bundle)
    assert _summary_saw(selected, session, projection)
    assert {path.name for path in paths} == {"manifest.json", "input.json"}
    for name in ("manifest.json", "input.json"):
        path = bundle / name
        original = path.read_bytes()
        try:
            path.write_bytes(original + b" ")
            assert not _summary_saw(selected, session, projection)
        finally:
            path.write_bytes(original)
        assert _summary_saw(selected, session, projection)
    assert "selected summary comparison unavailable" not in caplog.text

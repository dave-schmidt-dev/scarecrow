"""Fail-closed guards for successor summary admissions."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from scarecrow.native_runtime.summary_admission import persist_admission
from scarecrow.native_runtime.summary_successor import finalize_speaker_admission
from scarecrow.native_runtime.summary_versions import prepare_pipeline_admission
from scarecrow.recording_document import (
    DocumentRevisionConflictError,
    DocumentSourceConflictError,
)
from scarecrow.summarizer.generation import GenerationAdmission
from scarecrow.summarizer.requests import canonical
from tests.test_summary_requests import synthetic


def _speaker_drift(tmp_path):
    store, session, job = synthetic(tmp_path)
    (session / "speakers_segments.json").write_text(json.dumps({"segments": {}}))
    admission = prepare_pipeline_admission(
        store, SimpleNamespace(session_dir=session), job, context_budget=4096
    )
    checkpoint_path = session / ".native-pipeline.json"
    checkpoint = json.loads(checkpoint_path.read_text())
    checkpoint["completed"] = ["diarize", "speaker_review"]
    checkpoint_path.write_text(json.dumps(checkpoint))
    (session / "speakers_segments.json").write_text(
        json.dumps({"segments": {"1": {"SPEAKER_00": "Reviewed Name"}}})
    )
    return store, session, admission, checkpoint_path, checkpoint


def _saved_split_admission(tmp_path):
    store, session, job = synthetic(tmp_path)
    event = {
        "type": "transcript",
        "text": "Alice was here. Bob joined.",
        "source": "sys",
        "run_id": "run-1",
        "segment_id": "1",
        "cluster_label": "cluster-a",
        "membership_proven": True,
    }
    (session / "transcript.jsonl").write_text(json.dumps(event) + "\n")
    (session / "speakers_segments.json").write_text(json.dumps({"segments": {}}))
    admission = prepare_pipeline_admission(
        store, SimpleNamespace(session_dir=session), job, context_budget=4096
    )
    checkpoint_path = session / ".native-pipeline.json"
    checkpoint = json.loads(checkpoint_path.read_text())
    checkpoint["completed"] = ["diarize", "speaker_review"]
    checkpoint_path.write_text(json.dumps(checkpoint))
    doc = store.load_document(session.name)
    store.save_speaker_splits(
        session.name,
        items=[
            {
                "entry_id": doc.entries[0].entry_id,
                "expected_digest": doc.entries[0].source_digest,
                "at_words": [3],
                "speakers": ["Alice", "Bob"],
            }
        ],
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="saved-review-split",
    )
    return store, session, admission


def _voice_assignment_admission(tmp_path):
    """Freeze a summary after one reviewed mapping, with another scope ready."""
    store, session, job = synthetic(tmp_path)
    events = [
        {
            "type": "transcript",
            "text": "First speaker",
            "source": "sys",
            "run_id": "run-1",
            "segment_id": "1",
            "cluster_label": "cluster-a",
            "membership_proven": True,
        },
        {
            "type": "transcript",
            "text": "Second speaker",
            "source": "sys",
            "run_id": "run-1",
            "segment_id": "1",
            "cluster_label": "cluster-b",
            "membership_proven": True,
        },
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    (session / "speakers_segments.json").write_text(json.dumps({"segments": {}}))
    doc = store.load_document(session.name)
    store.recording_voice_assign(
        session.name,
        run_id="run-1",
        segment_id="1",
        source="sys",
        cluster_label="cluster-a",
        name="Initial Name",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="initial-reviewed-assignment",
    )
    admission = prepare_pipeline_admission(
        store, SimpleNamespace(session_dir=session), job, context_budget=4096
    )
    checkpoint_path = session / ".native-pipeline.json"
    checkpoint = json.loads(checkpoint_path.read_text())
    checkpoint["completed"] = ["diarize", "speaker_review"]
    checkpoint_path.write_text(json.dumps(checkpoint))
    return store, session, admission


@pytest.mark.parametrize(
    ("field", "error"),
    [
        ("revision", DocumentRevisionConflictError),
        ("source_sha256", DocumentSourceConflictError),
    ],
)
def test_speaker_mapping_drift_does_not_absorb_document_edits(
    tmp_path, monkeypatch, field, error
):
    store, session, admission, *_ = _speaker_drift(tmp_path)
    load_document = store.load_document

    def edited_document(*args, **kwargs):
        document = load_document(*args, **kwargs)
        replacement = document.revision + 1 if field == "revision" else "0" * 64
        return replace(document, **{field: replacement})

    monkeypatch.setattr(store, "load_document", edited_document)
    with pytest.raises(error):
        finalize_speaker_admission(store, session.name, admission)


def test_successor_rejects_mismatched_checkpoint_admission(tmp_path):
    store, session, admission, checkpoint_path, checkpoint = _speaker_drift(tmp_path)
    checkpoint["admission"] = {
        "admission_id": "unrelated-admission",
        "admission_digest": "0" * 64,
    }
    checkpoint_path.write_text(json.dumps(checkpoint))

    with pytest.raises(ValueError, match="summary_admission_checkpoint_changed"):
        finalize_speaker_admission(store, session.name, admission)


def test_successor_fails_closed_for_legacy_connected_source_without_context(
    tmp_path, monkeypatch
):
    store, session, admission, checkpoint_path, checkpoint = _speaker_drift(tmp_path)
    value = admission.to_dict()
    value["admission_id"] = "legacy-connected-source"
    value["rich_transcript"]["connected_sources"] = [{"source_id": "legacy-source"}]
    value.pop("rich_context", None)
    legacy_admission = GenerationAdmission(canonical(value))
    checkpoint["admission"] = persist_admission(store, legacy_admission)
    checkpoint_path.write_text(json.dumps(checkpoint))
    monkeypatch.setattr(
        "scarecrow.native_runtime.summary_successor._admit_generation",
        lambda *_args, **_kwargs: pytest.fail("legacy context must not be rebuilt"),
    )

    with pytest.raises(ValueError, match="frozen_rich_context_unavailable"):
        finalize_speaker_admission(store, session.name, legacy_admission)


def test_successor_requires_matching_session_argument(tmp_path):
    store, _session, admission, *_ = _speaker_drift(tmp_path)

    with pytest.raises(ValueError, match="summary_admission_session_mismatch"):
        finalize_speaker_admission(store, "different-session", admission)


def test_successor_rebuilds_frozen_summary_after_saved_split(tmp_path):
    store, session, admission = _saved_split_admission(tmp_path)
    successor = finalize_speaker_admission(store, session.name, admission)
    value = successor.to_dict()
    assert value["admission_id"] != admission.to_dict()["admission_id"]
    assert value["expected_revision"] == 1
    rows = value["snapshot"]["effective_transcript"]
    assert [row["text"] for row in rows] == ["Alice was here.", " Bob joined."]
    assert all(row["parent_entry_id"] == rows[0]["parent_entry_id"] for row in rows)
    citations = value["rich_transcript"]["sources"]
    assert len(citations) == 2
    assert all(row["entry_id"] == rows[0]["parent_entry_id"] for row in citations)
    assert all(row["projection"] == "original" for row in citations)


def test_unchanged_speaker_review_retains_the_original_admission(tmp_path):
    store, session, job = synthetic(tmp_path)
    admission = prepare_pipeline_admission(
        store, SimpleNamespace(session_dir=session), job, context_budget=4096
    )
    before = (session / "transcript.jsonl").read_bytes()

    assert finalize_speaker_admission(store, session.name, admission) is admission
    assert (session / "transcript.jsonl").read_bytes() == before


def test_successor_accepts_reviewed_reassignment_of_existing_mapping(tmp_path):
    from scarecrow.recording_document_projection import scope_key

    store, session, admission = _voice_assignment_admission(tmp_path)
    doc = store.load_document(session.name)
    store.recording_voice_assign(
        session.name,
        run_id="run-1",
        segment_id="1",
        source="sys",
        cluster_label="cluster-a",
        name="Corrected Name",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="reviewed-mapping-correction",
    )

    successor = finalize_speaker_admission(store, session.name, admission)
    snapshot = successor.to_dict()["snapshot"]
    key = scope_key("run-1", "1", "sys", "cluster-a")
    assert snapshot["effective_mapping"][key]["name"] == "Corrected Name"


def test_reconfirming_an_unchanged_saved_voice_preserves_admission(tmp_path):
    store, session, admission = _voice_assignment_admission(tmp_path)
    doc = store.load_document(session.name)
    store.recording_voice_assign(
        session.name,
        run_id="run-1",
        segment_id="1",
        source="sys",
        cluster_label="cluster-a",
        name="Initial Name",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="reconfirm-existing-human-name",
    )
    assert store.load_document(session.name).revision == doc.revision + 1
    assert finalize_speaker_admission(store, session.name, admission) is admission


def test_successor_preserves_live_split_rows_during_reviewed_reassignment(tmp_path):
    from scarecrow.summarizer.stored_snapshot import expand_snapshot

    store, session, job = synthetic(tmp_path)
    events = [
        {
            "type": "transcript",
            "text": "One  two three four.",
            "source": "mic",
            "elapsed": 1.0,
            "words": [
                [i, i + 0.3, word]
                for i, word in enumerate(["One", "two", "three", "four."])
            ],
        },
        {
            "type": "transcript",
            "text": "I agree with that.",
            "source": "sys",
            "elapsed": 2.0,
            "run_id": "run-1",
            "segment_id": "1",
            "cluster_label": "cluster-a",
            "membership_proven": True,
        },
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    (session / "speaker_ops.jsonl").write_text(
        "".join(
            json.dumps(op) + "\n"
            for op in [
                {
                    "op": "detect",
                    "op_id": "live-detect",
                    "ts": 1.0,
                    "entry_id": "line_0",
                    "speaker_id": "ls:90",
                    "name": "Library Lee",
                    "confidence": 0.9,
                },
                {
                    "op": "split",
                    "op_id": "live-split",
                    "ts": 2.0,
                    "entry_id": "line_0",
                    "at_words": [2],
                },
            ]
        )
    )
    admission = prepare_pipeline_admission(
        store, SimpleNamespace(session_dir=session), job, context_budget=4096
    )
    checkpoint_path = session / ".native-pipeline.json"
    checkpoint = json.loads(checkpoint_path.read_text())
    checkpoint["completed"] = ["diarize", "speaker_review"]
    checkpoint_path.write_text(json.dumps(checkpoint))
    previous = expand_snapshot(admission.to_dict()["snapshot"])
    previous_rows = previous["effective_transcript"]
    assert [row["entry_id"] for row in previous_rows[:2]] == [
        "line_0~1",
        "line_0~2",
    ]
    assert all(row.get("speaker_auto") is True for row in previous_rows[:2])
    assert all("source_start" not in row for row in previous_rows[:2])

    doc = store.load_document(session.name)
    store.recording_voice_assign(
        session.name,
        run_id="run-1",
        segment_id="1",
        source="sys",
        cluster_label="cluster-a",
        name="Reviewed Name",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="review-live-split-other-turn",
    )
    successor = finalize_speaker_admission(store, session.name, admission)
    current_rows = expand_snapshot(successor.to_dict()["snapshot"])[
        "effective_transcript"
    ]
    assert [row["entry_id"] for row in current_rows[:2]] == [
        "line_0~1",
        "line_0~2",
    ]
    assert [row["speaker"] for row in current_rows[:2]] == [
        "Library Lee",
        "Library Lee",
    ]
    assert all(row.get("speaker_auto") is True for row in current_rows[:2])
    assert current_rows[2]["speaker"] == "Reviewed Name"


def test_successor_rejects_mapping_rewrite_outside_reviewed_scope(
    tmp_path, monkeypatch
):
    from scarecrow import recording_effective_snapshot
    from scarecrow.recording_document_projection import scope_key

    store, session, admission = _voice_assignment_admission(tmp_path)
    doc = store.load_document(session.name)
    store.recording_voice_assign(
        session.name,
        run_id="run-1",
        segment_id="1",
        source="sys",
        cluster_label="cluster-b",
        name="Reviewed Other Scope",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="reviewed-different-scope",
    )
    original_snapshot = recording_effective_snapshot.effective_snapshot_for_document

    def altered_projection(current_doc, address):
        projection = original_snapshot(current_doc, address).to_dict()
        key = scope_key("run-1", "1", "sys", "cluster-a")
        projection["effective_mapping"][key]["name"] = "Unreviewed Rewrite"
        return SimpleNamespace(to_dict=lambda: projection)

    monkeypatch.setattr(
        recording_effective_snapshot,
        "effective_snapshot_for_document",
        altered_projection,
    )
    with pytest.raises(ValueError, match="summary_input_changed_after_speaker_review"):
        finalize_speaker_admission(store, session.name, admission)


def test_successor_rejects_unrelated_edit_after_saved_split(tmp_path):
    store, session, admission = _saved_split_admission(tmp_path)
    current = store.load_document(session.name)
    store.apply_edits(
        session.name,
        edits=[{"entry_id": "unrelated-note", "entry_type": "note", "text": "later"}],
        mutation_id="unrelated-after-split",
        expected_revision=current.revision,
        expected_source_sha256=current.source_sha256,
    )
    with pytest.raises(DocumentRevisionConflictError, match="unrelated or unretained"):
        finalize_speaker_admission(store, session.name, admission)


def test_successor_rejects_concurrent_revision_after_saved_split(tmp_path, monkeypatch):
    store, session, admission = _saved_split_admission(tmp_path)
    load_document = store.load_document

    def concurrent_document(*args, **kwargs):
        document = load_document(*args, **kwargs)
        return replace(document, revision=document.revision + 1)

    monkeypatch.setattr(store, "load_document", concurrent_document)
    with pytest.raises(DocumentRevisionConflictError, match="unrelated or unretained"):
        finalize_speaker_admission(store, session.name, admission)


def _audio_import_membership_admission(tmp_path):
    from scarecrow.diarizer import save_segment_overrides
    from scarecrow.native_runtime.summary_admission import (
        prepare_pipeline_admission,
    )
    from scarecrow.recording_document_store import RecordingDocumentStore
    from scarecrow.session_layout import NATIVE_PIPELINE, diarization_path
    from scarecrow.summarizer.stored_snapshot import expand_snapshot
    from tests._audio_import_fixtures import seed_import

    import_root = tmp_path / "imports"
    import_root.mkdir()
    session = seed_import(import_root)
    summary_root = tmp_path / "summary-fixture"
    summary_root.mkdir()
    _fixture_store, _fixture_session, job = synthetic(summary_root)
    store = RecordingDocumentStore(import_root)
    admission = prepare_pipeline_admission(
        store, SimpleNamespace(session_dir=session), job, context_budget=4096
    )
    previous = expand_snapshot(admission.to_dict()["snapshot"])
    assert not store.load_document(session.name).entries[1].membership_proven

    receipt = json.loads((session / "audio_import.json").read_text())
    diarization_path(session, "sys", 1).write_text(
        json.dumps(
            {
                "version": 1,
                "run_id": "import-diarization-run",
                "channel": "sys",
                "segment": 1,
                "audio_sha256": receipt["audio_sha256"],
                "segments": [{"start": 0.0, "end": 2.0, "speaker": "SPEAKER_00"}],
            }
        )
    )
    save_segment_overrides(session, {"1": {"SPEAKER_00": "Alex"}})
    checkpoint_path = NATIVE_PIPELINE.at(session)
    checkpoint = json.loads(checkpoint_path.read_text())
    checkpoint["completed"] = ["diarize", "speaker_review"]
    checkpoint_path.write_text(json.dumps(checkpoint))
    return store, session, admission, previous


def test_successor_accepts_receipt_proven_import_membership_and_name(tmp_path):
    from scarecrow.summarizer.stored_snapshot import expand_snapshot

    store, session, admission, previous = _audio_import_membership_admission(tmp_path)
    current = store.load_document(session.name)
    assert current.entries[1].membership_proven
    successor = finalize_speaker_admission(store, session.name, admission)
    snapshot = successor.to_dict()["snapshot"]
    transcript = expand_snapshot(snapshot)["effective_transcript"]
    assert transcript[0]["speaker"] == "Alex"
    assert snapshot["source_digest"] == previous["source_digest"]


def test_successor_rejects_import_membership_outside_verified_audio_scope(
    tmp_path, monkeypatch
):
    from scarecrow import recording_effective_snapshot

    store, session, admission, _previous = _audio_import_membership_admission(tmp_path)
    original_snapshot = recording_effective_snapshot.effective_snapshot_for_document

    def altered_projection(doc, address):
        projection = original_snapshot(doc, address).to_dict()
        transcript = next(
            row for row in projection["entries"] if row["entry_type"] == "transcript"
        )
        transcript["run_id"] = "unverified-run"
        return SimpleNamespace(to_dict=lambda: projection)

    monkeypatch.setattr(
        recording_effective_snapshot,
        "effective_snapshot_for_document",
        altered_projection,
    )
    with pytest.raises(ValueError, match="summary_input_changed_after_speaker_review"):
        finalize_speaker_admission(store, session.name, admission)

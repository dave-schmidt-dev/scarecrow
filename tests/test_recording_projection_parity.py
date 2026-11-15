"""Native, snapshot, labels and summary share exactly one projection."""

import json

from scarecrow.diarizer.labels import label_events
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.recording_document_projection import project_recording_document
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from scarecrow.summarizer.events import _apply_speaker_labels, _extract_participants


def test_consumer_projection_and_human_precedence(tmp_path):
    session = tmp_path / "synthetic"
    session.mkdir()
    event = {
        "type": "transcript",
        "text": "fixture",
        "source": "sys",
        "speaker": "machine",
        "run_id": "run",
        "segment_id": "1",
        "cluster_label": "SPEAKER_00",
        "membership_proven": True,
    }
    (session / "transcript.jsonl").write_text(json.dumps(event) + "\n")
    (session / "speakers_segments.json").write_text(
        json.dumps({"version": 1, "segments": {"1": {"SPEAKER_00": "legacy"}}})
    )
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document("synthetic")
    store.recording_voice_assign(
        "synthetic",
        run_id="run",
        segment_id="1",
        source="sys",
        cluster_label="SPEAKER_00",
        name="Human",
        mutation_id="assign",
        expected_revision=0,
        expected_source_sha256=doc.source_sha256,
    )
    projection = project_recording_document(store.load_document("synthetic"))
    voices = store.recording_voice_read("synthetic")
    snapshot = store.snapshot_for_job("synthetic", 1)
    assert (
        voices["mapping_digest"]
        == projection["mapping_digest"]
        == snapshot["mapping_digest"]
    )
    assert voices["projection_digest"] == snapshot.projection_digest
    for labeled in (
        label_events([event], session, 1, 0),
        _apply_speaker_labels([event], session, 1),
    ):
        assert labeled[0]["speaker"] == "Human"
        assert labeled[0]["_recording_projection_digest"] == snapshot.projection_digest
        assert _extract_participants(labeled) == ["Human"]


def test_canonical_voice_commands_and_snapshot_metadata(tmp_path):
    session = tmp_path / "synthetic"
    session.mkdir()
    event = {
        "type": "transcript",
        "text": "fixture",
        "source": "sys",
        "run_id": "run",
        "segment_id": "1",
        "cluster_label": "A",
        "membership_proven": True,
    }
    (session / "transcript.jsonl").write_text(json.dumps(event) + "\n")
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        doc = runtime.document_store.load_document("synthetic")
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_VOICE_ASSIGN,
                request_id="assign",
                payload={
                    "recording_id": "synthetic",
                    "run_id": "run",
                    "segment_id": "1",
                    "source": "sys",
                    "cluster_label": "A",
                    "name": "Human",
                    "expected_revision": 0,
                    "expected_source_sha256": doc.source_sha256,
                    "mutation_id": "human",
                },
            )
        )
        assert response.ok
        read = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_VOICE_READ,
                request_id="read",
                payload={"recording_id": "synthetic"},
            )
        )
        snapshot = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_SNAPSHOT,
                request_id="snapshot",
                payload={"recording_id": "synthetic", "expected_revision": 1},
            )
        )
        assert read.ok and snapshot.ok
        assert read.payload["schema"] == "recording_voices_v1"
        assert (
            read.payload["projection_digest"] == snapshot.payload["projection_digest"]
        )
        # The bridge reply carries only the snapshot identity; jobs read the body
        # in Python, where the assignment must show under the same projection.
        assert "effective_transcript" not in snapshot.payload
        job_snapshot = runtime.document_store.snapshot_for_job("synthetic", 1)
        assert job_snapshot.projection_digest == snapshot.payload["projection_digest"]
        assert job_snapshot["effective_transcript"][0]["speaker"] == "Human"
        page = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_DOCUMENT,
                request_id="page",
                payload={"session_id": "synthetic"},
            )
        )
        assert page.payload["input_digest"] == snapshot.payload["input_digest"]
        assert page.payload["selected_summary_version_id"] is None
        assert page.payload["selected_summary_stale"] is False
    finally:
        runtime.shutdown()


def test_legacy_display_is_shared_but_never_confident_membership(tmp_path):
    session = tmp_path / "legacy"
    session.mkdir()
    event = {
        "type": "transcript",
        "text": "elapsed-only gap",
        "source": "sys",
        "elapsed": 2,
    }
    (session / "transcript.jsonl").write_text(json.dumps(event) + "\n")
    (session / "diarization_sys.json").write_text(
        json.dumps(
            {"channel": "sys", "segments": [{"start": 0, "end": 1, "speaker": "A"}]}
        )
    )
    (session / "speakers.json").write_text(json.dumps({"mappings": {"A": "Legacy"}}))
    store = RecordingDocumentStore(tmp_path)
    snapshot = store.snapshot_for_job("legacy", 0)
    assert snapshot["effective_transcript"][0]["speaker"] == "Legacy"
    assert snapshot["effective_transcript"][0]["run_id"] is None
    assert snapshot["effective_transcript"][0]["membership_proven"] is False
    assert label_events([event], session, 1, 0)[0]["speaker"] == "Legacy"
    assert all(
        value["provenance"] == "legacy_unknown"
        for value in snapshot["effective_mapping"].values()
    )


def test_selected_generated_version_matches_native_canonical_snapshot(tmp_path):
    from scarecrow.summarizer.generation import (
        admit_generation,
        generate_summary_version,
    )
    from tests.test_summary_requests import (
        ExistingOwner,
        FakeCompletion,
        fake_pdf,
        synthetic,
    )

    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, session.name, 0, job, admission_id="parity-version", context_budget=4096
    )
    version = generate_summary_version(
        store,
        admission,
        owner=ExistingOwner(FakeCompletion()),
        select=True,
        pdf_adapter=fake_pdf,
    ).version
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_SNAPSHOT,
                "snapshot",
                payload={"recording_id": session.name, "expected_revision": 1},
            )
        )
        assert response.ok
        assert response.payload["input_digest"] == version.manifest["input_digest"]
        assert response.payload["selected_summary_version_id"] == version.version_id
    finally:
        runtime.shutdown()

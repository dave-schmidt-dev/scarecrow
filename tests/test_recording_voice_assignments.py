"""Synthetic scoped decisions against the actual compacted schema-2 store."""

import json
from pathlib import Path

import pytest

from scarecrow.recording_document import (
    DocumentConflictError,
    DocumentRevisionConflictError,
    DocumentSourceConflictError,
    DocumentValidationError,
)
from scarecrow.recording_document_store import RecordingDocumentStore


def seed(root: Path, name: str = "recording"):
    session = root / name
    session.mkdir()
    events = [
        {
            "type": "transcript",
            "text": "synthetic proven",
            "speaker": "base",
            "source": "sys",
            "run_id": "run-A",
            "segment_id": "1",
            "cluster_label": "SPEAKER_00",
            "membership_proven": True,
        },
        {
            "type": "transcript",
            "text": "synthetic ambiguous",
            "speaker": "unresolved",
            "source": "sys",
            "run_id": "run-A",
            "segment_id": "1",
            "cluster_label": "SPEAKER_00",
            "elapsed": 1.2,
        },
        {
            "type": "transcript",
            "text": "other segment",
            "speaker": "other",
            "source": "sys",
            "run_id": "run-A",
            "segment_id": "2",
            "cluster_label": "SPEAKER_00",
            "membership_proven": True,
        },
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(v) + "\n" for v in events)
    )
    (session / "summary.md").write_text("Synthetic original summary")
    return RecordingDocumentStore(root), session, events


def assign(store, *, recording="recording", **kwargs):
    doc = store.load_document(recording)
    values = dict(
        run_id="run-A",
        segment_id="1",
        source="sys",
        cluster_label="SPEAKER_00",
        name="Owner",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="voice-1",
    )
    values.update(kwargs)
    return store.recording_voice_assign(recording, **values)


def test_scopes_restart_retry_collision_and_undo(tmp_path):
    store, session, _ = seed(tmp_path)
    other_store, other, _ = seed(tmp_path, "other")
    before = (session / "transcript.jsonl").read_bytes()
    other_before = (other / "transcript.jsonl").read_bytes()
    receipt = assign(store, remember=False, library_person_id="opaque-future-id")
    restarted = RecordingDocumentStore(tmp_path)
    doc = restarted.load_document("recording")
    assert [v.speaker for v in doc.entries] == ["Owner", "unresolved", "other"]
    assert (
        assign(
            restarted,
            expected_revision=0,
            remember=False,
            library_person_id="opaque-future-id",
        )
        == receipt
    )
    with pytest.raises(DocumentConflictError, match="collision"):
        assign(restarted, name="different")
    with pytest.raises(DocumentRevisionConflictError):
        assign(restarted, mutation_id="stale", expected_revision=0)
    restarted.update_machine_state("recording", {"suggested_name": "machine"})
    assert restarted.load_document("recording").entries[0].speaker == "Owner"
    restarted.undo(
        "recording",
        mutation_id="undo",
        expected_revision=1,
        expected_source_sha256=doc.source_sha256,
    )
    assert restarted.load_document("recording").entries[0].speaker == "base"
    assert other_store.load_document("other").revision == 0
    assert (session / "transcript.jsonl").read_bytes() == before
    assert (other / "transcript.jsonl").read_bytes() == other_before


@pytest.mark.parametrize(
    "scope",
    [
        {"run_id": "foreign"},
        {"segment_id": "3"},
        {"source": "mic"},
        {"cluster_label": "foreign"},
    ],
)
def test_foreign_scope_rejects_without_sidecar(tmp_path, scope):
    store, session, _ = seed(tmp_path)
    with pytest.raises(DocumentValidationError):
        assign(store, **scope)
    assert not (session / "recording_document.json").exists()


def test_source_guard_and_whole_entry_confirmation(tmp_path):
    store, session, _ = seed(tmp_path)
    with pytest.raises(DocumentSourceConflictError):
        assign(store, expected_source_sha256="0" * 64)
    with pytest.raises(DocumentValidationError, match="confirmation"):
        assign(store, entry_id="line_1")
    assign(store, entry_id="line_1", confirm_whole_entry=True)
    doc = store.load_document("recording")
    assert [e.speaker for e in doc.entries] == ["base", "Owner", "other"]
    assert doc.entries[1].membership_proven is False
    assert (session / "summary.md").read_text() == "Synthetic original summary"


def test_assignment_retains_real_compaction_horizon(tmp_path):
    store, _, _ = seed(tmp_path)
    for i in range(105):
        assign(store, mutation_id=f"voice-{i}", name=f"human-{i}")
    doc = store.load_document("recording")
    assert doc.revision == 105 and doc.base_revision == 5
    assert len(doc.history) == 100 and doc.entries[0].speaker == "human-104"
    store.undo(
        "recording",
        mutation_id="undo-last",
        expected_revision=105,
        expected_source_sha256=doc.source_sha256,
    )
    assert store.load_document("recording").entries[0].speaker == "human-103"


def test_foreign_receipt_cannot_be_reused_through_legacy_edit(tmp_path):
    store, _, _ = seed(tmp_path)
    assign(store)
    doc = store.load_document("recording")
    entry = doc.entries[0]
    with pytest.raises(DocumentConflictError, match="collision"):
        store.apply_edits(
            "recording",
            mutation_id="voice-1",
            expected_revision=1,
            expected_source_sha256=doc.source_sha256,
            edits=[
                {
                    "entry_id": entry.entry_id,
                    "expected_digest": entry.source_digest,
                    "text": "different intent",
                }
            ],
        )


def test_unknown_future_metadata_stays_corrupt_and_unchanged(tmp_path):
    from scarecrow.recording_document import DocumentCorruptError

    store, session, _ = seed(tmp_path)
    assign(store)
    path = session / "recording_document.json"
    data = json.loads(path.read_text())
    data["corrections"]["__recording_voices_v1__"]["metadata_version"] = 999
    path.write_text(json.dumps(data))
    before = path.read_bytes()
    with pytest.raises(DocumentCorruptError):
        store.load_document("recording")
    assert path.read_bytes() == before


def test_identical_source_cannot_borrow_foreign_recording_assignments(tmp_path):
    store, session, _ = seed(tmp_path)
    _, other, _ = seed(tmp_path, "other")
    assign(store)
    (other / "recording_document.json").write_bytes(
        (session / "recording_document.json").read_bytes()
    )
    with pytest.raises(DocumentSourceConflictError, match="foreign voice"):
        store.load_document("other")


def test_roster_view_names_unbound_placeholders_as_automatic(tmp_path):
    from types import SimpleNamespace

    from scarecrow.live_speaker_roster import placeholder_id
    from scarecrow.recording_voice_assignments import live_journal_view

    entries = [SimpleNamespace(entry_id="e1", source="sys", entry_type="transcript")]
    roster = {
        "op": "roster",
        "members": [
            {"id": "ls:1", "name": "Avery", "home": "sys"},
            {"id": "ls:2", "name": "Blake", "home": "sys"},
        ],
    }
    detect = {
        "op": "detect",
        "entry_id": "e1",
        "speaker_id": placeholder_id("sys", 3),
        "cluster": "c:sys:3",
    }
    view = live_journal_view([roster, detect], entries)
    assert view.names == {"e1": ("Speaker 1", True)}
    assert view.attendees == ("Avery", "Blake")


def test_roster_child_pick_is_not_published_as_parent_override(tmp_path):
    from scarecrow.live_speaker_labels import append_ops
    from scarecrow.live_speaker_roster import roster_op_from_names
    from scarecrow.recording_voice_assignments import publish_live_speakers

    store, session, events = seed(tmp_path)
    events[1]["words"] = [[0.0, 0.5, "synthetic"], [0.5, 1.2, "ambiguous"]]
    transcript_path = session / "transcript.jsonl"
    transcript_path.write_text("".join(json.dumps(event) + "\n" for event in events))
    transcript_before = transcript_path.read_bytes()
    doc_before = store.load_document("recording")
    parent = doc_before.entries[1].entry_id
    child = f"{parent}~2"

    append_ops(
        session,
        [
            roster_op_from_names([("Avery", "sys"), ("Blake", "sys")], []),
            {"op": "split", "entry_id": parent, "at_words": [1]},
            {
                "op": "assign",
                "entry_id": child,
                "speaker_id": "ls:2",
                "scope": "turn",
            },
        ],
    )

    receipt = publish_live_speakers(store, "recording", session_dir=session)

    doc_after = store.load_document("recording")
    assert receipt is not None
    assert parent not in doc_after.entry_voice_overrides
    assert all("~" not in entry.entry_id for entry in doc_after.entries)
    retained_parent = next(
        entry for entry in doc_after.entries if entry.entry_id == parent
    )
    assert retained_parent.text == "synthetic ambiguous"
    assert retained_parent.source == "sys" and retained_parent.elapsed == 1.2
    assert transcript_path.read_bytes() == transcript_before


def test_roster_publication_keeps_placeholder_out_of_final_names(tmp_path):
    from scarecrow.live_speaker_labels import append_ops
    from scarecrow.live_speaker_roster import placeholder_id, roster_op_from_names
    from scarecrow.recording_document_projection import project_recording_document
    from scarecrow.recording_voice_assignments import publish_live_speakers

    store, session, events = seed(tmp_path)
    events[0]["source"] = "mic"
    events[1]["speaker"] = "Final diarization name"
    transcript_path = session / "transcript.jsonl"
    transcript_path.write_text("".join(json.dumps(event) + "\n" for event in events))
    doc = store.load_document("recording")
    human_entry, placeholder_entry = doc.entries[:2]
    assign(
        store,
        entry_id=human_entry.entry_id,
        source="mic",
        name="Human decision",
        confirm_whole_entry=True,
    )
    transcript_before = transcript_path.read_bytes()

    append_ops(
        session,
        [
            roster_op_from_names([("Avery", "mic"), ("Blake", "sys")], []),
            {
                "op": "detect",
                "entry_id": placeholder_entry.entry_id,
                "speaker_id": placeholder_id("sys", 3),
                "cluster": "cluster:sys:3",
                "confidence": 0.8,
            },
            {
                "op": "detect",
                "entry_id": doc.entries[2].entry_id,
                "speaker_id": placeholder_id("sys", 4),
                "cluster": "cluster:sys:4",
                "confidence": 0.8,
            },
            {
                "op": "bind",
                "source": "sys",
                "cluster": "cluster:sys:4",
                "member": "ls:2",
                "by": "auto",
            },
        ],
    )
    publish_live_speakers(store, "recording", session_dir=session)

    published = store.load_document("recording")
    projection = project_recording_document(published)
    names = {entry["entry_id"]: entry["speaker"] for entry in projection["entries"]}
    assert names[placeholder_entry.entry_id] == "Final diarization name"
    assert placeholder_entry.entry_id not in published.roster_names["entries"]
    assert set(published.roster_names["members"]) == {"Avery", "Blake"}
    assert names[human_entry.entry_id] == "Human decision"
    assert published.entry_voice_overrides[human_entry.entry_id]["name"] == (
        "Human decision"
    )
    assert placeholder_entry.entry_id not in published.entry_voice_overrides
    assert transcript_path.read_bytes() == transcript_before


def test_live_detect_is_not_human_and_loses_to_human_cluster_across_consumers(tmp_path):
    from scarecrow.diarizer.labels import label_events
    from scarecrow.live_speaker_labels import append_ops
    from scarecrow.recording_document_projection import (
        project_events,
        project_recording_document,
    )
    from scarecrow.recording_voice_assignments import (
        corrected_origins,
        publish_live_speakers,
    )
    from scarecrow.summarizer.generation import summary_events

    store, session, events = seed(tmp_path)
    append_ops(
        session,
        [
            {
                "op": "detect",
                "entry_id": "line_0",
                "speaker_id": "ls:1",
                "name": "Automatic Name",
                "confidence": 0.9,
            }
        ],
    )
    publish_live_speakers(store, "recording", session_dir=session)
    projected = project_recording_document(store.load_document("recording"))
    assert projected["entry_voice_overrides"]["line_0"]["provenance"] == "live_detect"
    assert not corrected_origins(projected)
    raw = (session / "transcript.jsonl").read_bytes()
    for consumer in (
        project_events(events, projected),
        label_events(events, session, 1, 0),
        summary_events(raw, projected, session),
    ):
        assert consumer[0]["speaker"] == "Automatic Name"
        assert consumer[0]["_human_voice_override"] is False
        assert consumer[0]["speaker_auto"] is True
    assign(store, mutation_id="human-cluster", name="Explicit Human")
    projected = project_recording_document(store.load_document("recording"))
    for consumer in (
        project_events(events, projected),
        label_events(events, session, 1, 0),
        summary_events(raw, projected, session),
    ):
        assert consumer[0]["speaker"] == "Explicit Human"
        assert consumer[0]["_human_voice_override"] is True
        assert not consumer[0].get("speaker_auto")
    # Re-publishing a newer automatic journal must not replace human authority.
    append_ops(
        session,
        [
            {
                "op": "detect",
                "entry_id": "line_0",
                "speaker_id": "ls:2",
                "name": "New Guess",
                "confidence": 0.9,
            }
        ],
    )
    publish_live_speakers(store, "recording", session_dir=session)
    assert store.load_document("recording").entries[0].speaker == "Explicit Human"

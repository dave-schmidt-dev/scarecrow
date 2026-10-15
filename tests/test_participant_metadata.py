"""Synthetic participant metadata guards, durable organization and Undo."""

import json
import uuid

import pytest

from scarecrow.live_speaker_labels import append_op, fold, read_ops, validate_op
from scarecrow.live_speaker_metadata_ops import require_metadata_links
from scarecrow.participant_metadata import validate_metadata
from scarecrow.recording_document import DocumentValidationError, compute_digest
from scarecrow.recording_document_projection import project_recording_document
from scarecrow.recording_document_store import RecordingDocumentStore


def setup_recording(tmp_path):
    session = tmp_path / "synthetic"
    session.mkdir()
    note = 'mic:"Alice" sys:"Bob"'
    session.joinpath("transcript.jsonl").write_text(
        json.dumps({"type": "note", "tag": "SPEAKERS", "text": note}) + "\n"
    )
    roster = append_op(
        session,
        {
            "op": "roster",
            "members": [
                {"id": "ls:1", "name": "Alice", "home": "mic"},
                {"id": "ls:2", "name": "Bob", "home": "sys"},
            ],
        },
        entries=[],
    )
    value = {
        "version": 1,
        "note_sha256": compute_digest(note),
        "roster_revision": roster["op_id"],
        "participants": [
            {
                "participant_id": str(uuid.uuid4()),
                "revision": 0,
                "member_id": "ls:1",
                "name": "Alice",
                "home": "mic",
                "organization": "Example",
                "organizationRole": "internal",
            }
        ],
    }
    return session, value


@pytest.mark.parametrize(
    "field,value",
    [
        ("organization", "two\nlines"),
        ("organization", "x" * 81),
        *[
            ("organization", "two" + separator + "lines")
            for separator in "\x00\v\f\x85\u2028\u2029"
        ],
        ("organizationRole", "partner"),
        ("home", "unknown"),
        ("revision", True),
    ],
)
def test_invalid_metadata(tmp_path, field, value):
    _, metadata = setup_recording(tmp_path)
    metadata["participants"][0][field] = value
    with pytest.raises(ValueError):
        validate_metadata(metadata)


def test_one_line_organization_allows_non_newline_unicode_format(tmp_path):
    _, metadata = setup_recording(tmp_path)
    metadata["participants"][0]["organization"] = "Example\u200d Team"
    assert (
        validate_metadata(metadata)["participants"][0]["organization"]
        == "Example\u200d Team"
    )


def test_org_operation_does_not_replace_roster_or_bind(tmp_path):
    session, metadata = setup_recording(tmp_path)
    ops, _ = read_ops(session)
    before = fold(ops, [])
    operation = {"op": "participant_metadata", "metadata": metadata}
    require_metadata_links(operation, ops, metadata["note_sha256"])
    append_op(session, operation, entries=[])
    after = fold(read_ops(session)[0], [])
    assert before.roster == after.roster and before.assignments == after.assignments
    assert sum(op["op"] == "roster" for op in read_ops(session)[0]) == 1
    with pytest.raises(ValueError):
        validate_op({"op": "roster", "note": "legacy", "metadata": metadata})


def test_archive_organization_roundtrip_and_undo(tmp_path):
    session, metadata = setup_recording(tmp_path)
    source = session.joinpath("transcript.jsonl").read_bytes()
    store = RecordingDocumentStore(tmp_path)
    original = store.load_document(session.name)
    digest = project_recording_document(original)["input_digest"]
    receipt = store.update_participants(
        session.name,
        metadata,
        expected_revision=0,
        expected_source_sha256=original.source_sha256,
        mutation_id="organization",
    )
    doc = RecordingDocumentStore(tmp_path).load_document(session.name)
    assert doc.document_version == 3
    assert doc.participant_metadata == metadata
    assert project_recording_document(doc)["input_digest"] != digest
    assert session.joinpath("transcript.jsonl").read_bytes() == source
    store.undo(
        session.name,
        expected_revision=receipt.revision,
        expected_source_sha256=original.source_sha256,
        mutation_id="undo",
    )
    assert not store.load_document(session.name).participant_metadata


def test_stale_note_link_rejected(tmp_path):
    session, metadata = setup_recording(tmp_path)
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document(session.name)
    metadata["note_sha256"] = "0" * 64
    with pytest.raises(DocumentValidationError):
        store.update_participants(
            session.name,
            metadata,
            expected_revision=0,
            expected_source_sha256=doc.source_sha256,
            mutation_id="stale",
        )


def test_archive_runtime_metadata_dispatch_uses_guarded_history(tmp_path):
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.runtime_protocol import CommandName, RuntimeCommand

    session, metadata = setup_recording(tmp_path)
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        doc = runtime.document_store.load_document(session.name)
        context = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_DOCUMENT,
                "context",
                {
                    "session_id": session.name,
                    "expected_revision": doc.revision,
                    "expected_source_sha256": doc.source_sha256,
                    "participant_metadata_context": True,
                },
            )
        )
        assert context.ok and context.payload["participant_roster"][0]["id"] == "ls:1"
        result = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_EDIT,
                "metadata",
                {
                    "session_id": session.name,
                    "expected_revision": doc.revision,
                    "expected_source_sha256": doc.source_sha256,
                    "mutation_id": "archive-metadata",
                    "participant_metadata": metadata,
                },
            )
        )
        assert result.ok
        assert (
            runtime.document_store.load_document(session.name).participant_metadata
            == metadata
        )
        stale = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_DOCUMENT,
                "stale",
                {
                    "session_id": session.name,
                    "expected_revision": doc.revision,
                    "expected_source_sha256": doc.source_sha256,
                    "participant_metadata_context": True,
                },
            )
        )
        assert not stale.ok
    finally:
        runtime.shutdown()


def test_live_organization_publishes_versioned_sidecar_after_release(tmp_path):
    from scarecrow.recording_voice_assignments import (
        publish_live_speakers_after_release,
    )

    session, metadata = setup_recording(tmp_path)
    append_op(session, {"op": "participant_metadata", "metadata": metadata}, entries=[])
    publish_live_speakers_after_release(session)
    payload = json.loads(session.joinpath("recording_document.json").read_bytes())
    assert payload["version"] == 3
    assert (
        RecordingDocumentStore(tmp_path)
        .load_document(session.name)
        .participant_metadata
        == metadata
    )


def test_legacy_any_home_remains_note_authority():
    value = {
        "version": 1,
        "note_sha256": "a" * 64,
        "roster_revision": "roster",
        "participants": [
            {
                "participant_id": str(uuid.uuid4()),
                "revision": 0,
                "member_id": "ls:1",
                "name": "Alice",
                "home": "any",
                "organization": "Synthetic",
                "organizationRole": "absent",
            }
        ],
    }
    assert validate_metadata(value)["participants"][0]["home"] == "any"

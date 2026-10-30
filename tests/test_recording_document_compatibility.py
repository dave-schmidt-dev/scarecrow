"""Synthetic feature upgrades retain exact legacy predecessor and source bytes."""

import json
from unittest.mock import patch

import pytest

from scarecrow.recording_document import (
    DocumentCorruptError,
    DocumentUnsupportedVersionError,
    compute_digest,
    parse_sidecar_data,
)
from scarecrow.recording_document_io import (
    _write_sidecar_atomic,
    parse_sidecar_envelope,
)
from scarecrow.recording_document_metadata import (
    AUTOMATIC_PROVENANCE_KEY,
    HUMAN_DRAFTS_KEY,
    PARTICIPANTS_KEY,
)
from scarecrow.recording_document_split_metadata import HUMAN_SPEAKER_SPLITS_KEY
from scarecrow.recording_summary_selection import metadata_correction


def envelope(version=2, corrections=None):
    corrections = corrections or {}
    return {
        "version": version,
        "session_id": "synthetic",
        "revision": 0,
        "source_sha256": compute_digest(b"source"),
        "history_version": 2,
        "base_revision": 0,
        "history_checkpoint": corrections,
        "corrections": corrections,
        "horizon_shortened": False,
        "history": [],
        "receipts": [],
    }


@pytest.mark.parametrize("version", [1, 2])
def test_legacy_read_does_not_rewrite(tmp_path, version):
    value = envelope(version)
    if version == 1:
        for key in [
            "history_version",
            "base_revision",
            "history_checkpoint",
            "horizon_shortened",
        ]:
            value.pop(key)
    raw = json.dumps(value, separators=(",", ":")).encode()
    path = tmp_path / "recording_document.json"
    path.write_bytes(raw)
    assert parse_sidecar_data(raw)[0] == 0
    assert path.read_bytes() == raw


def test_feature_round_trip_and_legacy_closed_schema():
    corrections = {
        HUMAN_DRAFTS_KEY: metadata_correction({"version": 1, "drafts": {}}),
        AUTOMATIC_PROVENANCE_KEY: metadata_correction({"version": 1, "entries": {}}),
    }
    raw = json.dumps(envelope(3, corrections)).encode()
    assert parse_sidecar_data(raw)[2] == corrections
    with pytest.raises(DocumentCorruptError, match="schema 3"):
        parse_sidecar_data(json.dumps(envelope(2, corrections)).encode())


def test_v4_split_feature_round_trip_and_v3_feature_fence():
    corrections = {
        PARTICIPANTS_KEY: metadata_correction(
            {
                "version": 1,
                "note_sha256": "0" * 64,
                "roster_revision": "synthetic-roster",
                "participants": [],
            }
        ),
        HUMAN_SPEAKER_SPLITS_KEY: metadata_correction(
            {"version": 1, "splits": {}, "mixed_exclusions": []}
        ),
    }
    raw = json.dumps(envelope(4, corrections)).encode()
    assert parse_sidecar_data(raw)[2] == corrections
    with pytest.raises(DocumentCorruptError, match="schema 4"):
        parse_sidecar_data(json.dumps(envelope(3, corrections)).encode())


@pytest.mark.parametrize("version", [True, False, None, "3", 0, -1])
def test_malformed_versions_are_not_supported(version):
    with pytest.raises(DocumentCorruptError):
        parse_sidecar_envelope(json.dumps(envelope(version)).encode())


def test_future_version_is_unsupported_not_corrupt():
    with pytest.raises(DocumentUnsupportedVersionError):
        parse_sidecar_data(json.dumps(envelope(5)).encode())


def test_upgrade_preserves_verified_predecessor(tmp_path):
    prior = json.dumps(envelope(), separators=(",", ":")).encode()
    path = tmp_path / "recording_document.json"
    path.write_bytes(prior)
    _write_sidecar_atomic(tmp_path, envelope(3))
    assert (tmp_path / ".recording_document.v2.previous.json").read_bytes() == prior
    assert json.loads(path.read_bytes())["version"] == 3


def test_failed_upgrade_fsync_leaves_predecessor(tmp_path):
    prior = json.dumps(envelope()).encode()
    path = tmp_path / "recording_document.json"
    path.write_bytes(prior)
    with (
        patch(
            "scarecrow.recording_document_io.os.fsync",
            side_effect=OSError("synthetic fsync"),
        ),
        pytest.raises(OSError),
    ):
        _write_sidecar_atomic(tmp_path, envelope(3))
    assert path.read_bytes() == prior
    assert not list(tmp_path.glob("*.tmp"))


def test_missing_upgrade_successor_requires_explicit_recovery(tmp_path):
    from scarecrow.recording_document import DocumentReadOnlyError
    from scarecrow.recording_document_store import RecordingDocumentStore

    session = tmp_path / "synthetic"
    session.mkdir()
    source = b'{"type":"transcript","text":"immutable source"}\n'
    session.joinpath("transcript.jsonl").write_bytes(source)
    old = envelope(2)
    old["source_sha256"] = compute_digest(source)
    session.joinpath("recording_document.json").write_bytes(json.dumps(old).encode())
    successor = {**old, "version": 3}
    _write_sidecar_atomic(session, successor)
    session.joinpath("recording_document.json").unlink()
    doc = RecordingDocumentStore(tmp_path).load_document("synthetic")
    assert doc.is_read_only and not doc.correction_state_available
    assert "requires explicit recovery" in doc.conflict_reason
    assert doc.entries[0].text == "immutable source"
    with pytest.raises(DocumentReadOnlyError):
        doc.get_corrected_transcript_text()
    assert session.joinpath(".recording_document.v2.previous.json").exists()
    assert session.joinpath("transcript.jsonl").read_bytes() == source


def test_legacy_positional_document_entries_remain_compatible():
    from scarecrow.recording_document import RecordingDocument, RecordingEntry

    entry = RecordingEntry("entry", 0, "anchor", text="source")
    document = RecordingDocument("synthetic", "a" * 64, 0, [entry])
    assert document.entries == [entry] and document.document_version == 2


def test_search_result_emits_document_version_from_loaded_document(tmp_path):
    from scarecrow.recording_document_store import RecordingDocumentStore

    session = tmp_path / "synthetic"
    session.mkdir()
    source = b'{"type":"transcript","text":"immutable source"}\n'
    session.joinpath("transcript.jsonl").write_bytes(source)
    sidecar = envelope(3)
    sidecar["source_sha256"] = compute_digest(source)
    session.joinpath("recording_document.json").write_text(json.dumps(sidecar))
    page = RecordingDocumentStore(tmp_path).search("immutable")
    assert len(page.results) == 1
    assert page.results[0].to_dict()["document_version"] == 3


# AUDIT-20261018-DATA-SAFETY: previous-generation sidecar backup.


def _edited_session(tmp_path, texts=("first", "second")):
    from scarecrow.recording_document_store import RecordingDocumentStore

    session = tmp_path / "synthetic"
    session.mkdir()
    session.joinpath("transcript.jsonl").write_bytes(
        b'{"type":"transcript","text":"immutable source"}\n'
    )
    store = RecordingDocumentStore(tmp_path)
    generations = []
    for index, text in enumerate(texts):
        doc = store.load_document("synthetic")
        store.apply_edits(
            "synthetic",
            expected_revision=doc.revision,
            expected_source_sha256=doc.source_sha256,
            mutation_id=f"m{index}",
            edits=[{"entry_id": f"note-{index}", "entry_type": "note", "text": text}],
        )
        generations.append(session.joinpath("recording_document.json").read_bytes())
    return store, session, generations


def test_each_commit_retains_the_previous_parseable_generation(tmp_path):
    from scarecrow.recording_document_io import PREVIOUS_GENERATION_FILENAME

    _store, session, generations = _edited_session(tmp_path)
    previous = session / PREVIOUS_GENERATION_FILENAME
    assert previous.read_bytes() == generations[0]
    assert parse_sidecar_data(previous.read_bytes(), "synthetic")[0] == 1
    assert previous.stat().st_mode & 0o777 == 0o600
    assert not list(session.glob(".*.tmp"))


@pytest.mark.parametrize("damage", ["corrupt", "missing"])
def test_damaged_sidecar_loads_previous_generation_read_only(tmp_path, damage):
    from scarecrow.recording_document import DocumentReadOnlyError

    store, session, _generations = _edited_session(tmp_path)
    main = session / "recording_document.json"
    if damage == "corrupt":
        main.write_bytes(b'{"version": 3, "revision": ')
    else:
        main.unlink()
    doc = store.load_document("synthetic")
    assert doc.is_read_only and doc.correction_state_available
    assert doc.conflict_reason.startswith("correction-state-recovered:")
    assert [e.text for e in doc.entries if e.entry_id == "note-0"] == ["first"]
    assert not any(e.entry_id == "note-1" for e in doc.entries)
    with pytest.raises(DocumentReadOnlyError):
        store.apply_edits(
            "synthetic",
            expected_revision=doc.revision,
            expected_source_sha256=doc.source_sha256,
            mutation_id="blocked",
            edits=[{"entry_id": "note-9", "entry_type": "note", "text": "no"}],
        )
    if damage == "corrupt":  # never promoted over the damaged file
        assert main.read_bytes() == b'{"version": 3, "revision": '
    else:
        assert not main.exists()


def test_corrupt_generation_never_displaces_a_good_backup(tmp_path):
    from scarecrow.recording_document_io import PREVIOUS_GENERATION_FILENAME

    _store, session, generations = _edited_session(tmp_path)
    good_backup = session.joinpath(PREVIOUS_GENERATION_FILENAME).read_bytes()
    session.joinpath("recording_document.json").write_bytes(b"not json")
    _write_sidecar_atomic(session, json.loads(generations[1]))
    assert session.joinpath(PREVIOUS_GENERATION_FILENAME).read_bytes() == good_backup


def test_corrupt_sidecar_without_backup_still_fails_visibly(tmp_path):
    from scarecrow.recording_document_io import PREVIOUS_GENERATION_FILENAME

    store, session, _generations = _edited_session(tmp_path, texts=("only",))
    assert not session.joinpath(PREVIOUS_GENERATION_FILENAME).exists()
    session.joinpath("recording_document.json").write_bytes(b"not json")
    with pytest.raises(DocumentCorruptError):
        store.load_document("synthetic")

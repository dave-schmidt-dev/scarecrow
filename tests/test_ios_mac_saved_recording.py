"""One fictional source contract shared with the three native test bundles."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path

import pytest

from scarecrow.recording_document import DocumentValidationError
from scarecrow.recording_document_io import (
    ImportVerificationCache,
    verify_import_provenance,
)
from scarecrow.recording_document_projection import project_recording_document
from scarecrow.recording_document_store import RecordingDocumentStore

FIXTURE = Path(__file__).resolve().parent / "fixtures/ios_mac_saved_recording.json"


@pytest.fixture
def contract():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def materialize(root: Path, contract: dict, *, legacy: bool = False) -> Path:
    """Write immutable fixture bytes and the native importer's index envelope."""
    profile = contract["legacy"] if legacy else contract
    receipt = json.loads(profile["receipt_json"])
    session = root / contract["directory"]
    session.mkdir()
    (session / "audio.wav").write_bytes(base64.b64decode(contract["audio_base64"]))
    (session / "iphone_events.jsonl").write_bytes(profile["events_jsonl"].encode())
    (session / "transcript.jsonl").write_bytes(profile["transcript_jsonl"].encode())
    (session / "phone_import.json").write_bytes(profile["receipt_json"].encode())
    index = {
        receipt["session_id"]: {
            "directory": session.name,
            "manifest_digest": receipt["manifest_digest"],
            "audio_bytes": receipt["audio_byte_count"],
            "audio_sha256": receipt["audio_sha256"],
            "events_bytes": receipt.get("events_byte_count"),
            "events_sha256": receipt.get("events_sha256"),
        }
    }
    (root / ".native-import-index.json").write_text(json.dumps(index))
    return session


def test_exact_asset_and_receipt_identities(contract):
    """Python hashes source assets; Swift owns canonical manifest production."""
    manifest = json.loads(contract["manifest_json"])
    receipt = json.loads(contract["receipt_json"])
    for prefix, asset in (
        ("audio", base64.b64decode(contract["audio_base64"])),
        ("events", contract["events_jsonl"].encode()),
    ):
        manifest_prefix = "chunk" if prefix == "audio" else prefix
        digest = hashlib.sha256(asset).hexdigest()
        assert digest == receipt[f"{prefix}_sha256"]
        assert digest == manifest[f"{manifest_prefix}_sha256"]
        assert len(asset) == receipt[f"{prefix}_byte_count"]
        assert len(asset) == manifest[f"{manifest_prefix}_bytes"]
    assert receipt["manifest_digest"] == contract["manifest_digest"]
    assert (
        hashlib.sha256(contract["receipt_json"].encode()).hexdigest()
        == contract["receipt_digest"]
    )


def test_production_document_projection_and_revision(tmp_path, contract):
    session = materialize(tmp_path, contract)
    verify_import_provenance(tmp_path, session)
    store = RecordingDocumentStore(tmp_path)
    document = store.load_document(session.name)
    assert not document.is_read_only
    assert document.revision == contract["expected"]["revision"]
    assert (
        document.source_sha256
        == hashlib.sha256(contract["transcript_jsonl"].encode()).hexdigest()
    )
    projection = project_recording_document(document)
    entries = projection["entries"]
    assert [e["text"] for e in entries] == contract["expected"]["texts"]
    assert [e["elapsed"] for e in entries] == contract["expected"]["elapsed"]
    assert len(projection["effective_transcript"]) == 2
    assert len(projection["annotations"]) == 1
    before = {
        name: (session / name).read_bytes()
        for name in (
            "audio.wav",
            "iphone_events.jsonl",
            "transcript.jsonl",
            "phone_import.json",
        )
    }
    entry = document.entries[0]
    edit = {
        "entry_id": entry.entry_id,
        "expected_digest": entry.source_digest,
        "text": contract["expected"]["edited_text"],
    }
    guards = {
        "expected_revision": document.revision,
        "expected_source_sha256": document.source_sha256,
    }
    receipt = store.apply_edits(
        session.name, mutation_id="fictional-edit", edits=[edit], **guards
    )
    assert (
        store.apply_edits(
            session.name, mutation_id="fictional-edit", edits=[edit], **guards
        )
        == receipt
    )
    revised = store.load_document(session.name)
    assert revised.revision == contract["expected"]["edited_revision"]
    assert revised.entries[0].text == contract["expected"]["edited_text"]
    assert all((session / name).read_bytes() == value for name, value in before.items())
    verify_import_provenance(tmp_path, session)


@pytest.mark.parametrize("asset", ["audio.wav", "iphone_events.jsonl"])
def test_mutated_receipt_bound_assets_are_rejected(tmp_path, contract, asset):
    session = materialize(tmp_path, contract)
    cache = ImportVerificationCache()
    verify_import_provenance(tmp_path, session, cache)
    path = session / asset
    data = bytearray(path.read_bytes())
    data[-1] ^= 1  # Same size, changed digest, including after a cached proof.
    path.write_bytes(data)
    with pytest.raises(DocumentValidationError, match="digest mismatch"):
        verify_import_provenance(tmp_path, session, cache)
    assert RecordingDocumentStore(tmp_path).load_document(session.name).is_read_only


@pytest.mark.parametrize("field", ["manifest_digest", "audio_sha256", "events_bytes"])
def test_mismatched_import_index_is_rejected(tmp_path, contract, field):
    session = materialize(tmp_path, contract)
    path = tmp_path / ".native-import-index.json"
    index = json.loads(path.read_text())
    row = next(iter(index.values()))
    row[field] = 1 if field == "events_bytes" else "0" * 64
    path.write_text(json.dumps(index))
    with pytest.raises(DocumentValidationError, match="mismatch"):
        verify_import_provenance(tmp_path, session)


def test_legacy_audio_only_receipt_and_document(tmp_path, contract):
    session = materialize(tmp_path, contract, legacy=True)
    verify_import_provenance(tmp_path, session)
    document = RecordingDocumentStore(tmp_path).load_document(session.name)
    assert not document.is_read_only
    assert document.revision == 0
    assert document.entries == []

"""Synthetic immutable bundles; no model or private artifact processing."""

import hashlib
import json

import pytest

from scarecrow.recording_document import (
    DocumentConflictError,
    DocumentRevisionConflictError,
    DocumentValidationError,
)
from scarecrow.recording_document_store import RecordingDocumentStore


def setup(root):
    session = root / "synthetic"
    session.mkdir()
    (session / "transcript.jsonl").write_text(
        json.dumps({"type": "transcript", "text": "fixture", "source": "sys"}) + "\n"
    )
    (session / "summary.md").write_text("original")
    return RecordingDocumentStore(root), session


def bundle(store, session, version="v1", **changes):
    directory = session / "summary_versions" / version
    directory.mkdir(parents=True)
    content = b"Synthetic immutable summary\n"
    (directory / "summary.md").write_bytes(content)
    manifest = {
        "schema_version": 1,
        "recording_id": "synthetic",
        "version_id": version,
        "input_digest": store.snapshot_for_job("synthetic", 0).input_digest,
        "artifacts": {"summary.md": hashlib.sha256(content).hexdigest()},
    }
    manifest.update(changes)
    (directory / "manifest.json").write_text(json.dumps(manifest))
    return directory


def test_snapshot_is_immutable_and_selection_retry_precedes_stale_guard(tmp_path):
    store, session = setup(tmp_path)
    snapshot = store.snapshot_for_job("synthetic", 0)
    original = snapshot.canonical_json
    data = snapshot.to_dict()
    data["entries"][0]["text"] = "outside mutation"
    assert snapshot.canonical_json == original
    with pytest.raises(DocumentRevisionConflictError):
        store.snapshot_for_job("synthetic", 1)
    directory = bundle(store, session)
    originals = {
        p: p.read_bytes()
        for p in (session / "transcript.jsonl", session / "summary.md")
    }
    receipt = store.select_summary_version("synthetic", "v1", 0, "select")
    original_summary = directory.joinpath("summary.md").read_bytes()
    directory.joinpath("summary.md").write_text("drift after published receipt")
    assert store.select_summary_version("synthetic", "v1", 0, "select") == receipt
    with pytest.raises(DocumentConflictError, match="collision"):
        store.select_summary_version("synthetic", "different", 1, "select")
    directory.joinpath("summary.md").write_bytes(original_summary)
    current = store.snapshot_for_job("synthetic", 1)
    assert current["selected_summary_version_id"] == "v1"
    assert current["selected_summary_input_digest"] == snapshot.input_digest
    assert current["selected_summary_stale"] is False
    assert all(p.read_bytes() == b for p, b in originals.items())
    entry = store.load_document("synthetic").entries[0]
    store.apply_edits(
        "synthetic",
        edits=[
            {
                "entry_id": entry.entry_id,
                "expected_digest": entry.source_digest,
                "text": "corrected",
            }
        ],
        mutation_id="edit",
        expected_revision=1,
        expected_source_sha256=current["source_digest"],
    )
    assert store.snapshot_for_job("synthetic", 2)["selected_summary_stale"] is True
    assert snapshot.canonical_json == original
    store.undo(
        "synthetic",
        mutation_id="undo",
        expected_revision=2,
        target_revision=0,
        expected_source_sha256=current["source_digest"],
    )
    assert store.snapshot_for_job("synthetic", 3).selected_summary_version_id is None


@pytest.mark.parametrize(
    "change",
    [
        {"recording_id": "foreign"},
        {"input_digest": "0" * 64},
        {"version_id": "foreign"},
        {"artifacts": {"summary.md": "0" * 64}},
        {"artifacts": {"../summary.md": "0" * 64}},
        {"artifacts": {"/etc/passwd": "0" * 64}},
    ],
)
def test_invalid_bundle_leaves_revision_and_originals_unchanged(tmp_path, change):
    store, session = setup(tmp_path)
    bundle(store, session, **change)
    before = (session / "transcript.jsonl").read_bytes()
    with pytest.raises(DocumentValidationError):
        store.select_summary_version("synthetic", "v1", 0, "bad")
    assert store.load_document("synthetic").revision == 0
    assert not (session / "recording_document.json").exists()
    assert (session / "transcript.jsonl").read_bytes() == before


def test_symlink_bundle_and_stale_selection_reject(tmp_path):
    store, session = setup(tmp_path)
    directory = bundle(store, session)
    (directory / "link.md").symlink_to(session / "summary.md")
    manifest = json.loads((directory / "manifest.json").read_text())
    manifest["artifacts"] = {"link.md": hashlib.sha256(b"original").hexdigest()}
    (directory / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(DocumentValidationError):
        store.select_summary_version("synthetic", "v1", 0, "bad-link")
    with pytest.raises(DocumentRevisionConflictError):
        store.select_summary_version("synthetic", "v1", 4, "stale")
    with pytest.raises(DocumentValidationError):
        store.select_summary_version("synthetic", "../escape", 0, "escape")


def test_snapshot_and_selection_reject_unknown_overlay_without_touching_bytes(tmp_path):
    from scarecrow.recording_document import DocumentReadOnlyError

    store, session = setup(tmp_path)
    digest = hashlib.sha256((session / "transcript.jsonl").read_bytes()).hexdigest()
    path = session / "recording_document.json"
    path.write_text(
        json.dumps(
            {
                "version": 7,
                "session_id": "synthetic",
                "revision": 8,
                "source_sha256": digest,
                "corrections": {"future": {"opaque": True}},
            }
        )
    )
    before = path.read_bytes()
    with pytest.raises(DocumentReadOnlyError):
        store.snapshot_for_job("synthetic", 8)
    with pytest.raises(DocumentReadOnlyError):
        store.select_summary_version("synthetic", "v1", 8, "protected")
    assert path.read_bytes() == before

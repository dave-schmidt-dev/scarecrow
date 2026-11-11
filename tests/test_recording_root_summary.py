"""The owned root ``summary.md`` copy of a hidden recording's selected summary."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import scarecrow.recording_root_summary as root_summary
from scarecrow.prior_context.signature import fingerprint
from scarecrow.recording_root_summary import (
    is_owned_copy,
    legacy_root_summary,
    publish_root_summary,
)
from scarecrow.session_layout import ROOT_SUMMARY, create_state_dir
from scarecrow.summarizer.generation import generate_summary_version
from scarecrow.summarizer.versions import read_summary_version
from tests.test_summary_requests import ExistingOwner, FakeCompletion, synthetic
from tests.test_summary_versions import admit

LEGACY = b"legacy synthetic original"
REPO = Path(__file__).resolve().parents[1]


def _recording(tmp_path, layout="hidden", *, keep_legacy=False):
    """A synthetic recording in the layout; the flat fixture's legacy file goes."""
    store, session, job = synthetic(tmp_path)
    if layout == "hidden":
        create_state_dir(session)
    if not keep_legacy:
        (session / "summary.md").unlink()
    return store, session, job


def _generate(store, job, identity, revision, text):
    """Generate and select one summary version with the given body."""
    owner = ExistingOwner(FakeCompletion(outputs=[f"## Summary\n\n{text}"]))
    outcome = generate_summary_version(
        store, admit(store, job, identity, revision), owner=owner, select=True
    )
    assert outcome.selection == "selected"
    return outcome


def _version_bytes(session, version_id):
    return read_summary_version(session, version_id).summary_bytes


def _root(session):
    return session / "summary.md"


def test_selection_in_hidden_recording_writes_identical_bytes(tmp_path):
    store, session, job = _recording(tmp_path)
    _generate(store, job, "v1", 0, "first")
    assert _root(session).read_bytes() == _version_bytes(session, "v1")
    assert (_root(session).stat().st_mode & 0o777) == 0o600
    record = json.loads(ROOT_SUMMARY.at(session).read_bytes())
    digest = hashlib.sha256(_root(session).read_bytes()).hexdigest()
    assert record == {"schema": 1, "hashes": [digest]}
    assert legacy_root_summary(session) is None
    assert not [p for p in session.iterdir() if p.name.endswith(".staged")]


def test_reselection_replaces_the_copy(tmp_path):
    store, session, job = _recording(tmp_path)
    _generate(store, job, "v1", 0, "first")
    _generate(store, job, "v2", 1, "second")
    assert _root(session).read_bytes() == _version_bytes(session, "v2")
    store.select_summary_version("synthetic", "v1", 2, "reselect-v1")
    assert _root(session).read_bytes() == _version_bytes(session, "v1")
    hashes = json.loads(ROOT_SUMMARY.at(session).read_bytes())["hashes"]
    assert hashes == [hashlib.sha256(_root(session).read_bytes()).hexdigest()]


def test_preexisting_unowned_root_summary_survives_selection(tmp_path):
    store, session, job = _recording(tmp_path, keep_legacy=True)
    _generate(store, job, "v1", 0, "first")
    assert _root(session).read_bytes() == LEGACY
    assert legacy_root_summary(session) == _root(session)
    assert publish_root_summary(session) is False
    assert _root(session).read_bytes() == LEGACY
    assert not ROOT_SUMMARY.at(session).exists()


def test_owner_edited_copy_is_not_replaced_or_removed(tmp_path):
    store, session, job = _recording(tmp_path)
    _generate(store, job, "v1", 0, "first")
    _root(session).write_bytes(b"edited by the owner")
    _generate(store, job, "v2", 1, "second")
    assert _root(session).read_bytes() == b"edited by the owner"
    assert legacy_root_summary(session) == _root(session)
    # Without a selection the edited file must survive as well.
    assert root_summary._remove_owned_copy(
        session, _root(session), root_summary._read_record(ROOT_SUMMARY.at(session))
    )
    assert _root(session).read_bytes() == b"edited by the owner"


def test_flat_recording_gets_no_file(tmp_path):
    store, session, job = _recording(tmp_path, "flat")
    _generate(store, job, "v1", 0, "first")
    assert not _root(session).exists()
    assert publish_root_summary(session) is False
    assert not _root(session).exists()


def test_flat_legacy_original_is_reported_as_legacy(tmp_path):
    _, session, _ = _recording(tmp_path, "flat", keep_legacy=True)
    assert legacy_root_summary(session) == _root(session)


def test_write_failure_leaves_selection_committed_and_returns_false(
    tmp_path, monkeypatch, caplog
):
    store, session, job = _recording(tmp_path)

    def boom(fd):
        raise OSError("disk full")

    monkeypatch.setattr(root_summary, "full_fsync", boom)
    _generate(store, job, "v1", 0, "first")
    assert store.snapshot_for_job("synthetic", 1).selected_summary_version_id == "v1"
    assert not _root(session).exists()
    assert not [p for p in session.iterdir() if p.name.endswith(".staged")]
    assert publish_root_summary(session) is False
    assert "OSError" in caplog.text
    assert str(session) not in caplog.text
    monkeypatch.undo()
    assert publish_root_summary(session) is True
    assert _root(session).read_bytes() == _version_bytes(session, "v1")


def test_prior_context_signature_ignores_the_owned_copy(tmp_path):
    store, session, job = _recording(tmp_path)
    _generate(store, job, "v1", 0, "first")
    with_copy = fingerprint(session)
    assert _root(session).exists()
    _root(session).unlink()
    assert fingerprint(session) == with_copy
    assert publish_root_summary(session) is True
    assert fingerprint(session) == with_copy
    # An unowned original still counts.
    _root(session).write_bytes(b"edited by the owner")
    assert fingerprint(session) != with_copy


def test_undo_of_a_selection_change_republishes_the_earlier_version(tmp_path):
    store, session, job = _recording(tmp_path)
    _generate(store, job, "v1", 0, "first")
    _generate(store, job, "v2", 1, "second")
    assert _root(session).read_bytes() == _version_bytes(session, "v2")
    doc = store.load_document("synthetic")
    store.undo(
        "synthetic",
        mutation_id="undo-select",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
    )
    assert _root(session).read_bytes() == _version_bytes(session, "v1")


def test_copy_written_without_final_record_update_is_still_owned(tmp_path, monkeypatch):
    store, session, job = _recording(tmp_path)
    _generate(store, job, "v1", 0, "first")
    original = root_summary._write_record
    calls = []

    def crash_on_final(recording, hashes):
        calls.append(hashes)
        if len(hashes) == 1 and len(calls) > 1:
            raise OSError("crash after rename")
        original(recording, hashes)

    monkeypatch.setattr(root_summary, "_write_record", crash_on_final)
    _generate(store, job, "v2", 1, "second")
    monkeypatch.undo()
    new = _version_bytes(session, "v2")
    assert _root(session).read_bytes() == new
    recorded = json.loads(ROOT_SUMMARY.at(session).read_bytes())["hashes"]
    assert len(recorded) == 2  # the older hash was not dropped yet
    assert legacy_root_summary(session) is None
    assert publish_root_summary(session) is True
    reconciled = json.loads(ROOT_SUMMARY.at(session).read_bytes())["hashes"]
    assert reconciled == [hashlib.sha256(new).hexdigest()]


def test_is_owned_copy_never_raises_and_checks_the_record(tmp_path):
    summary, record = tmp_path / "summary.md", tmp_path / "root_summary.json"
    assert is_owned_copy(summary, record) is False
    summary.write_bytes(b"body")
    assert is_owned_copy(summary, record) is False
    digest = hashlib.sha256(b"body").hexdigest()
    record.write_text(json.dumps({"schema": 1, "hashes": [digest]}))
    assert is_owned_copy(summary, record) is True
    summary.write_bytes(b"edited")
    assert is_owned_copy(summary, record) is False
    record.write_text("[not an object")
    assert is_owned_copy(summary, record) is False
    record.write_text("[]")
    assert is_owned_copy(summary, record) is False
    assert is_owned_copy(tmp_path, record) is False


def test_committed_human_draft_republishes_the_copy(tmp_path):
    from scarecrow.recording_document_projection import project_recording_document

    store, session, job = _recording(tmp_path)
    _generate(store, job, "v1", 0, "first")
    doc = store.load_document("synthetic")
    store.save_human_draft(
        "synthetic",
        kind="summary",
        payload={"text": "## Summary\n\nHuman text"},
        intent_id="human-1-test",
        draft_sequence=1,
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        expected_input_digest=project_recording_document(doc)["input_digest"],
    )
    store.finish_human_draft(
        "synthetic",
        intent_id="human-1-test",
        draft_sequence=1,
        html_renderer=lambda *_a, **_k: "<html>synthetic</html>",
    )
    selected = store.load_document("synthetic").summary_selection["version_id"]
    assert selected != "v1"
    assert _root(session).read_bytes() == _version_bytes(session, selected)


def test_retried_selection_heals_a_failed_publish(tmp_path, monkeypatch):
    store, session, job = _recording(tmp_path)
    _generate(store, job, "v1", 0, "first")
    _generate(store, job, "v2", 1, "second")
    revision = store.load_document("synthetic").revision

    def boom(fd):
        raise OSError("disk full")

    monkeypatch.setattr(root_summary, "full_fsync", boom)
    store.select_summary_version("synthetic", "v1", revision, "select-v1-again")
    assert _root(session).read_bytes() == _version_bytes(session, "v2")
    monkeypatch.undo()
    store.select_summary_version("synthetic", "v1", revision, "select-v1-again")
    assert _root(session).read_bytes() == _version_bytes(session, "v1")


def test_stale_staging_file_is_swept_on_the_next_publish(tmp_path):
    """Staging lives in the state directory; the root is never swept."""
    store, session, job = _recording(tmp_path)
    state = ROOT_SUMMARY.at(session).parent
    stale = state / f".summary.md.{'0123abcd' * 4}.staged"
    stale.write_bytes(b"left by a crash")
    owner_files = [
        session / f".summary.md.{'0123abcd' * 4}.staged",
        session / ".summary.md.notes.staged",
        state / ".summary.md.notes.staged",
    ]
    for path in owner_files:
        path.write_bytes(b"not ours")
    _generate(store, job, "v1", 0, "first")
    assert not stale.exists()
    assert [path.read_bytes() for path in owner_files] == [b"not ours"] * 3
    assert _root(session).read_bytes() == _version_bytes(session, "v1")


def test_a_failure_between_the_record_and_the_rename_converges(tmp_path, monkeypatch):
    """The new hash is recorded first; a failed rename leaves the old copy owned."""
    store, session, job = _recording(tmp_path)
    _generate(store, job, "v1", 0, "first")
    _generate(store, job, "v2", 1, "second")
    state = ROOT_SUMMARY.at(session).parent
    old, new = _version_bytes(session, "v1"), _version_bytes(session, "v2")
    _root(session).write_bytes(old)
    ROOT_SUMMARY.at(session).write_text(
        json.dumps({"schema": 1, "hashes": [hashlib.sha256(old).hexdigest()]})
    )
    real = root_summary.os.replace

    def fail_the_copy(source, target):
        if Path(target).name == "summary.md":
            raise OSError("crash before the rename")
        real(source, target)

    monkeypatch.setattr(root_summary.os, "replace", fail_the_copy)
    assert root_summary.publish_root_summary(session) is False
    monkeypatch.undo()
    assert _root(session).read_bytes() == old
    assert root_summary.is_owned_copy(_root(session), ROOT_SUMMARY.at(session))
    assert not [p for p in state.iterdir() if p.name.endswith(".staged")]
    assert root_summary.publish_root_summary(session) is True
    assert _root(session).read_bytes() == new
    record = json.loads(ROOT_SUMMARY.at(session).read_text())
    assert record["hashes"] == [hashlib.sha256(new).hexdigest()]


def test_reconcile_raises_where_publish_only_reports(tmp_path, monkeypatch):
    store, session, job = _recording(tmp_path)
    _generate(store, job, "v1", 0, "first")
    _root(session).unlink()

    def boom(fd):
        raise OSError("disk full")

    monkeypatch.setattr(root_summary, "full_fsync", boom)
    assert root_summary.publish_root_summary(session) is False
    try:
        root_summary.reconcile_root_summary(session)
    except OSError:
        pass
    else:
        raise AssertionError("reconcile swallowed the failure")
    assert not [
        p for p in ROOT_SUMMARY.at(session).parent.iterdir() if "staged" in p.name
    ]


# Files that legitimately join "summary.md": summary-version bundle code (the
# join is under summary_versions/<id>/) and the legacy writers.
_JOIN_ALLOWED = {
    "scarecrow/native_runtime/summary_admission.py": "bundle",
    "scarecrow/recording_human_drafts.py": "bundle",
    "scarecrow/report_summary_source.py": "bundle",
    "scarecrow/summarizer/__init__.py": "bundle",
    "scarecrow/summarizer/targeted_edits.py": "bundle",
    "scarecrow/summarizer/versions.py": "bundle",
    "scarecrow/summary_review.py": "bundle",
    "scarecrow/summary_review_pipeline.py": "bundle",
}


def test_no_root_summary_join_outside_the_allowed_files():
    join = re.compile(r'/\s*"summary\.md"')
    found = {}
    for base in ("scarecrow", "scripts"):
        for path in sorted((REPO / base).rglob("*.py")):
            if join.search(path.read_text(encoding="utf-8")):
                found[path.relative_to(REPO).as_posix()] = True
    assert set(found) <= set(_JOIN_ALLOWED), sorted(set(found) - set(_JOIN_ALLOWED))
    assert "scarecrow/recording_root_summary.py" not in found

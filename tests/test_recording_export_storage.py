"""Contained export publication, exact retries and derived-directory lifecycle."""

import hashlib
import json
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentConflictError,
    DocumentCorruptError,
    DocumentReadOnlyError,
    DocumentValidationError,
)
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.recording_export import create_export, storage
from tests.test_recording_export import options


def seed(tmp_path):
    session = tmp_path / "recording"
    session.mkdir()
    (session / "transcript.jsonl").write_text(
        '{"type":"transcript","source":"sys","text":"Synthetic public text"}\n'
    )
    (session / "summary.md").write_text("Synthetic summary")
    return RecordingDocumentStore(tmp_path), session


def export(store, format="txt", **overrides):
    doc = store.load_document("recording")
    values = {
        "expected_revision": doc.revision,
        "expected_source_sha256": doc.source_sha256,
        "expected_projection_digest": store.snapshot_for_job(
            "recording", doc.revision
        ).projection_digest,
        "options": options(format),
    }
    values.update(overrides)
    return create_export(store, "recording", **values)


def test_idempotent_bounded_artifact_preserves_legacy_identity_and_sources(tmp_path):
    store, session = seed(tmp_path)
    original = {
        name: (session / name).read_bytes()
        for name in ("transcript.jsonl", "summary.md")
    }
    snapshot = store.snapshot_for_job("recording", 0)
    receipt = export(store)
    assert receipt == export(store)
    assert receipt["relative_path"] == f"exports/{receipt['export_id']}/recording.txt"
    artifact = session / receipt["relative_path"]
    assert receipt["sha256"] == hashlib.sha256(artifact.read_bytes()).hexdigest()
    assert receipt["byte_count"] == artifact.stat().st_size
    assert json.loads((artifact.parent / "manifest.json").read_bytes()) == receipt
    assert len([p for p in (session / "exports").iterdir() if p.is_dir()]) == 1
    assert snapshot == store.snapshot_for_job("recording", 0)
    assert not (session / "recording_document.json").exists()
    assert all((session / name).read_bytes() == raw for name, raw in original.items())


@pytest.mark.parametrize(
    "component", ["exports", "bundle", "artifact", "manifest", "lock"]
)
def test_symlink_at_each_publication_boundary_is_refused(tmp_path, component):
    store, session = seed(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel"
    sentinel.write_text("untouched")
    if component == "exports":
        (session / "exports").symlink_to(outside, target_is_directory=True)
    else:
        prior = export(store)
        bundle = session / "exports" / prior["export_id"]
        if component == "bundle":
            artifact = bundle / "recording.txt"
            artifact.unlink()
            (bundle / "manifest.json").unlink()
            bundle.rmdir()
            bundle.symlink_to(outside, target_is_directory=True)
        else:
            path = {
                "artifact": bundle / "recording.txt",
                "manifest": bundle / "manifest.json",
                "lock": session / "exports/.lock",
            }[component]
            path.unlink()
            path.symlink_to(sentinel)
    with pytest.raises((DocumentValidationError, DocumentCorruptError)):
        export(store)
    assert sentinel.read_text() == "untouched"
    assert set(p.name for p in outside.iterdir()) == {"sentinel"}


def test_failure_and_capacity_preserve_prior_good_and_clean_only_own_staging(
    tmp_path, monkeypatch
):
    store, session = seed(tmp_path)
    prior = export(store)
    original = (session / prior["relative_path"]).read_bytes()
    write = storage._write_file
    calls = []

    def fail_second(fd, name, content):
        calls.append(name)
        if len(calls) == 2:
            raise OSError("synthetic disk failure")
        return write(fd, name, content)

    monkeypatch.setattr(storage, "_write_file", fail_second)
    with pytest.raises(DocumentValidationError, match="prior output retained"):
        export(store, "md")
    assert (session / prior["relative_path"]).read_bytes() == original
    assert not list((session / "exports").glob(".stage-*"))
    monkeypatch.setattr(storage, "_write_file", write)
    assert export(store, "md")["sha256"]
    monkeypatch.setattr(storage, "MAX_EXPORTS", 2)
    with pytest.raises(DocumentCapacityError):
        export(store, "json")
    assert export(store) == prior  # exact good retry remains allowed at capacity


def test_bad_existing_artifact_is_not_silently_overwritten(tmp_path):
    store, session = seed(tmp_path)
    prior = export(store)
    path = session / prior["relative_path"]
    path.write_bytes(b"damaged")
    with pytest.raises(DocumentCorruptError):
        export(store)
    assert path.read_bytes() == b"damaged"


@pytest.mark.parametrize("change", ["source", "ownership", "draft", "shutdown"])
def test_guarded_revalidation_rejects_changes_during_off_lock_render(
    tmp_path, monkeypatch, change
):
    store, session = seed(tmp_path)
    render = storage.render_export

    def alter(snapshot, chosen):
        result = render(snapshot, chosen)
        if change == "source":
            (session / "transcript.jsonl").write_text(
                '{"type":"transcript","text":"new source"}\n'
            )
        elif change == "ownership":
            (session / ".active").write_text("unreadable owner marker")
        elif change == "shutdown":
            store.close()
        else:
            store.save_human_draft(
                "recording",
                kind="summary",
                payload={"text": "latest owner draft"},
                intent_id="human-1-changed",
                draft_sequence=1,
                expected_revision=0,
                expected_source_sha256=snapshot["source_digest"],
                expected_input_digest=snapshot.input_digest,
            )
        return result

    monkeypatch.setattr(storage, "render_export", alter)
    with pytest.raises((DocumentConflictError, DocumentReadOnlyError)):
        export(store)
    assert not (session / "exports").exists()


def test_traversal_stale_guards_and_live_owner_refuse_before_writes(tmp_path):
    store, session = seed(tmp_path)
    with pytest.raises(DocumentValidationError):
        create_export(
            store,
            "../outside",
            expected_revision=0,
            expected_source_sha256="a" * 64,
            expected_projection_digest="b" * 64,
            options=options(),
        )
    with pytest.raises(DocumentConflictError):
        export(store, expected_revision=99)
    with pytest.raises(DocumentConflictError):
        export(store, expected_source_sha256="0" * 64)
    with pytest.raises(DocumentConflictError):
        export(store, expected_projection_digest="0" * 64)
    (session / ".active").write_text("unreadable")
    with pytest.raises(DocumentReadOnlyError):
        export(store)
    assert not (session / "exports").exists()


def test_runtime_command_returns_only_verified_receipt(tmp_path):
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.runtime_protocol import CommandName, RuntimeCommand

    store, session = seed(tmp_path)
    snapshot = store.snapshot_for_job("recording", 0)
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    payload = {
        "recording_id": "recording",
        "expected_revision": 0,
        "expected_source_sha256": snapshot["source_digest"],
        "expected_projection_digest": snapshot.projection_digest,
        "options": asdict(options("json")),
    }
    try:
        response = runtime.dispatch(
            RuntimeCommand(CommandName.RECORDING_EXPORT, "export", payload=payload)
        )
        assert response.ok, response
        assert response.payload["options_digest"] == options("json").digest
        assert (session / response.payload["relative_path"]).exists()
        assert "Synthetic public text" not in json.dumps(response.payload)
        repeated = runtime.dispatch(
            RuntimeCommand(CommandName.RECORDING_EXPORT, "retry", payload=payload)
        )
        assert repeated.ok and repeated.payload == response.payload
    finally:
        runtime.shutdown()


def test_exports_survive_real_rename_and_phone_import_replay_discovery(tmp_path):
    from scarecrow.native_import import NativeImportStore, TerminalDisposition
    from scarecrow.session.rename_handoff import AddressBook
    from tests.test_native_import import _package

    local = tmp_path / "local"
    local.mkdir()
    store, session = seed(local)
    receipt = export(store)
    content = (session / receipt["relative_path"]).read_bytes()
    book = AddressBook(local, store_lock=store.session_lock)
    book.register("recording", "recording")
    moved = book.handoff(
        "recording", "renamed", session_lock=store.session_lock("recording")
    )
    assert moved.status == "renamed"
    assert (local / "renamed" / receipt["relative_path"]).read_bytes() == content
    assert store.load_document("renamed").session_id == "renamed"
    imports = NativeImportStore(tmp_path / "imports")
    package = _package(tmp_path)
    imported = imports.import_package(package)
    assert imported.disposition is TerminalDisposition.IMPORTED
    derived = imported.session_dir / "exports" / receipt["export_id"]
    derived.mkdir(parents=True)
    (derived / "recording.txt").write_bytes(content)
    replay = imports.import_package(package)
    assert replay.disposition is TerminalDisposition.DUPLICATE
    assert (derived / "recording.txt").read_bytes() == content


def test_production_discard_moves_whole_derived_directory(tmp_path):
    import threading

    from scarecrow.capture_executor.teardown import TeardownMixin

    store, session = seed(tmp_path)
    receipt = export(store)
    content = (session / receipt["relative_path"]).read_bytes()
    # Invoke the real post-drain discard commit with closed synthetic owners.
    owner = SimpleNamespace(
        _check_terminal_commit=lambda: None,
        _retire_terminal_sources=lambda: None,
        _terminal_condition=threading.Condition(),
        _lock=threading.Lock(),
        _capture_generation=1,
        _segment=1,
        commit_resources=lambda **_: None,
        _runtime_status=lambda *_: None,
    )
    synthetic_session = SimpleNamespace(session_dir=session, finalize=lambda: None)
    target = TeardownMixin._discard_locked(owner, None, synthetic_session)
    assert owner._discarded is True
    assert (
        tmp_path / ".discarded" / "recording" / receipt["relative_path"]
    ).read_bytes() == content
    assert target == str(tmp_path / ".discarded" / "recording")
    assert not session.exists()


def test_journal_only_change_invalidates_native_preview_guard_before_admission(
    tmp_path,
):
    from scarecrow.live_speaker_labels import append_ops
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.runtime_protocol import CommandName, RuntimeCommand

    store, session = seed(tmp_path)
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        first = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_READ,
                "before",
                payload={"session_id": "recording"},
            )
        )
        assert first.ok
        old = first.payload["projection_digest"]
        assert old == store.snapshot_for_job("recording", 0).projection_digest
        append_ops(session, [{"op": "exclude", "entry_id": "line_0"}])
        assert store.load_document("recording").revision == 0
        payload = {
            "recording_id": "recording",
            "expected_revision": 0,
            "expected_source_sha256": store.load_document("recording").source_sha256,
            "expected_projection_digest": old,
            "options": asdict(options("json")),
        }
        stale = runtime.dispatch(
            RuntimeCommand(CommandName.RECORDING_EXPORT, "stale", payload=payload)
        )
        assert not stale.ok and stale.error_code.value == "stale"
        assert not (session / "exports").exists()
        fresh = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_READ, "after", payload={"session_id": "recording"}
            )
        )
        assert fresh.ok and fresh.payload["projection_digest"] != old
        assert (
            fresh.payload["projection_digest"]
            == store.snapshot_for_job("recording", 0).projection_digest
        )
        good = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_EXPORT,
                "good",
                payload={
                    **payload,
                    "expected_projection_digest": fresh.payload["projection_digest"],
                },
            )
        )
        assert good.ok, good
        assert (
            json.loads((session / good.payload["relative_path"]).read_bytes())[
                "transcript"
            ]
            == []
        )
    finally:
        runtime.shutdown()

"""Causal shipment regressions on public synthetic bytes and an owned lease."""

import json
import os

import psutil
import pytest

from scarecrow.recording_document import (
    DocumentConflictError,
    DocumentCorruptError,
    DocumentReadOnlyError,
)
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.stored_snapshot import admission_events, admission_prompts
from tests.test_summary_pipeline_consumers import run
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


def edit(store, session, text="saved wording", mutation="edit", **changes):
    doc = store.load_document(session.name)
    entry = doc.entries[0]
    args = dict(
        edits=[
            dict(
                entry_id=entry.entry_id, expected_digest=entry.source_digest, text=text
            )
        ],
        mutation_id=mutation,
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
    )
    args.update(changes)
    return store.apply_edits(session.name, **args), args


def test_owned_active_pipeline_selects_without_releasing_archive_protection(
    tmp_path, monkeypatch
):
    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, session.name, 0, job, admission_id="lease", context_budget=4096
    )
    marker = {
        "owner": "local-capture",
        "pid": os.getpid(),
        "create_time": psutil.Process().create_time(),
        "phase": "summarize",
    }
    (session / ".active").write_text(json.dumps(marker))
    assert store.load_document(session.name).is_read_only
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *_a, **k: False)
    result = run(store, session, job, ExistingOwner(FakeCompletion()), admission)
    assert result.summary_path.parent.parent.name == "summary_versions"
    assert json.loads((session / ".active").read_text()) == marker
    doc = store.load_document(session.name)
    assert doc.is_read_only and doc.summary_selection
    with pytest.raises(DocumentReadOnlyError):
        edit(store, session)


@pytest.mark.parametrize(
    "change",
    ["edits", "expected_revision", "expected_source_sha256", "acknowledge_nonundoable"],
)
def test_edit_receipt_rejects_changed_intent(tmp_path, change):
    store, session, _ = synthetic(tmp_path)
    receipt, args = edit(store, session)
    assert receipt.request_digest
    assert store.apply_edits(session.name, **args) == receipt
    altered = dict(args)
    altered[change] = {
        "edits": [dict(args["edits"][0], text="different")],
        "expected_revision": 99,
        "expected_source_sha256": "b" * 64,
        "acknowledge_nonundoable": True,
    }[change]
    with pytest.raises(DocumentConflictError):
        store.apply_edits(session.name, **altered)


def test_legacy_receipt_cannot_prove_retry(tmp_path):
    store, session, _ = synthetic(tmp_path)
    _, args = edit(store, session)
    # Actual sidecar schema, not a mocked load operation.
    from scarecrow.recording_document import RECORDING_DOCUMENT_FILENAME

    path = session / RECORDING_DOCUMENT_FILENAME
    data = json.loads(path.read_text())
    for receipt in data["receipts"]:
        receipt.pop("request_digest", None)
    path.write_text(json.dumps(data))
    with pytest.raises(DocumentConflictError):
        store.apply_edits(session.name, **args)


def test_admission_contains_added_task_and_resolved_corrected_note(tmp_path):
    store, session, job = synthetic(tmp_path)
    events = [
        {"type": "note", "annotation_id": "note-a", "tag": "TASK", "text": "initial"},
        {
            "type": "annotation_update",
            "annotation_id": "note-a",
            "operation_id": "update",
            "text": "raw older update",
        },
        {"type": "segment_boundary"},
        {"type": "transcript", "source": "sys", "text": "segment two"},
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events)
    )
    doc = store.load_document(session.name)
    note = next(e for e in doc.entries if e.entry_type == "note")
    store.apply_edits(
        session.name,
        edits=[
            dict(
                entry_id=note.entry_id,
                expected_digest=note.source_digest,
                text="canonical saved correction",
            ),
            dict(
                entry_id="sidecar-task",
                entry_type="note",
                tag="TASK",
                text="added canonical task",
                source="sidecar",
            ),
        ],
        mutation_id="semantic",
        expected_revision=0,
        expected_source_sha256=doc.source_sha256,
    )
    admission = admit_generation(
        store, session.name, 1, job, admission_id="semantic", context_budget=4096
    )
    value = admission.to_dict()
    assert not any(
        e["type"] in {"annotation_update", "annotation_delete"}
        for e in admission_events(value)
    )
    assert any(
        e.get("text") == "canonical saved correction" for e in admission_events(value)
    )
    assert any(e.get("text") == "added canonical task" for e in admission_events(value))
    prompts = "\n".join(p["user"] for p in admission_prompts(value))
    assert "canonical saved correction" in prompts and "added canonical task" in prompts
    assert "raw older update" not in prompts
    assert sum(e["type"] == "segment_boundary" for e in admission_events(value)) == 1


def test_selected_summary_presentation_verifies_bundle_and_staleness(tmp_path):
    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, session.name, 0, job, admission_id="selected", context_budget=4096
    )
    outcome = generate_summary_version(
        store,
        admission,
        owner=ExistingOwner(FakeCompletion()),
        pdf_adapter=fake_pdf,
        select=True,
    )
    doc = store.load_document(session.name)
    assert doc.summary_text == outcome.version.summary
    assert doc.summary_text != (session / "summary.md").read_text()
    edit(store, session)
    doc = store.load_document(session.name)
    assert doc.summary_text == outcome.version.summary
    assert store.snapshot_for_job(session.name, doc.revision)["selected_summary_stale"]
    (session / "summary_versions" / "selected" / "summary.md").write_text("tampered")
    with pytest.raises(DocumentCorruptError):
        store.load_document(session.name)


def test_unowned_processing_marker_cannot_grant_summary_commit(tmp_path):
    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, session.name, 0, job, admission_id="foreign", context_budget=4096
    )
    (session / ".active").write_text(
        json.dumps(
            {
                "owner": "local-capture",
                "pid": os.getpid(),
                "create_time": -1,
                "phase": "summarize",
            }
        )
    )
    with pytest.raises(DocumentReadOnlyError):
        run(store, session, job, ExistingOwner(FakeCompletion()), admission)


def test_added_archived_task_enters_every_frozen_prompt(tmp_path):
    store, session, job = synthetic(tmp_path)
    doc = store.load_document(session.name)
    store.apply_edits(
        session.name,
        edits=[
            dict(
                entry_id="added-task",
                entry_type="note",
                tag="TASK",
                text="only canonical added task",
            )
        ],
        mutation_id="add-task",
        expected_revision=0,
        expected_source_sha256=doc.source_sha256,
    )
    value = admit_generation(
        store, session.name, 1, job, admission_id="task-input", context_budget=4096
    ).to_dict()
    assert any(
        e.get("text") == "only canonical added task" for e in admission_events(value)
    )
    assert "only canonical added task" in "\n".join(
        p["user"] for p in admission_prompts(value)
    )


def test_raw_annotation_history_cannot_override_archive_wording(tmp_path):
    store, session, job = synthetic(tmp_path)
    events = [
        dict(type="note", annotation_id="n", tag="TASK", text="first"),
        dict(
            type="annotation_update",
            annotation_id="n",
            operation_id="u",
            text="older update",
        ),
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events)
    )
    doc = store.load_document(session.name)
    note = doc.entries[0]
    store.apply_edits(
        session.name,
        edits=[
            dict(
                entry_id=note.entry_id,
                expected_digest=note.source_digest,
                text="final archived wording",
            )
        ],
        mutation_id="final-wording",
        expected_revision=0,
        expected_source_sha256=doc.source_sha256,
    )
    value = admit_generation(
        store, session.name, 1, job, admission_id="wording-input", context_budget=4096
    ).to_dict()
    prompts = "\n".join(p["user"] for p in admission_prompts(value))
    assert "final archived wording" in prompts and "older update" not in prompts


def test_selected_bundle_does_not_depend_on_legacy_summary(tmp_path):
    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, session.name, 0, job, admission_id="no-legacy", context_budget=4096
    )
    outcome = generate_summary_version(
        store,
        admission,
        owner=ExistingOwner(FakeCompletion()),
        pdf_adapter=fake_pdf,
        select=True,
    )
    (session / "summary.md").unlink()
    assert store.load_document(session.name).summary_text == outcome.version.summary


def test_edit_intent_matches_native_unicode_and_decimal_golden():
    from scarecrow.recording_document_receipts import edit_request_intent

    assert edit_request_intent(
        [
            dict(
                entry_id="note_é",
                text="Café e\u0301 😀 / " + chr(92) + '"',
                entry_type="note",
                source="sidecar",
                tag="TASK",
                elapsed=0.1,
            )
        ],
        7,
        "a" * 64,
        True,
    ) == ("3c31e9c854486f86b2d5c544b62747d99fb15711b84d78fb13ef1fbccdb82088")


def test_canonical_annotation_projection_is_idempotent_for_real_consumers(tmp_path):
    from scarecrow.annotations import project_annotations
    from scarecrow.recording_document_projection import project_events

    store, session, _ = synthetic(tmp_path)
    events = [
        dict(type="note", annotation_id="n", tag="TASK", text="first"),
        dict(
            type="annotation_update", annotation_id="n", operation_id="u", text="older"
        ),
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events)
    )
    doc = store.load_document(session.name)
    note = doc.entries[0]
    store.apply_edits(
        session.name,
        edits=[
            dict(
                entry_id=note.entry_id,
                expected_digest=note.source_digest,
                text="canonical",
            ),
            dict(entry_id="add", text="addition", entry_type="note"),
        ],
        mutation_id="projection",
        expected_revision=0,
        expected_source_sha256=doc.source_sha256,
    )
    projection = store.snapshot_for_job(session.name, 1).to_dict()
    once = project_events(project_annotations(events), projection)
    twice = project_events(once, projection)
    assert [e["text"] for e in once] == ["canonical", "addition"]
    assert [e["text"] for e in twice] == ["canonical", "addition"]


def test_real_session_phase_stamps_keep_current_owner_lease_until_pipeline_return(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from scarecrow.pipeline import run_native_post_session_pipeline
    from scarecrow.session import Session as ActualSession

    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, session.name, 0, job, admission_id="actual-session", context_budget=4096
    )
    marker = {
        "owner": "local-capture",
        "pid": os.getpid(),
        "create_time": psutil.Process().create_time(),
        "phase": "compress",
    }
    (session / ".active").write_text(json.dumps(marker))
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *_a, **k: False)
    result = run_native_post_session_pipeline(
        ActualSession.open_existing(session),
        n_segments=1,
        sys_audio_enabled=False,
        cfg=SimpleNamespace(OBSIDIAN_VAULT_DIR=None),
        request_decision=lambda kind, *_a, **k: SimpleNamespace(
            accepted=True,
            value={"tasks": ["human synthetic task"]} if kind == "task" else "accept",
            note="",
        ),
        progress_callback=lambda _: None,
        summary_job=job,
        document_store=store,
        component_processing_owner=ExistingOwner(FakeCompletion()),
        summary_admission=admission,
        pdf_adapter=fake_pdf,
    )
    retained = json.loads((session / ".active").read_text())
    assert all(retained[k] == marker[k] for k in ("owner", "pid", "create_time"))
    assert retained["phase"] == "review"
    assert store.load_document(session.name).is_read_only
    assert result.summary_path.parent.parent.name == "summary_versions"


def test_finalized_phase_none_claim_preserves_identity_and_refuses_concurrent_edit(
    tmp_path,
):
    from concurrent.futures import ThreadPoolExecutor

    from scarecrow.recording_document_store import RecordingDocumentStore
    from scarecrow.recording_summary_selection import processing_summary_lease
    from scarecrow.session import Session, read_active_marker

    session = Session(base_dir=tmp_path)
    session.append_event(dict(type="transcript", text="Original", source="mic"))
    session.finalize()
    original = session.transcript_path.read_bytes()
    before = read_active_marker(session.session_dir)
    assert before.get("phase") is None
    store = RecordingDocumentStore(tmp_path)
    with processing_summary_lease(session):
        current = read_active_marker(session.session_dir)
        assert current["phase"] == "compress"
        assert all(current[k] == before[k] for k in ("owner", "pid", "create_time"))
        session.stamp_active_phase("summarize")
        assert store.load_document(session.session_dir.name).is_read_only
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(edit, store, session.session_dir)
            with pytest.raises(DocumentReadOnlyError):
                future.result(timeout=5)
    assert session.transcript_path.read_bytes() == original
    assert session.active_marker_path.exists()


@pytest.mark.parametrize(
    "bad",
    [
        "owner",
        "pid",
        "created",
        "phase",
        "unfinished",
        "open",
        "malformed",
        "symlink",
        "missing-active",
    ],
)
def test_processing_lease_refuses_unowned_or_unfinished_marker(tmp_path, bad):
    from scarecrow.recording_summary_selection import processing_summary_lease
    from scarecrow.session import Session, read_active_marker

    session = Session(base_dir=tmp_path)
    session.append_event(dict(type="transcript", text="Original", source="mic"))
    if bad != "unfinished" and bad != "missing-active":
        session.finalize()
    marker = read_active_marker(session.session_dir)
    if bad in {"owner", "pid", "created", "phase"}:
        key, value = {
            "owner": ("owner", "foreign"),
            "pid": ("pid", os.getpid() + 10000),
            "created": ("create_time", -1),
            "phase": ("phase", "recording"),
        }[bad]
        marker[key] = value
        session.active_marker_path.write_text(json.dumps(marker))
    elif bad == "open":
        session._transcript_file = session.transcript_path.open("a")
    elif bad == "malformed":
        session.active_marker_path.write_text("not JSON")
    elif bad == "symlink":
        target = tmp_path / "foreign-marker"
        target.write_text(json.dumps(marker))
        session.active_marker_path.unlink()
        session.active_marker_path.symlink_to(target)
    elif bad == "missing-active":
        session.active_marker_path.unlink()
    before = (
        session.active_marker_path.read_bytes()
        if session.active_marker_path.exists()
        else None
    )
    transcript = session.transcript_path.read_bytes()
    try:
        with pytest.raises(DocumentReadOnlyError), processing_summary_lease(session):
            pytest.fail("unowned or unfinished capture gained processing lease")
        assert session.transcript_path.read_bytes() == transcript
        after = (
            session.active_marker_path.read_bytes()
            if session.active_marker_path.exists()
            else None
        )
        assert after == before
    finally:
        session.finalize()


@pytest.mark.parametrize("replace_at", ["before_stamp", "after_stamp"])
def test_processing_lease_refuses_marker_replacement(tmp_path, monkeypatch, replace_at):
    from scarecrow import session as session_module
    from scarecrow.recording_summary_selection import processing_summary_lease

    session = session_module.Session(base_dir=tmp_path)
    session.finalize()
    original = session_module.read_active_marker(session.session_dir)
    foreign = dict(original, owner="foreign")
    read_marker = session_module.read_active_marker
    stamp = session.stamp_active_phase
    calls = 0

    def racing_read(path):
        nonlocal calls
        calls += 1
        if calls == 2 and replace_at == "before_stamp":
            session.active_marker_path.write_text(json.dumps(foreign))
        return read_marker(path)

    def racing_stamp(phase):
        stamp(phase)
        if replace_at == "after_stamp":
            session.active_marker_path.write_text(json.dumps(foreign))

    monkeypatch.setattr(session_module, "read_active_marker", racing_read)
    monkeypatch.setattr(session, "stamp_active_phase", racing_stamp)
    with pytest.raises(DocumentReadOnlyError), processing_summary_lease(session):
        pytest.fail("changed marker gained lease")
    assert read_marker(session.session_dir) == foreign

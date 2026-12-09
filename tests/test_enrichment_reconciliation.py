"""Post-release reconciliation and exact immutable-source decision retention."""

from __future__ import annotations

import json

import pytest

from scarecrow.enrichment.persistence import RuntimeEnrichmentStore
from scarecrow.enrichment.runtime import EnrichmentRuntime
from scarecrow.enrichment.scheduler import MAX_RECONCILE_LINES, EnrichmentJob
from scarecrow.recording_document import RecordingEntryEdit
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.session.rename_handoff import AddressBook
from tests.test_enrichment_runtime import (
    ManualExecutor,
    catalog,
    loaded,
    make_live,
    release,
    store_for,
)


def _edit(runtime, entry_id, *, text, deleted=False):
    store = runtime.document_store
    doc = store.load_document("session-a", _resolve_summary=False)
    entry = next(e for e in doc.entries if e.entry_id == entry_id)
    return store.apply_edits(
        "session-a",
        mutation_id=f"edit-{doc.revision}",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        edits=[
            RecordingEntryEdit(
                entry_id,
                expected_digest=entry.source_digest,
                text=text,
                is_deleted=deleted,
            )
        ],
    )


def test_reconcile_waits_for_marker_release_and_preserves_unrelated_bytes(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    directory = capture.session.session_dir
    preserved = {
        name: b"unchanged synthetic evidence"
        for name in ("summary.md", "tasks.json", ".native-pipeline.json")
    }
    for name, raw in preserved.items():
        (directory / name).write_bytes(raw)
    preserved["transcript.jsonl"] = capture.session.transcript_path.read_bytes()
    runtime.enrichment.after_release(directory.name, session=capture.session)
    executor.run()
    assert not loaded(runtime).document.complete
    assert runtime.enrichment.job.status == "incomplete"
    assert directory.joinpath(".active").exists()
    release(runtime, capture)
    executor.run()
    assert loaded(runtime).document.complete
    assert all(
        (directory / name).read_bytes() == raw for name, raw in preserved.items()
    )
    runtime.shutdown()


def test_rebind_preserves_decision_for_exact_source_and_separate_doc_revision(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    document = loaded(runtime).document
    item = document.items[0]
    decided = store_for(runtime).decide(
        "accept-1",
        item.reference_id,
        0,
        "accepted",
        transcript_digest=document.transcript_digest,
    )
    capture.line("New Acme row")
    executor.run()
    current = loaded(runtime).document
    assert current.revision > decided.revision
    assert current.items[0].reference_id == item.reference_id
    assert current.items[0].state == "accepted"
    assert current.items[0].decision_revision == 1
    release(runtime, capture)
    _edit(runtime, "line_1", text="Meet Acme now plus a correction")
    runtime.enrichment.after_release("session-a", session=capture.session)
    executor.run()
    current = loaded(runtime).document
    assert current.complete
    assert current.transcript_revision == 1
    assert current.items[0].state == "accepted"
    assert current.history == decided.history
    runtime.shutdown()


def test_deleted_source_creates_no_proposal_and_existing_navigation_detaches(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    capture.line("Another Acme row")
    release(runtime, capture)
    _edit(runtime, "line_1", text="Meet Acme now", deleted=True)
    # Pending live work must read current corrections before proposing references.
    executor.run()
    result = loaded(runtime).document
    assert result.complete
    assert [i.source_id for i in result.items] == ["line_2"]
    runtime.shutdown()


def test_restart_uses_frozen_catalog_even_when_current_catalog_changed(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    first = loaded(runtime).document
    root = runtime.document_store.recordings_root
    runtime.enrichment.cancel()
    capture.session.release_active_marker()
    new_executor = ManualExecutor()
    service = EnrichmentRuntime(
        RecordingDocumentStore(root),
        lambda: AddressBook(root),
        lambda **_: None,
        catalog=catalog("Other", 2),
        executor=new_executor,
    )
    frozen = RuntimeEnrichmentStore(root, "session-a", "session-a").frozen_catalog()
    assert frozen.revision == 1
    service.job = EnrichmentJob(
        "session-a", "session-a", "restart", 7, frozen, confirmed=True, released=True
    )
    service._schedule(service.job)
    new_executor.run()
    current = loaded(runtime).document
    assert current.complete
    assert current.items == first.items
    assert current.catalog_revision == 1
    service.close()
    runtime.shutdown()


def test_immutable_source_change_refuses_rebind_and_preserves_exact_sidecar(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    directory = capture.session.session_dir
    before = (directory / "enrichment.json").read_bytes()
    release(runtime, capture)
    capture.session.force_flush()
    raw = capture.session.transcript_path.read_text()
    capture.session.transcript_path.write_text(
        raw.replace("Meet Acme now", "Different Acme text")
    )
    executor.run()
    assert (directory / "enrichment.json").read_bytes() == before
    assert loaded(runtime).status == "stale"
    assert runtime.enrichment.job.status == "incomplete"
    runtime.shutdown()


def test_rename_resolves_stable_key_and_does_not_retarget_another_directory(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    capture.binder.end()
    capture.session.release_active_marker()
    book = runtime.build_address_book()
    receipt = book.handoff(
        "session-a",
        "renamed-a",
        session_lock=runtime.document_store.session_lock("session-a"),
    )
    assert receipt.status == "renamed"
    storage = runtime.enrichment.storage(runtime.enrichment.job)
    assert storage.address == "renamed-a"
    assert storage.frozen_catalog() == catalog()
    assert (
        storage.load(loaded(runtime, "renamed-a").document.transcript_digest).status
        == "valid"
    )
    # A copied sidecar cannot be silently adopted at a replacement inode.
    directory = storage.directory
    replacement = directory.with_name("replacement")
    replacement.mkdir()
    for name in (
        "transcript.jsonl",
        "enrichment.json",
        "enrichment_catalog_snapshot.json",
    ):
        (replacement / name).write_bytes((directory / name).read_bytes())
    old = directory.with_name("original-retained")
    directory.rename(old)
    replacement.rename(directory)
    with pytest.raises(Exception, match=r"identity|changed"):
        RuntimeEnrichmentStore(
            directory.parent, directory.name, "session-a"
        ).frozen_catalog()
    runtime.shutdown()


@pytest.mark.parametrize("extra", [0, 1])
def test_post_release_ten_thousand_line_bound_is_explicit(tmp_path, extra):
    root = tmp_path / "recordings"
    directory = root / "many"
    directory.mkdir(parents=True)
    count = MAX_RECONCILE_LINES + extra
    (directory / "transcript.jsonl").write_text(
        "".join(
            json.dumps(
                {"type": "transcript", "text": f"No catalog mention {i}", "elapsed": i}
            )
            + "\n"
            for i in range(count)
        )
    )
    book = AddressBook(root)
    book.register("many", "many")
    executor = ManualExecutor()
    events = []
    service = EnrichmentRuntime(
        RecordingDocumentStore(root),
        lambda: AddressBook(root),
        lambda **e: events.append(e),
        executor=executor,
    )
    service.job = EnrichmentJob(
        "many", "many", "reconcile", 1, catalog(), confirmed=True, released=True
    )
    service._schedule(service.job)
    executor.run()
    doc = service.document_store.load_document("many", _resolve_summary=False)
    result = (
        RuntimeEnrichmentStore(root, "many", "many").load(doc.source_sha256).document
    )
    assert result is not None, service.job.error
    assert result.complete is (extra == 0)
    assert service.job.incomplete is bool(extra)
    batches = [e for e in events if e["status"] == "reconciling"]
    assert len(batches) == 100
    assert max(e["processed"] for e in batches) == MAX_RECONCILE_LINES
    service.close()


def test_missing_or_symlink_frozen_catalog_never_adopts_global_replacement(tmp_path):
    runtime, capture, executor = make_live(tmp_path)
    capture.line()
    executor.run()
    directory = capture.session.session_dir
    path = directory / "enrichment_catalog_snapshot.json"
    raw = path.read_bytes()
    path.unlink()
    assert loaded(runtime).status == "stale"
    target = directory / "owner-catalog-copy.json"
    target.write_bytes(raw)
    path.symlink_to(target)
    assert loaded(runtime).status == "stale"
    capture.line("Other Acme row")
    before = (directory / "enrichment.json").read_bytes()
    executor.run()
    assert (directory / "enrichment.json").read_bytes() == before
    assert target.read_bytes() == raw
    assert not executor.pending
    assert runtime.enrichment.job.status == "incomplete"
    runtime.shutdown()


def test_oversized_source_is_skipped_without_stopping_reconciliation(tmp_path):
    root = tmp_path / "recordings"
    directory = root / "many"
    directory.mkdir(parents=True)
    (directory / "transcript.jsonl").write_text(
        json.dumps({"type": "transcript", "text": "Acme" + "x" * (64 * 1024)})
        + "\n"
        + json.dumps({"type": "transcript", "text": "Meet Acme"})
        + "\n"
    )
    AddressBook(root).register("many", "many")
    executor = ManualExecutor()
    service = EnrichmentRuntime(
        RecordingDocumentStore(root),
        lambda: AddressBook(root),
        lambda **_: None,
        executor=executor,
    )
    service.job = EnrichmentJob(
        "many", "many", "reconcile", 1, catalog(), confirmed=True, released=True
    )
    service._schedule(service.job)
    executor.run()
    doc = service.document_store.load_document("many", _resolve_summary=False)
    result = RuntimeEnrichmentStore(root, "many", "many").load(doc.source_sha256)
    assert result.document is not None
    assert result.document.complete
    assert [item.source_id for item in result.document.items] == ["line_1"]
    assert service.job.skipped_entries == 1
    service.close()

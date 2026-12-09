"""Accepted reference exports bind exact noncreating evidence and publication races."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace

import pytest

from scarecrow.enrichment.catalog import CATALOG_FILENAME, _payload
from scarecrow.enrichment.codec import parse_enrichment_document, serialize_document
from scarecrow.enrichment.export_snapshot import freeze_export_references
from scarecrow.enrichment.matching import match_entries
from scarecrow.enrichment.persistence import FROZEN_FILENAME, RuntimeEnrichmentStore
from scarecrow.enrichment.sources import from_row
from scarecrow.enrichment.validation import MAX_SIDECAR_BYTES
from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentConflictError,
    DocumentValidationError,
    RecordingEntryEdit,
)
from scarecrow.recording_export import (
    ExportOptions,
    create_export,
    render_export,
    storage,
)
from tests.test_enrichment_runtime import catalog
from tests.test_recording_export import options
from tests.test_recording_export_storage import seed as plain_seed


def seed(tmp_path):
    store, session = plain_seed(tmp_path)
    (session / "transcript.jsonl").write_text(
        "".join(
            json.dumps(
                {
                    "type": "transcript",
                    "source": "sys",
                    "text": text,
                    "elapsed": i + 1.25,
                    "timestamp": "2026-10-20T12:00:00Z",
                }
            )
            + "\n"
            for i, text in enumerate(("Meet Acme", "Visit Acme", "Reject Acme"))
        )
    )
    snapshot = catalog()
    (tmp_path / CATALOG_FILENAME).write_text(json.dumps(_payload(snapshot)))
    store.enrichment_export_catalog = lambda: snapshot
    document = store.load_document("recording")
    enrichment = RuntimeEnrichmentStore(tmp_path, "recording", "recording")
    enrichment.freeze_catalog(snapshot)
    enrichment.create(document.source_sha256, snapshot)
    sources = {e.entry_id: from_row(e.to_dict()) for e in document.entries}
    proposals = match_entries("recording", snapshot, tuple(sources.values())).proposals
    enrichment.merge_proposals(
        proposals,
        transcript_digest=document.source_sha256,
        expected_revision=0,
        complete=True,
        source_entries=sources,
        catalog_snapshot=snapshot,
    )
    enrichment.decide(
        "accept-one",
        proposals[0].reference_id,
        0,
        "accepted",
        transcript_digest=document.source_sha256,
    )
    enrichment.decide(
        "reject-one",
        proposals[2].reference_id,
        0,
        "rejected",
        transcript_digest=document.source_sha256,
    )
    return store, session, snapshot, proposals[0]


def export(store, format="json", **overrides):
    doc = store.load_document("recording")
    values = dict(
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        expected_projection_digest=store.snapshot_for_job(
            "recording", doc.revision
        ).projection_digest,
        options=replace(options(format), references=True),
    )
    values.update(overrides)
    return create_export(store, "recording", **values)


def public(store, session, **kwargs):
    receipt = export(store, **kwargs)
    return receipt, (session / receipt["relative_path"]).read_bytes()


@pytest.mark.parametrize("format", ["md", "txt", "json"])
def test_only_accepted_current_metadata_and_exact_evidence_are_exported(
    tmp_path, format
):
    store, session, snapshot, item = seed(tmp_path)
    receipt, raw = public(store, session, format=format)
    expected = {
        "reference_id": item.reference_id,
        "recording_id": "recording",
        "source_id": item.source_id,
        "source_digest": item.source_digest,
        "span": {"entry_id": item.source_id, "start": 5, "end": 9},
        "surface": "Acme",
        "timestamp": item.timestamp,
        "elapsed": 1.25,
        "catalog_id": snapshot.catalog_id,
        "catalog_revision": 1,
        "catalog_entry_id": item.catalog_entry_id,
        "display_name": item.display_name,
        "metadata": dict(item.metadata),
        "url": item.url,
        "decision_revision": 1,
        "mapping_status": "exact",
        "effective_start": 5,
        "effective_end": 9,
    }
    text = raw.decode()
    rows = (
        json.loads(raw)["references"]
        if format == "json"
        else json.loads(
            text.split("References\n\n", 1)[1]
            .removeprefix("```json\n")
            .removesuffix("```\n")
        )
    )
    assert rows == [expected]
    evidence = receipt["enrichment"]
    assert evidence["state"] == "present"
    assert (
        evidence["sidecar_sha256"]
        == hashlib.sha256((session / "enrichment.json").read_bytes()).hexdigest()
    )
    assert (
        evidence["frozen_catalog_sha256"]
        == hashlib.sha256((session / FROZEN_FILENAME).read_bytes()).hexdigest()
    )
    assert (
        evidence["current_catalog_sha256"]
        == hashlib.sha256((tmp_path / CATALOG_FILENAME).read_bytes()).hexdigest()
    )
    assert (
        evidence["catalog"]
        == evidence["current_catalog"]
        == dict(catalog_id=snapshot.catalog_id, revision=1, digest=snapshot.digest)
    )
    assert (
        json.loads(
            (session / receipt["relative_path"]).with_name("manifest.json").read_bytes()
        )
        == receipt
    )
    assert receipt == export(store, format)


@pytest.mark.parametrize(
    "change", ["sidecar", "frozen", "catalog", "remove", "projection", "getters"]
)
def test_snapshot_swap_during_off_lock_render_never_publishes(
    tmp_path, monkeypatch, change
):
    store, session, _, _ = seed(tmp_path)
    render = storage.render_export

    def swap(*args, **kwargs):
        result = render(*args, **kwargs)
        if change == "sidecar":
            path = session / "enrichment.json"
            path.write_bytes(path.read_bytes() + b" ")
        elif change == "frozen":
            path = session / FROZEN_FILENAME
            path.write_bytes(path.read_bytes() + b" ")
        elif change == "catalog":
            path = tmp_path / CATALOG_FILENAME
            path.write_bytes(path.read_bytes() + b" ")
        elif change == "remove":
            (tmp_path / CATALOG_FILENAME).unlink()
        elif change == "getters":
            store.enrichment_export_catalog = lambda: None
        else:
            doc = store.load_document("recording")
            entry = doc.entries[0]
            store.apply_edits(
                "recording",
                mutation_id="race-edit",
                expected_revision=0,
                expected_source_sha256=doc.source_sha256,
                edits=[
                    RecordingEntryEdit(
                        entry.entry_id, entry.source_digest, text="Changed"
                    )
                ],
            )
        return result

    monkeypatch.setattr(storage, "render_export", swap)
    with pytest.raises(DocumentConflictError):
        export(store)
    assert not (session / "exports").exists()


def test_last_publication_boundary_revalidates_exact_sidecar(tmp_path, monkeypatch):
    store, session, _, _ = seed(tmp_path)
    write = storage._write_file

    def swap(*args):
        write(*args)
        if args[1] == "manifest.json":
            path = session / "enrichment.json"
            path.write_bytes(path.read_bytes() + b" ")

    monkeypatch.setattr(storage, "_write_file", swap)
    with pytest.raises(DocumentConflictError):
        export(store)
    assert list((session / "exports").iterdir()) == [session / "exports/.lock"]


@pytest.mark.parametrize(
    "change", ["revision", "source", "catalog-removal", "catalog-absent", "unavailable"]
)
def test_stale_or_removed_evidence_never_exports_old_urls(tmp_path, change):
    store, session, snapshot, _ = seed(tmp_path)
    if change in {"revision", "source"}:
        path = session / "enrichment.json"
        doc = parse_enrichment_document(path.read_bytes())
        path.write_bytes(
            serialize_document(
                replace(
                    doc,
                    **{
                        "transcript_revision"
                        if change == "revision"
                        else "transcript_digest": 1
                        if change == "revision"
                        else "a" * 64
                    },
                )
            )
        )
    elif change == "catalog-removal":
        current = type(snapshot)(snapshot.catalog_id, 2, ())
        (tmp_path / CATALOG_FILENAME).write_text(json.dumps(_payload(current)))
        store.enrichment_export_catalog = lambda: current
    elif change == "catalog-absent":
        (tmp_path / CATALOG_FILENAME).unlink()
    else:
        store.enrichment_export_catalog = lambda: None
    receipt, raw = public(store, session)
    assert json.loads(raw)["references"] == []
    assert b"https://" not in raw
    assert receipt["enrichment"]["state"] in {"present", "stale", "unavailable"}


@pytest.mark.parametrize("name", ["enrichment.json", FROZEN_FILENAME, "current"])
@pytest.mark.parametrize("failure", ["symlink", "oversize", "malformed", "duplicate"])
def test_strict_nofollow_capacity_schema_duplicate_bounds(tmp_path, name, failure):
    store, session, _, _ = seed(tmp_path)
    path = tmp_path / CATALOG_FILENAME if name == "current" else session / name
    if failure == "symlink":
        other = tmp_path / "outside"
        other.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(other)
    elif failure == "oversize":
        path.write_bytes(b" " * (MAX_SIDECAR_BYTES + 1))
    elif failure == "malformed":
        path.write_bytes(b'{"schema":999}')
    else:
        raw = path.read_bytes()
        path.write_bytes(b'{"schema":1,' + raw[1:])
    with pytest.raises((DocumentValidationError, DocumentCapacityError)):
        export(store)
    assert not (session / "exports").exists()


def test_absence_and_default_off_never_construct_enrichment_state(
    tmp_path, monkeypatch
):
    store, session = plain_seed(tmp_path)

    def forbidden(*args, **kwargs):
        raise AssertionError("export must not create an enrichment store or permit")

    monkeypatch.setattr(RuntimeEnrichmentStore, "__init__", forbidden)
    store.enrichment_export_catalog = forbidden
    snapshot = store.snapshot_for_job("recording", 0)
    expected = render_export(snapshot, options("json"), session_dir=session)
    receipt, raw = public(store, session, options=options("json"))
    assert raw == expected.content and receipt["export_id"] == expected.export_id
    assert "enrichment" not in receipt
    receipt, raw = public(store, session)
    assert receipt["enrichment"]["state"] == "absent"
    assert json.loads(raw)["references"] == []
    assert not list(tmp_path.rglob("*enrichment*"))


def test_byte_identity_changes_even_with_identical_accepted_public_rows(tmp_path):
    store, session, _, _ = seed(tmp_path)
    first, raw = public(store, session)
    path = session / "enrichment.json"
    path.write_bytes(path.read_bytes() + b"\n")
    second, again = public(store, session)
    assert raw == again and first["export_id"] != second["export_id"]
    assert first["enrichment"] != second["enrichment"]


def test_legacy_options_and_subtitle_switch_identity_are_unchanged():
    legacy = asdict(options())
    legacy.pop("references")
    old = ExportOptions.from_dict(legacy)
    assert (
        not old.references
        and old.digest == hashlib.sha256(storage.canonical(legacy)).hexdigest()
    )
    assert ExportOptions.from_dict({**legacy, "references": False}) == old
    assert replace(old, references=True).digest != old.digest
    for value in [1, None, "true", [], {}]:
        with pytest.raises(DocumentValidationError):
            ExportOptions.from_dict({**legacy, "references": value})
    for format in ["srt", "vtt"]:
        assert (
            replace(old, format=format).digest
            == replace(old, format=format, references=True).digest
        )


def test_frozen_reader_does_not_reopen_sidecar_for_render(tmp_path, monkeypatch):
    store, session, _, _ = seed(tmp_path)
    snapshot = store.snapshot_for_job("recording", 0)
    with store._lock_session(session):
        frozen = freeze_export_references(store, session, snapshot)
    (session / "enrichment.json").write_bytes(b"invalid after freeze")
    result = render_export(
        snapshot,
        replace(options("json"), references=True),
        session_dir=session,
        references=frozen,
    )
    assert len(json.loads(result.content)["references"]) == 1
    assert json.loads(result.references_identity_json) == frozen.identity


@pytest.mark.parametrize("change", ["deleted", "excluded", "catalog-cache", "metadata"])
def test_current_projection_and_frozen_metadata_are_required(tmp_path, change):
    store, session, snapshot, item = seed(tmp_path)
    if change == "deleted":
        doc = store.load_document("recording")
        entry = doc.entries[0]
        store.apply_edits(
            "recording",
            mutation_id="delete",
            expected_revision=0,
            expected_source_sha256=doc.source_sha256,
            edits=[
                RecordingEntryEdit(
                    entry.entry_id,
                    entry.source_digest,
                    text=entry.text,
                    is_deleted=True,
                )
            ],
        )
        path = session / "enrichment.json"
        document = parse_enrichment_document(path.read_bytes())
        path.write_bytes(serialize_document(replace(document, transcript_revision=1)))
    elif change == "excluded":
        from scarecrow.live_speaker_labels import append_ops

        append_ops(session, [{"op": "exclude", "entry_id": item.source_id}])
    elif change == "catalog-cache":
        current = type(snapshot)(snapshot.catalog_id, 2, ())
        (tmp_path / CATALOG_FILENAME).write_text(json.dumps(_payload(current)))
    else:
        path = session / "enrichment.json"
        document = json.loads(path.read_bytes())
        document["items"][0]["url"] = "https://example.test/forged"
        path.write_text(json.dumps(document))
        with pytest.raises(DocumentValidationError):
            export(store)
        return
    _, raw = public(store, session)
    assert json.loads(raw)["references"] == []
    assert b"https://" not in raw


def test_reference_and_gap_fill_rendering_stay_outside_document_lock(
    tmp_path, monkeypatch
):
    from contextlib import contextmanager

    store, _session, _, _ = seed(tmp_path)
    lock = store._lock_session
    render = storage.render_export
    held = 0

    @contextmanager
    def tracked(*args, **kwargs):
        nonlocal held
        with lock(*args, **kwargs):
            held += 1
            try:
                yield
            finally:
                held -= 1

    def checked(*args, **kwargs):
        assert held == 0
        assert kwargs["references"] is not None and kwargs["recovered"] is not None
        return render(*args, **kwargs)

    monkeypatch.setattr(store, "_lock_session", tracked)
    monkeypatch.setattr(storage, "render_export", checked)
    assert export(store)["enrichment"]["state"] == "present"


def test_catalog_identity_is_content_bound_independent_of_entry_order(tmp_path):
    from scarecrow.enrichment.models import CatalogEntry, CatalogSnapshot

    store, session, snapshot, _ = seed(tmp_path)
    entries = (*snapshot.entries, CatalogEntry("aaa", "Another", ("Other",)))
    current = CatalogSnapshot(snapshot.catalog_id, 2, entries)
    (tmp_path / CATALOG_FILENAME).write_text(json.dumps(_payload(current)))
    store.enrichment_export_catalog = lambda: CatalogSnapshot(
        current.catalog_id, current.revision, tuple(reversed(entries))
    )
    receipt, raw = public(store, session)
    assert receipt["enrichment"]["state"] == "present"
    assert len(json.loads(raw)["references"]) == 1


def test_reconciled_correction_preserves_original_span_and_exports_current_mapping(
    tmp_path,
):
    store, session, _, item = seed(tmp_path)
    doc = store.load_document("recording")
    entry = doc.entries[0]
    store.apply_edits(
        "recording",
        mutation_id="prefix",
        expected_revision=0,
        expected_source_sha256=doc.source_sha256,
        edits=[
            RecordingEntryEdit(
                entry.entry_id, entry.source_digest, text="Please Meet Acme"
            )
        ],
    )
    path = session / "enrichment.json"
    document = parse_enrichment_document(path.read_bytes())
    path.write_bytes(serialize_document(replace(document, transcript_revision=1)))
    receipt, raw = public(store, session)
    row = json.loads(raw)["references"][0]
    assert row["source_id"] == item.source_id
    assert row["source_digest"] == item.source_digest
    assert row["span"] == {"entry_id": item.source_id, "start": 5, "end": 9}
    assert row["effective_start"] == 12 and row["effective_end"] == 16
    assert row["timestamp"] == item.timestamp and row["elapsed"] == 1.25
    assert receipt["enrichment"]["transcript_revision"] == 1


@pytest.mark.parametrize("flag", ["is_hidden", "split_hidden", "is_deleted"])
def test_reference_visibility_matches_the_public_transcript_filter(tmp_path, flag):
    from scarecrow.recording_document_snapshot import RecordingJobSnapshot

    store, session, _, _ = seed(tmp_path)
    value = store.snapshot_for_job("recording", 0).to_dict()
    value["effective_transcript"][0][flag] = True
    snapshot = RecordingJobSnapshot(json.dumps(value).encode())
    with store._lock_session(session):
        frozen = freeze_export_references(store, session, snapshot)
    assert frozen.rows == []


def test_oversized_source_is_omitted_and_counted_in_export_snapshot(tmp_path):
    from types import SimpleNamespace

    from scarecrow.enrichment.commands import _target
    from scarecrow.recording_document_snapshot import RecordingJobSnapshot
    from scarecrow.runtime_protocol import RuntimeState

    store, session, snapshot_catalog, item = seed(tmp_path)
    document = store.load_document("recording")
    value = store.snapshot_for_job("recording", 0).to_dict()
    text = "Acme" + "x" * (64 * 1024)
    oversized_document = replace(
        document,
        entries=tuple(
            replace(entry, original_text=text, text=text)
            if entry.entry_id == item.source_id
            else entry
            for entry in document.entries
        ),
    )
    store.load_document = lambda *_args, **_kwargs: oversized_document

    service = SimpleNamespace(
        catalog=snapshot_catalog,
        resolve=lambda *_args: "recording",
        job=None,
        settings=SimpleNamespace(mode="local_catalog"),
    )
    runtime = SimpleNamespace(
        enrichment=service,
        document_store=store,
        state=RuntimeState.IDLE,
        capture=SimpleNamespace(session=None),
    )
    command_result = _target(
        runtime,
        {"recording_id": "recording", "cursor": 0, "limit": 20},
        "read",
    )

    for row in value["entries"]:
        if row["entry_id"] == item.source_id:
            row["original_text"] = text
            row["text"] = text
    for row in value["effective_transcript"]:
        if row["entry_id"] == item.source_id:
            row["text"] = text
    snapshot = RecordingJobSnapshot(json.dumps(value).encode())
    with store._lock_session(session):
        frozen = freeze_export_references(store, session, snapshot)
    assert all(row["source_id"] != item.source_id for row in command_result["items"])
    assert command_result["skipped_entries"] == 1
    assert frozen.rows == []
    assert frozen.identity["skipped_entries"] == 1

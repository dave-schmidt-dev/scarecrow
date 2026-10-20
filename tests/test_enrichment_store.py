"""Bounded sidecar identity, atomicity and restart-safe decision tests."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace

import pytest

from scarecrow.enrichment.matching import match_entries, project_reference
from scarecrow.enrichment.models import CatalogEntry, CatalogSnapshot, SourceEntry
from scarecrow.enrichment.store import SIDECAR_FILENAME, EnrichmentStore
from scarecrow.enrichment.validation import (
    MAX_DECISION_HISTORY,
    MAX_ITEMS,
    MAX_SIDECAR_BYTES,
    EnrichmentCapacityError,
    EnrichmentConflictError,
    EnrichmentError,
    parse_enrichment_document,
)
from scarecrow.transcript_spans import Span

TRANSCRIPT_DIGEST = hashlib.sha256(b"synthetic immutable transcript").hexdigest()


def _snapshot() -> CatalogSnapshot:
    return CatalogSnapshot(
        "catalog-1",
        1,
        (
            CatalogEntry(
                "company-1",
                "Acme Corporation",
                ("Acme",),
                (("kind", "organization"),),
                "https://example.test/acme",
            ),
        ),
    )


def _source(text: str = "Meet Acme now", **kwargs) -> SourceEntry:
    return SourceEntry(
        "line-1",
        hashlib.sha256(b"line-1 bytes").hexdigest(),
        "Meet Acme now",
        kwargs.pop("effective_text", text),
        timestamp="2026-10-20T12:00:00Z",
        **kwargs,
    )


def _store(tmp_path) -> tuple[EnrichmentStore, CatalogSnapshot, SourceEntry, object]:
    root = tmp_path / "recordings"
    recording = root / "session-a"
    recording.mkdir(parents=True)
    (recording / "transcript.jsonl").write_text('{"text":"Meet Acme now"}\n')
    store = EnrichmentStore(root, "session-a", "recording-1")
    snapshot = _snapshot()
    source = _source()
    proposal = match_entries("recording-1", snapshot, (source,)).proposals[0]
    return store, snapshot, source, proposal


def test_sidecar_create_merge_stale_binding_and_invalid_span(tmp_path) -> None:
    store, snapshot, source, proposal = _store(tmp_path)
    assert store.load(TRANSCRIPT_DIGEST).status == "absent"
    empty = store.create(TRANSCRIPT_DIGEST, snapshot)
    assert empty.revision == 0
    merged = store.merge_proposals(
        (proposal,),
        transcript_digest=TRANSCRIPT_DIGEST,
        expected_revision=0,
        complete=True,
        source_entries={source.source_id: source},
        catalog_snapshot=snapshot,
    )
    assert merged.complete is True
    assert merged.items == (proposal,)
    assert store.load("0" * 64).status == "stale"

    bad = replace(
        proposal, span=Span(source.source_id, 0, len(source.original_text) + 1)
    )
    before = (store.directory / SIDECAR_FILENAME).read_bytes()
    with pytest.raises(EnrichmentError, match="span"):
        store.merge_proposals(
            (bad,),
            transcript_digest=TRANSCRIPT_DIGEST,
            expected_revision=merged.revision,
            complete=False,
            source_entries={source.source_id: source},
            catalog_snapshot=snapshot,
        )
    assert (store.directory / SIDECAR_FILENAME).read_bytes() == before
    with pytest.raises(EnrichmentConflictError, match="revision changed"):
        store.merge_proposals(
            (proposal,),
            transcript_digest=TRANSCRIPT_DIGEST,
            expected_revision=0,
            complete=True,
            source_entries={source.source_id: source},
            catalog_snapshot=snapshot,
        )


def test_store_rejects_catalog_metadata_not_from_the_frozen_snapshot(tmp_path) -> None:
    store, snapshot, source, proposal = _store(tmp_path)
    store.create(TRANSCRIPT_DIGEST, snapshot)
    fabricated = replace(proposal, url="https://example.test/other")
    with pytest.raises(EnrichmentConflictError, match="frozen recording"):
        store.merge_proposals(
            (fabricated,),
            transcript_digest=TRANSCRIPT_DIGEST,
            expected_revision=0,
            complete=True,
            source_entries={source.source_id: source},
            catalog_snapshot=snapshot,
        )
    loaded = store.load(TRANSCRIPT_DIGEST)
    assert loaded.status == "valid"
    assert loaded.document.items == ()


def test_sidecar_rejects_reference_id_retargeting(tmp_path) -> None:
    store, snapshot, source, proposal = _store(tmp_path)
    store.create(TRANSCRIPT_DIGEST, snapshot)
    store.merge_proposals(
        (proposal,),
        transcript_digest=TRANSCRIPT_DIGEST,
        expected_revision=0,
        complete=True,
        source_entries={source.source_id: source},
        catalog_snapshot=snapshot,
    )
    sidecar = store.directory / SIDECAR_FILENAME
    value = json.loads(sidecar.read_text(encoding="utf-8"))
    value["items"][0]["reference_id"] = "ref_" + "0" * 64
    sidecar.write_text(json.dumps(value), encoding="utf-8")
    result = store.load(TRANSCRIPT_DIGEST)
    assert result.status == "invalid"
    assert "reference ID" in result.error


def test_decide_duplicate_undo_and_aba_guards_survive_restart(tmp_path) -> None:
    store, snapshot, source, proposal = _store(tmp_path)
    store.create(TRANSCRIPT_DIGEST, snapshot)
    doc = store.merge_proposals(
        (proposal,),
        transcript_digest=TRANSCRIPT_DIGEST,
        expected_revision=0,
        complete=True,
        source_entries={source.source_id: source},
        catalog_snapshot=snapshot,
    )
    accepted = store.decide(
        "command-1",
        proposal.reference_id,
        0,
        "accepted",
        transcript_digest=TRANSCRIPT_DIGEST,
    )
    assert accepted.items[0].state == "accepted"
    assert accepted.items[0].decision_revision == 1
    assert (
        store.decide(
            "command-1",
            proposal.reference_id,
            0,
            "accepted",
            transcript_digest=TRANSCRIPT_DIGEST,
        )
        == accepted
    )
    with pytest.raises(EnrichmentConflictError, match="reused"):
        store.decide(
            "command-1",
            proposal.reference_id,
            0,
            "rejected",
            transcript_digest=TRANSCRIPT_DIGEST,
        )
    with pytest.raises(EnrichmentConflictError, match="revision changed"):
        store.decide(
            "stale",
            proposal.reference_id,
            0,
            "rejected",
            transcript_digest=TRANSCRIPT_DIGEST,
        )

    undone = store.undo(
        "command-2", proposal.reference_id, 1, transcript_digest=TRANSCRIPT_DIGEST
    )
    assert undone.items[0].state == "proposed"
    assert undone.items[0].decision_revision == 2
    reopened = EnrichmentStore(store.recordings_root, store.address, store.recording_id)
    loaded = reopened.load(TRANSCRIPT_DIGEST)
    assert loaded.status == "valid"
    assert loaded.document == undone
    with pytest.raises(EnrichmentConflictError, match="reversible"):
        reopened.undo(
            "command-3", proposal.reference_id, 2, transcript_digest=TRANSCRIPT_DIGEST
        )
    rejected = reopened.decide(
        "command-3",
        proposal.reference_id,
        2,
        "rejected",
        transcript_digest=TRANSCRIPT_DIGEST,
    )
    assert rejected.items[0].state == "rejected"
    with pytest.raises(EnrichmentConflictError, match="revision changed"):
        reopened.undo(
            "command-4", proposal.reference_id, 1, transcript_digest=TRANSCRIPT_DIGEST
        )
    restored = reopened.undo(
        "command-4", proposal.reference_id, 3, transcript_digest=TRANSCRIPT_DIGEST
    )
    assert restored.items[0].state == "proposed"
    assert restored.items[0].decision_revision == 4
    assert restored.revision > doc.revision
    assert reopened.load(TRANSCRIPT_DIGEST).status == "valid"


def test_mapping_uses_original_codepoint_spans_and_catalog_availability(
    tmp_path,
) -> None:
    store, snapshot, source, proposal = _store(tmp_path)
    store.create(TRANSCRIPT_DIGEST, snapshot)
    store.merge_proposals(
        (proposal,),
        transcript_digest=TRANSCRIPT_DIGEST,
        expected_revision=0,
        complete=True,
        source_entries={source.source_id: source},
        catalog_snapshot=snapshot,
    )
    accepted = store.decide(
        "accept",
        proposal.reference_id,
        0,
        "accepted",
        transcript_digest=TRANSCRIPT_DIGEST,
    ).items[0]
    assert project_reference(accepted, source, snapshot).mapping_status == "exact"
    assert (
        project_reference(
            accepted, replace(source, effective_text="Before: Meet Acme now"), snapshot
        ).mapping_status
        == "shifted"
    )
    assert (
        project_reference(
            accepted, replace(source, effective_text="Meet Acxiom now"), snapshot
        ).mapping_status
        == "degraded"
    )
    detached = project_reference(
        accepted, replace(source, effective_text="Meet now"), snapshot
    )
    assert detached.mapping_status == "detached"
    assert detached.exportable is False
    deleted_catalog = CatalogSnapshot("catalog-1", 2, ())
    unavailable = project_reference(accepted, source, deleted_catalog)
    assert unavailable.catalog_available is False
    assert unavailable.exportable is False
    assert (
        project_reference(
            accepted, replace(source, source_digest="0" * 64), snapshot
        ).mapping_status
        == "detached"
    )
    assert accepted.reference_id == proposal.reference_id


def test_interrupted_sidecar_publish_preserves_previous_valid_bytes(
    tmp_path, monkeypatch
) -> None:
    import scarecrow.enrichment.store as store_module

    store, snapshot, source, proposal = _store(tmp_path)
    store.create(TRANSCRIPT_DIGEST, snapshot)
    before = (store.directory / SIDECAR_FILENAME).read_bytes()

    def interrupt(*_args, **_kwargs):
        raise OSError("simulated interruption before atomic publish")

    monkeypatch.setattr(store_module, "atomic_publish", interrupt)
    with pytest.raises(OSError, match="simulated interruption"):
        store.merge_proposals(
            (proposal,),
            transcript_digest=TRANSCRIPT_DIGEST,
            expected_revision=0,
            complete=False,
            source_entries={source.source_id: source},
            catalog_snapshot=snapshot,
        )
    assert (store.directory / SIDECAR_FILENAME).read_bytes() == before
    assert store.load(TRANSCRIPT_DIGEST).status == "valid"


def test_sidecar_reports_symlink_oversize_and_unknown_schema(tmp_path) -> None:
    store, snapshot, _, _ = _store(tmp_path)
    store.create(TRANSCRIPT_DIGEST, snapshot)
    sidecar = store.directory / SIDECAR_FILENAME
    target = store.directory / "other.json"
    target.write_text("{}", encoding="utf-8")
    sidecar.unlink()
    sidecar.symlink_to(target)
    assert store.load(TRANSCRIPT_DIGEST).status == "invalid"
    assert target.read_text(encoding="utf-8") == "{}"

    sidecar.unlink()
    sidecar.write_bytes(b" " * (MAX_SIDECAR_BYTES + 1))
    assert store.load(TRANSCRIPT_DIGEST).status == "invalid"
    sidecar.write_text('{"schema":2}', encoding="utf-8")
    invalid = store.load(TRANSCRIPT_DIGEST)
    assert invalid.status == "invalid"
    assert "schema" in invalid.error


@pytest.mark.parametrize(
    ("field", "count"),
    (("items", MAX_ITEMS + 1), ("history", MAX_DECISION_HISTORY + 1)),
)
def test_sidecar_count_limits_are_rejected_before_item_parsing(field, count) -> None:
    envelope = {
        "schema": 1,
        "recording_id": "recording-1",
        "transcript_digest": TRANSCRIPT_DIGEST,
        "catalog_id": "catalog-1",
        "catalog_revision": 1,
        "catalog_digest": "0" * 64,
        "revision": 0,
        "complete": False,
        "items": [],
        "history": [],
    }
    envelope[field] = [{}] * count
    with pytest.raises(EnrichmentCapacityError, match="count exceeds"):
        parse_enrichment_document(json.dumps(envelope).encode("utf-8"))

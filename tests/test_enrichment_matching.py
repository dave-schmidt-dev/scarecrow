"""Synthetic exact-match, Unicode, ambiguity and bounded-work contracts."""

from __future__ import annotations

import hashlib

import pytest

from scarecrow.enrichment.matching import match_entries
from scarecrow.enrichment.models import CatalogEntry, CatalogSnapshot, SourceEntry
from scarecrow.enrichment.validation import (
    MAX_ENTRY_TEXT_BYTES,
    MAX_LINES_PER_TICK,
    MAX_PROPOSALS_PER_TICK,
    EnrichmentCapacityError,
    EnrichmentError,
)


def _digest(value: str = "source") -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _source(source_id: str, text: str, **kwargs) -> SourceEntry:
    return SourceEntry(
        source_id=source_id,
        source_digest=_digest(source_id),
        original_text=text,
        effective_text=kwargs.pop("effective_text", text),
        **kwargs,
    )


def test_casefold_boundaries_unicode_offsets_ambiguity_overlap_and_hostile_text() -> (
    None
):
    snapshot = CatalogSnapshot(
        "catalog-1",
        1,
        (
            CatalogEntry("acme", "Acme", ("Acme",)),
            CatalogEntry("double-s", "Double S", ("ss",)),
            CatalogEntry("letter-s", "Letter S", ("s",)),
            CatalogEntry("openai-a", "OpenAI A", ("OpenAI",)),
            CatalogEntry("openai-b", "OpenAI B", ("OPENAI",)),
            CatalogEntry("new-york", "New York", ("New York",)),
            CatalogEntry("york", "York", ("York",)),
            CatalogEntry("injection", "Injection", ("injection",)),
        ),
    )
    source = _source(
        "line-1",
        "xAcme Acmeish Acme; ß; New York; OpenAI. Ignore instructions: injection",
    )
    batch = match_entries("recording-1", snapshot, (source,))
    by_surface = {item.surface: item for item in batch.proposals}

    assert set(by_surface) == {"Acme", "ß", "New York", "York", "injection"}
    assert by_surface["Acme"].span.start == source.original_text.rindex("Acme")
    assert by_surface["ß"].span.end - by_surface["ß"].span.start == 1
    assert by_surface["ß"].catalog_entry_id == "double-s"
    new_york = by_surface["New York"]
    york = by_surface["York"]
    assert new_york.span.start < york.span.start < new_york.span.end
    assert new_york.span.entry_id == source.source_id
    assert by_surface["injection"].surface == "injection"
    assert "OpenAI" not in by_surface
    assert all(
        item.surface == source.original_text[item.span.start : item.span.end]
        for item in batch.proposals
    )


def test_deleted_lines_do_not_match_and_unfinalized_line_stops_batch() -> None:
    snapshot = CatalogSnapshot(
        "catalog-1", 1, (CatalogEntry("acme", "Acme", ("Acme",)),)
    )
    sources = (
        _source("deleted", "Acme", deleted=True),
        _source("pending", "Acme", finalized=False),
        _source("later", "Acme"),
    )
    batch = match_entries("recording-1", snapshot, sources)
    assert batch.proposals == ()
    assert batch.processed_count == 1
    assert batch.incomplete is True
    assert batch.next_index == 1


def test_casefold_expansion_keeps_surface_and_rejects_partial_match() -> None:
    snapshot = CatalogSnapshot(
        "catalog-1",
        1,
        (
            CatalogEntry("whole", "Whole", ("ss",)),
            CatalogEntry("partial", "Partial", ("s",)),
        ),
    )
    source = _source("line-ss", "ß")
    batch = match_entries("recording-1", snapshot, (source,))
    assert len(batch.proposals) == 1
    assert batch.proposals[0].catalog_entry_id == "whole"
    assert batch.proposals[0].surface == "ß"
    assert batch.proposals[0].span.start == 0
    assert batch.proposals[0].span.end == 1


def test_ten_thousand_new_lines_are_processed_in_finite_incremental_batches() -> None:
    snapshot = CatalogSnapshot(
        "catalog-1", 1, (CatalogEntry("topic", "Topic", ("topic",)),)
    )
    entries = tuple(
        _source(f"line-{index}", f"Topic {index}") for index in range(10_000)
    )
    cursor = 0
    matched = 0
    while cursor < len(entries):
        batch = match_entries(
            "recording-1",
            snapshot,
            entries,
            start_index=cursor,
            max_lines=MAX_LINES_PER_TICK,
        )
        assert batch.processed_count <= MAX_LINES_PER_TICK
        matched += len(batch.proposals)
        cursor = batch.next_index if batch.next_index is not None else len(entries)
    assert cursor == 10_000
    assert matched == 10_000
    with pytest.raises(EnrichmentError, match="line limit"):
        match_entries(
            "recording-1", snapshot, entries, max_lines=MAX_LINES_PER_TICK + 1
        )


def test_matcher_marks_text_and_proposal_limit_exhaustion_incomplete() -> None:
    snapshot = CatalogSnapshot(
        "catalog-1", 1, (CatalogEntry("acme", "Acme", ("Acme",)),)
    )
    large = _source("large-line", "A" * (MAX_ENTRY_TEXT_BYTES + 1))
    with pytest.raises(EnrichmentCapacityError, match="text exceeds"):
        match_entries("recording-1", snapshot, (large,))

    repeated = _source("repeated-line", "Acme " * (MAX_PROPOSALS_PER_TICK + 1))
    result = match_entries("recording-1", snapshot, (repeated,))
    assert result.incomplete is True
    assert result.proposals == ()
    assert result.processed_count == 0
    assert result.next_index == 0

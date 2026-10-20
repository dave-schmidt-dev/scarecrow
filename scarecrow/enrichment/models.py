"""Immutable models shared by catalog, matcher and sidecar storage."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from scarecrow.transcript_spans import Span, SpanStatus

ReferenceState = Literal["proposed", "accepted", "rejected"]


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    """One owner-entered reference with a stable identity across renames."""

    entry_id: str
    display_name: str
    aliases: tuple[str, ...]
    metadata: tuple[tuple[str, str], ...] | Mapping[str, str] = ()
    url: str | None = None

    def __post_init__(self) -> None:
        """Copy mutable constructor inputs into immutable tuples."""
        object.__setattr__(self, "aliases", tuple(self.aliases))
        values = (
            tuple(self.metadata.items())
            if isinstance(self.metadata, Mapping)
            else tuple(self.metadata)
        )
        if all(
            isinstance(key, str) and isinstance(value, str) for key, value in values
        ):
            values = tuple(sorted(values))
        object.__setattr__(self, "metadata", values)


@dataclass(frozen=True, slots=True)
class CatalogSnapshot:
    """Immutable catalog view and revision frozen for one recording."""

    catalog_id: str
    revision: int
    entries: tuple[CatalogEntry, ...]
    digest: str = ""

    def __post_init__(self) -> None:
        """Prevent later edits to a source list from changing the snapshot."""
        object.__setattr__(self, "entries", tuple(self.entries))
        if not self.digest:
            object.__setattr__(
                self,
                "digest",
                catalog_digest(self.catalog_id, self.revision, self.entries),
            )

    @property
    def entry_ids(self) -> frozenset[str]:
        """Return stable IDs present in this frozen catalog revision."""
        return frozenset(entry.entry_id for entry in self.entries)


def catalog_digest(
    catalog_id: str, revision: int, entries: tuple[CatalogEntry, ...]
) -> str:
    """Hash the exact immutable owner-entered catalog snapshot."""
    payload = {
        "catalog_id": catalog_id,
        "revision": revision,
        "entries": [
            {
                "entry_id": entry.entry_id,
                "display_name": entry.display_name,
                "aliases": list(entry.aliases),
                "metadata": dict(entry.metadata),
                "url": entry.url,
            }
            for entry in sorted(entries, key=lambda row: row.entry_id)
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class SourceEntry:
    """A finalized immutable source line plus its current effective text."""

    source_id: str
    source_digest: str
    original_text: str
    effective_text: str
    timestamp: str | None = None
    deleted: bool = False
    finalized: bool = True


@dataclass(frozen=True, slots=True)
class EnrichmentItem:
    """A durable exact reference bound to source and catalog identities."""

    reference_id: str
    recording_id: str
    source_id: str
    source_digest: str
    span: Span
    surface: str
    catalog_id: str
    catalog_revision: int
    catalog_entry_id: str
    display_name: str
    metadata: tuple[tuple[str, str], ...] | Mapping[str, str] = ()
    url: str | None = None
    timestamp: str | None = None
    state: ReferenceState = "proposed"
    decision_revision: int = 0

    def __post_init__(self) -> None:
        """Keep the historical owner-entered metadata immutable."""
        values = (
            tuple(self.metadata.items())
            if isinstance(self.metadata, Mapping)
            else tuple(self.metadata)
        )
        if all(
            isinstance(key, str) and isinstance(value, str) for key, value in values
        ):
            values = tuple(sorted(values))
        object.__setattr__(self, "metadata", values)


@dataclass(frozen=True, slots=True)
class DecisionEvent:
    """Durable idempotency receipt for one decision or undo command."""

    command_id: str
    request_digest: str
    reference_id: str
    kind: Literal["decision", "undo"]
    requested_state: ReferenceState | None
    previous_state: ReferenceState
    result_state: ReferenceState
    decision_revision: int
    document_revision: int


@dataclass(frozen=True, slots=True)
class EnrichmentDocument:
    """Bounded sidecar contents tied to one recording and transcript digest."""

    recording_id: str
    transcript_digest: str
    catalog_id: str
    catalog_revision: int
    catalog_digest: str
    revision: int
    complete: bool
    items: tuple[EnrichmentItem, ...]
    history: tuple[DecisionEvent, ...]
    transcript_revision: int = 0

    def __post_init__(self) -> None:
        """Freeze all collections retained by a loaded document."""
        object.__setattr__(self, "items", tuple(self.items))
        object.__setattr__(self, "history", tuple(self.history))


@dataclass(frozen=True, slots=True)
class MatchBatch:
    """Bounded matcher result; an incomplete batch exposes its resume index."""

    proposals: tuple[EnrichmentItem, ...]
    processed_count: int
    next_index: int | None
    incomplete: bool


@dataclass(frozen=True, slots=True)
class ReferenceProjection:
    """Current navigation and catalog-availability view for a stored item."""

    item: EnrichmentItem
    mapping_status: SpanStatus
    effective_start: int | None
    effective_end: int | None
    catalog_available: bool
    warning: str | None = None

    @property
    def exportable(self) -> bool:
        """Whether a later exporter may include this accepted live reference."""
        return (
            self.item.state == "accepted"
            and self.catalog_available
            and self.mapping_status != "detached"
        )

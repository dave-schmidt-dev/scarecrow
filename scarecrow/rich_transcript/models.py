"""Bounded immutable structured items and exact admitted-input identities."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from scarecrow.prior_context.identity import is_recording_key
from scarecrow.transcript_spans import Span

MAX_ITEMS = 256
MAX_REFS_PER_ITEM = 16
MAX_TOTAL_REFS = 1024
MAX_ITEM_TEXT_BYTES = 8192
MAX_QUOTE_BYTES = 4096
MAX_ARTIFACT_BYTES = 2 * 1024 * 1024
MAX_SOURCE_TEXT_BYTES = 64 * 1024
MAX_ID_BYTES = 128
SCHEMA_VERSION = 1


class CitationError(ValueError):
    """Invalid, unsupported or mismatched citation evidence."""


def text_value(value: object, limit: int, label: str) -> None:
    """Validate bounded Unicode text without control characters or coercion."""
    if type(value) is not str or not value.strip():
        raise CitationError(f"invalid_{label}")
    try:
        if len(value.encode("utf-8")) > limit:
            raise CitationError(f"{label}_capacity")
    except UnicodeEncodeError as exc:
        raise CitationError(f"invalid_{label}") from exc
    if any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        raise CitationError(f"invalid_{label}")


def identifier(value: object) -> None:
    """Accept bounded opaque ASCII IDs, never paths or display labels."""
    if type(value) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        raise CitationError("invalid_identifier")


def sha256_value(value: object) -> None:
    """Require the existing full lowercase content-identity representation."""
    if type(value) is not str or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise CitationError("invalid_digest")


@dataclass(frozen=True, slots=True)
class InputIdentity:
    """Existing identities of one frozen admission, not a new transcript store.

    The caller resolves ``recording_key`` from the immutable recording source
    under its existing recording/address guard; admissions predate that key.
    ``admission_digest`` is the existing canonical input.json binding digest.
    """

    recording_key: str
    admission_digest: str
    input_digest: str
    source_digest: str
    projection_digest: str
    revision: int

    def __post_init__(self) -> None:
        if not is_recording_key(self.recording_key):
            raise CitationError("invalid_recording_key")
        for value in (
            self.admission_digest,
            self.input_digest,
            self.source_digest,
            self.projection_digest,
        ):
            sha256_value(value)
        if type(self.revision) is not int or self.revision < 0:
            raise CitationError("invalid_revision")


@dataclass(frozen=True, slots=True)
class VersionIdentity:
    """Exact immutable output version and full summary.md bytes, footer included."""

    input: InputIdentity
    version_id: str
    summary_digest: str

    def __post_init__(self) -> None:
        if type(self.input) is not InputIdentity:
            raise CitationError("invalid_input_identity")
        identifier(self.version_id)
        sha256_value(self.summary_digest)


@dataclass(frozen=True, slots=True)
class SourceRef:
    """One discontiguous supporting range in an exact admitted entry.

    Offsets are half-open Python codepoints in ``projection``. A human effective
    range is never an original Span. Optional original_span is accepted only
    when the existing original-to-effective mapper proves unchanged text.
    """

    input: InputIdentity
    entry_id: str
    projection: Literal["original", "effective"]
    start: int
    end: int
    quote: str
    provenance: Literal["original", "human_correction", "human_addition"]
    original_span: Span | None = None
    origin: Literal["transcript"] = field(default="transcript", init=False)

    def __post_init__(self) -> None:
        if type(self.input) is not InputIdentity:
            raise CitationError("invalid_input_identity")
        text_value(self.entry_id, MAX_ID_BYTES, "entry_id")
        if self.projection not in ("original", "effective"):
            raise CitationError("invalid_projection")
        if self.provenance not in ("original", "human_correction", "human_addition"):
            raise CitationError("invalid_provenance")
        if (
            type(self.start) is not int
            or type(self.end) is not int
            or not 0 <= self.start < self.end <= MAX_SOURCE_TEXT_BYTES
        ):
            raise CitationError("invalid_range")
        text_value(self.quote, MAX_QUOTE_BYTES, "quote")
        if self.original_span is not None and (
            type(self.original_span) is not Span
            or self.original_span.entry_id != self.entry_id
            or self.projection != "effective"
        ):
            raise CitationError("invalid_original_span")


@dataclass(frozen=True, slots=True)
class SummaryExcerptRef:
    """Exact prior summary location, never a fabricated transcript anchor."""

    recording_key: str
    title: str
    version_id: str
    manifest_digest: str
    summary_digest: str
    input_digest: str
    admission_digest: str
    start: int
    end: int
    quote: str
    stale_at_admission: bool
    origin: Literal["prior_summary"] = field(default="prior_summary", init=False)

    def __post_init__(self):
        if not is_recording_key(self.recording_key):
            raise CitationError("invalid_recording_key")
        text_value(self.title, 800, "title")
        identifier(self.version_id)
        for value in (
            self.manifest_digest,
            self.summary_digest,
            self.input_digest,
            self.admission_digest,
        ):
            sha256_value(value)
        if (
            type(self.start) is not int
            or type(self.end) is not int
            or not 0 <= self.start < self.end <= 8 * 1024 * 1024
        ):
            raise CitationError("invalid_summary_range")
        text_value(self.quote, MAX_QUOTE_BYTES, "quote")
        if self.end - self.start != len(self.quote):
            raise CitationError("summary_quote_range_mismatch")
        if type(self.stale_at_admission) is not bool:
            raise CitationError("invalid_stale_state")


@dataclass(frozen=True, slots=True)
class GeneratedItem:
    """A stable generated item; an empty source_refs tuple is explicitly uncited.

    Text is a single plain-text paragraph or task, never Markdown instructions.
    Identity belongs to the producer and is independent of list position.
    """

    item_id: str
    kind: Literal["claim", "task", "quote"]
    text: str
    source_refs: tuple[SourceRef | SummaryExcerptRef, ...] = ()
    section: Literal["summary", "key_points", "action_items"] | None = None
    owner: str | None = None
    done: bool = False

    def __post_init__(self) -> None:
        identifier(self.item_id)
        if self.kind not in ("claim", "task", "quote"):
            raise CitationError("invalid_item_kind")
        text_value(self.text, MAX_ITEM_TEXT_BYTES, "item_text")
        if self.text != self.text.strip():
            raise CitationError("item_text_has_outer_whitespace")
        section = (
            ("action_items" if self.kind == "task" else "summary")
            if self.section is None
            else self.section
        )
        if (
            type(section) is not str
            or section not in ("summary", "key_points", "action_items")
            or ((self.kind == "task") != (section == "action_items"))
        ):
            raise CitationError("invalid_item_section")
        object.__setattr__(self, "section", section)
        if type(self.done) is not bool or (self.kind != "task" and self.done):
            raise CitationError("invalid_done")
        if self.owner is not None:
            text_value(self.owner, MAX_ID_BYTES, "owner")
            if self.kind != "task" or any(c in self.owner for c in "()"):
                raise CitationError("invalid_owner")
        if type(self.source_refs) not in (tuple, list):
            raise CitationError("invalid_source_refs")
        refs = tuple(self.source_refs)
        if len(refs) > MAX_REFS_PER_ITEM:
            raise CitationError("source_refs_capacity")
        if any(type(ref) not in (SourceRef, SummaryExcerptRef) for ref in refs):
            raise CitationError("invalid_source_ref")
        if len(set(refs)) != len(refs):
            raise CitationError("duplicate_source_ref")
        object.__setattr__(self, "source_refs", refs)

    @property
    def citation_status(self) -> Literal["cited", "uncited"]:
        """Expose absence of evidence explicitly without claiming entailment."""
        return "cited" if self.source_refs else "uncited"


@dataclass(frozen=True, slots=True)
class CitationArtifact:
    """Structured items bound to an exact output and its admitted input."""

    version: VersionIdentity
    items: tuple[GeneratedItem, ...]

    def __post_init__(self) -> None:
        if type(self.version) is not VersionIdentity:
            raise CitationError("invalid_version_identity")
        if type(self.items) not in (tuple, list):
            raise CitationError("invalid_items")
        items = tuple(self.items)
        if len(items) > MAX_ITEMS:
            raise CitationError("items_capacity")
        if any(type(item) is not GeneratedItem for item in items):
            raise CitationError("invalid_item")
        if len({item.item_id for item in items}) != len(items):
            raise CitationError("duplicate_item_id")
        if sum(len(item.source_refs) for item in items) > MAX_TOTAL_REFS:
            raise CitationError("total_source_refs_capacity")
        object.__setattr__(self, "items", items)

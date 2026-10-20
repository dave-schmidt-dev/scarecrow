"""Pure exact alias matcher with stable codepoint spans and finite work."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field

from scarecrow.transcript_spans import Span, map_to_effective

from .models import (
    CatalogSnapshot,
    EnrichmentItem,
    MatchBatch,
    ReferenceProjection,
    SourceEntry,
)
from .validation import (
    MAX_LINES_PER_TICK,
    MAX_PROPOSALS_PER_TICK,
    EnrichmentCapacityError,
    EnrichmentError,
    validate_catalog_snapshot,
    validate_identifier,
    validate_source_text,
)


@dataclass(frozen=True, slots=True)
class _Pattern:
    folded: str
    entry_id: str
    display_name: str
    metadata: tuple[tuple[str, str], ...]
    url: str | None
    left_boundary: bool
    right_boundary: bool


@dataclass(slots=True)
class _Node:
    edges: dict[str, int] = field(default_factory=dict)
    failure: int = 0
    outputs: list[_Pattern] = field(default_factory=list)


def stable_reference_id(recording_id: str, source_id: str, start: int, end: int) -> str:
    """Derive a durable reference ID from recording, source and original span."""
    raw = json.dumps(
        [recording_id, source_id, start, end], ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return "ref_" + hashlib.sha256(raw).hexdigest()


def validate_span(span: Span, original_text: str, expected_source_id: str) -> None:
    """Validate a range against immutable original text and stable source ID."""
    if (
        span.entry_id != expected_source_id
        or type(span.start) is not int
        or type(span.end) is not int
        or span.start < 0
        or span.end <= span.start
        or span.end > len(original_text)
    ):
        raise EnrichmentError("span does not bind to the source text")


def is_exact_alias_span(
    text: str, start: int, end: int, aliases: tuple[str, ...]
) -> bool:
    """Check one original span against exact casefolded aliases and boundaries."""
    if type(start) is not int or type(end) is not int or start < 0 or end <= start:
        return False
    if end > len(text):
        return False
    surface = text[start:end]
    for alias in aliases:
        if surface.casefold() != alias.casefold():
            continue
        left_word = _word_character(alias[0])
        right_word = _word_character(alias[-1])
        if left_word and start and _word_character(text[start - 1]):
            continue
        if right_word and end < len(text) and _word_character(text[end]):
            continue
        return True
    return False


def _word_character(char: str) -> bool:
    """Use Unicode letters/digits and underscore for exact word boundaries."""
    return char == "_" or char.isalnum()


def _automaton(snapshot: CatalogSnapshot) -> list[_Node]:
    """Build a compact Aho-Corasick matcher for one immutable catalog view."""
    nodes = [_Node()]
    patterns = sorted(
        (
            _Pattern(
                alias.casefold(),
                entry.entry_id,
                entry.display_name,
                entry.metadata,
                entry.url,
                _word_character(alias[0]),
                _word_character(alias[-1]),
            )
            for entry in snapshot.entries
            for alias in entry.aliases
        ),
        key=lambda item: (item.folded, item.entry_id),
    )
    for pattern in patterns:
        node_index = 0
        for char in pattern.folded:
            child = nodes[node_index].edges.get(char)
            if child is None:
                child = len(nodes)
                nodes[node_index].edges[char] = child
                nodes.append(_Node())
            node_index = child
        nodes[node_index].outputs.append(pattern)

    queue = deque(nodes[0].edges.values())
    while queue:
        parent = queue.popleft()
        for char, child in nodes[parent].edges.items():
            queue.append(child)
            failure = nodes[parent].failure
            while failure and char not in nodes[failure].edges:
                failure = nodes[failure].failure
            nodes[child].failure = nodes[failure].edges.get(char, 0)
            nodes[child].outputs.extend(nodes[nodes[child].failure].outputs)
    return nodes


def _fold_with_origins(
    text: str,
) -> tuple[str, list[int], list[int], list[bool], list[bool]]:
    """Casefold each codepoint while retaining exact original span edges."""
    folded: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    first: list[bool] = []
    last: list[bool] = []
    for index, char in enumerate(text):
        value = char.casefold()
        for offset, folded_char in enumerate(value):
            folded.append(folded_char)
            starts.append(index)
            ends.append(index + 1)
            first.append(offset == 0)
            last.append(offset == len(value) - 1)
    return "".join(folded), starts, ends, first, last


def _source_candidates(
    recording_id: str,
    snapshot: CatalogSnapshot,
    source: SourceEntry,
    nodes: list[_Node],
) -> tuple[EnrichmentItem, ...]:
    """Return all unambiguous reference candidates for one bounded source."""
    folded, starts, ends, first, last = _fold_with_origins(source.original_text)
    candidates: dict[tuple[int, int], dict[str, _Pattern]] = {}
    state = 0
    for folded_index, char in enumerate(folded):
        while state and char not in nodes[state].edges:
            state = nodes[state].failure
        state = nodes[state].edges.get(char, 0)
        for pattern in nodes[state].outputs:
            pattern_start = folded_index - len(pattern.folded) + 1
            if pattern_start < 0 or not first[pattern_start] or not last[folded_index]:
                continue
            start, end = starts[pattern_start], ends[folded_index]
            if (
                pattern.left_boundary
                and start
                and _word_character(source.original_text[start - 1])
            ):
                continue
            if (
                pattern.right_boundary
                and end < len(source.original_text)
                and _word_character(source.original_text[end])
            ):
                continue
            group = candidates.setdefault((start, end), {})
            group.setdefault(pattern.entry_id, pattern)
            if len(candidates) > MAX_PROPOSALS_PER_TICK:
                raise EnrichmentCapacityError("source produced too many exact matches")

    result = []
    for (start, end), by_entry in sorted(candidates.items()):
        if len(by_entry) != 1:
            continue
        entry_id, pattern = next(iter(by_entry.items()))
        result.append(
            EnrichmentItem(
                reference_id=stable_reference_id(
                    recording_id, source.source_id, start, end
                ),
                recording_id=recording_id,
                source_id=source.source_id,
                source_digest=source.source_digest,
                span=Span(source.source_id, start, end),
                surface=source.original_text[start:end],
                catalog_id=snapshot.catalog_id,
                catalog_revision=snapshot.revision,
                catalog_entry_id=entry_id,
                display_name=pattern.display_name,
                metadata=pattern.metadata,
                url=pattern.url,
                timestamp=source.timestamp,
            )
        )
    return tuple(result)


def match_entries(
    recording_id: str,
    snapshot: CatalogSnapshot,
    entries: Sequence[SourceEntry],
    *,
    start_index: int = 0,
    max_lines: int = MAX_LINES_PER_TICK,
) -> MatchBatch:
    """Match only a bounded slice of newly finalized original source entries.

    The caller should pass newly finalized entries and retain ``next_index``
    only when continuing within that same immutable input sequence. Persisted
    reference IDs make repeated proposals idempotent when a caller retries.
    Ambiguous same-span candidates abstain; distinct overlapping spans remain.
    """
    validate_identifier(recording_id, "recording ID")
    validate_catalog_snapshot(snapshot)
    if type(start_index) is not int or start_index < 0 or start_index > len(entries):
        raise EnrichmentError("invalid matcher start index")
    if type(max_lines) is not int or not 1 <= max_lines <= MAX_LINES_PER_TICK:
        raise EnrichmentError("matcher line limit exceeds the named bound")
    selected = entries[start_index : start_index + max_lines]
    nodes = _automaton(snapshot)
    proposals: list[EnrichmentItem] = []
    seen_source_ids: set[str] = set()
    processed = 0
    incomplete = False
    for source in selected:
        validate_source_text(source)
        if source.source_id in seen_source_ids:
            raise EnrichmentError("duplicate source ID in matcher batch")
        seen_source_ids.add(source.source_id)
        if not source.finalized:
            incomplete = True
            break
        current: tuple[EnrichmentItem, ...] = ()
        if not source.deleted:
            try:
                current = _source_candidates(recording_id, snapshot, source, nodes)
            except EnrichmentCapacityError:
                incomplete = True
                break
        if len(proposals) + len(current) > MAX_PROPOSALS_PER_TICK:
            incomplete = True
            break
        proposals.extend(current)
        processed += 1
    next_index = start_index + processed
    if next_index < len(entries):
        incomplete = True
    return MatchBatch(
        proposals=tuple(proposals),
        processed_count=processed,
        next_index=next_index if incomplete else None,
        incomplete=incomplete,
    )


def project_reference(
    item: EnrichmentItem,
    source: SourceEntry | None,
    current_catalog: CatalogSnapshot | None,
) -> ReferenceProjection:
    """Map immutable original offsets and expose deleted/missing identities."""
    catalog_available = bool(
        current_catalog
        and current_catalog.catalog_id == item.catalog_id
        and item.catalog_entry_id in current_catalog.entry_ids
    )
    warning = None if catalog_available else "catalog entry unavailable"
    if source is None or source.deleted:
        return ReferenceProjection(
            item, "detached", None, None, catalog_available, "source unavailable"
        )
    try:
        validate_source_text(source)
        if (
            source.source_id != item.source_id
            or source.source_digest != item.source_digest
            or source.original_text[item.span.start : item.span.end] != item.surface
        ):
            return ReferenceProjection(
                item,
                "detached",
                None,
                None,
                catalog_available,
                "source identity changed",
            )
        validate_span(item.span, source.original_text, source.source_id)
        mapped = map_to_effective(
            source.original_text, source.effective_text, item.span.start, item.span.end
        )
        if mapped.status in ("degraded", "detached"):
            warning = warning or f"source span {mapped.status}"
        return ReferenceProjection(
            item, mapped.status, mapped.start, mapped.end, catalog_available, warning
        )
    except (EnrichmentError, ValueError):
        return ReferenceProjection(
            item, "detached", None, None, catalog_available, "source span invalid"
        )

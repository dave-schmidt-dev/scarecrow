"""Deterministic Markdown plus derived output ranges and reverse navigation."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from .models import (
    CitationArtifact,
    GeneratedItem,
    InputIdentity,
    SummaryExcerptRef,
    VersionIdentity,
)


@dataclass(frozen=True, slots=True)
class OutputRange:
    """Half-open codepoint range of one rendered item, excluding its prefix."""

    item_id: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class RenderedItems:
    """Markdown and derived ranges; neither is a second authoritative store."""

    markdown: str
    ranges: tuple[OutputRange, ...]


def _escape(text: str) -> str:
    text = re.sub(r"([\\`*_{}\[\]<>()!#|~])", r"\\\1", text)
    text = re.sub(r"^([0-9]{1,9})\.(?=\s)", r"\1\\.", text)
    return re.sub(r"^([-+=])(?=\s)", r"\\\1", text)


def render_items(items: tuple[GeneratedItem, ...]) -> RenderedItems:
    """Render plain-text items to existing Summary/Action Items conventions.

    Task wording has no added citation suffix; source metadata stays separate.
    Backslashes escape Markdown and HTML syntax, keeping hostile text inert.
    Each section preserves relative input order; IDs never depend on position.
    """
    # Reuse collection validation even when there is no output version yet.
    from .models import MAX_ITEMS, CitationError

    if (
        type(items) is not tuple
        or len(items) > MAX_ITEMS
        or any(type(item) is not GeneratedItem for item in items)
        or len({item.item_id for item in items}) != len(items)
    ):
        raise CitationError("invalid_render_items")
    parts: list[str] = []
    ranges = []
    offset = 0

    def append(text: str) -> None:
        nonlocal offset
        parts.append(text)
        offset += len(text)

    for heading, section in (
        ("Summary", "summary"),
        ("Key Points", "key_points"),
        ("Action Items", "action_items"),
    ):
        task_section = section == "action_items"
        if task_section and not any(item.kind == "task" for item in items):
            continue
        append(("\n\n" if parts else "") + f"## {heading}")
        for item in items:
            if item.section != section:
                continue
            prefix = (
                ("- [x] " if item.done else "- [ ] ")
                + (f"({_escape(item.owner)}) " if item.owner else "")
                if task_section
                else "- "
                if section == "key_points"
                else "> "
                if item.kind == "quote"
                else ""
            )
            append(("\n" if section != "summary" else "\n\n") + prefix)
            start = offset
            append(_escape(item.text))
            ranges.append(OutputRange(item.item_id, start, offset))
    return RenderedItems("".join(parts), tuple(ranges))


def reverse_index(
    artifact: CitationArtifact,
) -> dict[tuple[InputIdentity | str, str], tuple[str, ...]]:
    """Derive source-entry to item IDs; never persist a second mutable index."""
    result: dict[tuple[InputIdentity | str, str], list[str]] = {}
    for item in artifact.items:
        for ref in item.source_refs:
            key = (
                (ref.recording_key, ref.version_id)
                if isinstance(ref, SummaryExcerptRef)
                else (ref.input, ref.entry_id)
            )
            ids = result.setdefault(key, [])
            if item.item_id not in ids:
                ids.append(item.item_id)
    return {key: tuple(ids) for key, ids in result.items()}


def retain_item_refs(
    previous: CitationArtifact,
    replacements: tuple[GeneratedItem, ...],
    target: VersionIdentity,
) -> CitationArtifact:
    """Carry refs only for exact retained ID/kind/text under the same input.

    previous must already be validated against its own immutable version.
    Reordering stable unchanged items is safe. Changed wording, new IDs, splits,
    merges, positional-ID reuse or a different admitted input clear references.
    Newly supplied refs are ignored: fresh generation must validate them through
    the evidence API instead of inheriting a parent's proof by text similarity.
    """
    old = {item.item_id: item for item in previous.items}
    result = []
    for item in replacements:
        parent = old.get(item.item_id)
        retained = (
            parent is not None
            and (parent.kind, parent.text, parent.section, parent.owner, parent.done)
            == (item.kind, item.text, item.section, item.owner, item.done)
            and previous.version.input == target.input
        )
        result.append(replace(item, source_refs=parent.source_refs if retained else ()))
    return CitationArtifact(target, tuple(result))

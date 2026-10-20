"""Text-range anchors for transcript entries (FEAT-INPLACE-EDIT M6).

A transcript entry keeps an immutable ``original_text`` while a human
correction replaces its effective ``text`` (``RecordingEntry`` in
``recording_document.py``; the correction sidecar is built by
``recording_document_mutations.build_corrections``). A later feature such as
FEAT-RICH-TRANSCRIPT can attach highlights, comments or links to a character
range of an entry. This module defines the pure contract for those anchors. It
stores nothing and does no I/O.

Contract:

1. A :class:`Span` is always expressed in **codepoint offsets of the entry's
   immutable ``original_text``**, half-open (``text[start:end]``). Python
   ``str`` indexes by codepoint, so an emoji or a combining mark each count as
   one offset per codepoint. A UTF-16 consumer (Swift ``String``) must convert
   at its boundary; the stored value never changes with the correction.
2. :func:`map_to_effective` always maps **original to the current effective
   text**. It is never chained from an earlier effective text, so any number of
   edits, undos or redos cannot accumulate drift: the result depends only on
   the two texts it is given.
3. The result carries a status. ``exact`` means the same text at the same
   offsets, ``shifted`` means the same text at new offsets, ``degraded`` means
   the anchored text was touched (replaced, partly deleted, or split by an
   insertion) and the returned range is the smallest effective range covering
   what is left plus the changed text, and ``detached`` means the anchored text
   is gone and no range is returned. A range inside a replaced region is
   ``degraded``; it is never reported as ``shifted``.

Work bound: the diff first strips the common prefix and suffix (linear), then
runs :class:`difflib.SequenceMatcher` on the differing middle only when
``len(middle_original) * len(middle_effective) <= MAX_DIFF_CELLS``. Past that
bound it does no diff and treats the whole middle as one replaced region, so
ranges outside the middle still map exactly or shifted while ranges touching it
are ``degraded``. The cost is therefore linear in the text length plus a
quadratic-capped diff (``SequenceMatcher`` recurses into sub-blocks, so the cap
on the cell product is the bound, not an exact operation count). The measured
worst case at the cap (random 1000-character strings over a two-letter
alphabet) is about 0.4 s, and a 64 KiB entry with a small edit costs only the
linear scan.

Alignment is a minimal-edit heuristic, not an oracle: when an insertion repeats
text next to a span the diff may place the insertion on either side. Combining
marks and emoji sequences are diffed per codepoint, so an edit that changes
only a mark can degrade a span covering that mark's base letter; spans should
be snapped to grapheme boundaries by their creator.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from typing import Literal

MAX_DIFF_CELLS = 1_000_000
"""Upper bound on ``len(middle_original) * len(middle_effective)`` for a diff."""

SpanStatus = Literal["exact", "shifted", "degraded", "detached"]

_Opcode = tuple[str, int, int, int, int]


@dataclass(frozen=True, slots=True)
class Span:
    """A half-open codepoint range of one entry's immutable ``original_text``.

    Attributes:
        entry_id: The stable ``RecordingEntry.entry_id`` that owns the text.
        start: Inclusive codepoint offset into ``original_text``.
        end: Exclusive codepoint offset into ``original_text``.
    """

    entry_id: str
    start: int
    end: int

    def __post_init__(self) -> None:
        """Reject malformed ranges so a stored span is always well-formed."""
        if not isinstance(self.entry_id, str) or not self.entry_id:
            raise ValueError("span entry_id must be a non-empty string")
        for name in ("start", "end"):
            if type(getattr(self, name)) is not int:
                raise ValueError(f"span {name} must be an int")
        if self.start < 0 or self.end <= self.start:
            raise ValueError(f"invalid span range: {self.start}..{self.end}")

    def map(self, original_text: str, effective_text: str) -> SpanMapping:
        """Map this span from ``original_text`` onto ``effective_text``."""
        return map_to_effective(original_text, effective_text, self.start, self.end)


@dataclass(frozen=True, slots=True)
class SpanMapping:
    """The result of mapping a span onto the effective text.

    Attributes:
        status: One of ``exact``, ``shifted``, ``degraded`` or ``detached``.
        start: Inclusive effective offset, or ``None`` when detached.
        end: Exclusive effective offset, or ``None`` when detached.
    """

    status: SpanStatus
    start: int | None
    end: int | None


def _bounded_opcodes(original: str, effective: str) -> list[_Opcode]:
    """Return difflib-style opcodes for ``original`` to ``effective``.

    Strips the common prefix and suffix, diffs the middle only inside the
    ``MAX_DIFF_CELLS`` bound, and otherwise reports the middle as one
    ``replace`` (or pure ``insert``/``delete``). Adjacent ``equal`` ops are
    merged by construction.
    """
    limit = min(len(original), len(effective))
    prefix = 0
    while prefix < limit and original[prefix] == effective[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and original[-1 - suffix] == effective[-1 - suffix]:
        suffix += 1
    o_end = len(original) - suffix
    e_end = len(effective) - suffix
    ops: list[_Opcode] = []
    if prefix:
        ops.append(("equal", 0, prefix, 0, prefix))
    mid_o, mid_e = original[prefix:o_end], effective[prefix:e_end]
    if mid_o or mid_e:
        if not mid_o:
            ops.append(("insert", prefix, prefix, prefix, e_end))
        elif not mid_e:
            ops.append(("delete", prefix, o_end, prefix, prefix))
        elif len(mid_o) * len(mid_e) > MAX_DIFF_CELLS:
            ops.append(("replace", prefix, o_end, prefix, e_end))
        else:
            matcher = difflib.SequenceMatcher(None, mid_o, mid_e, autojunk=False)
            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                ops.append((tag, i1 + prefix, i2 + prefix, j1 + prefix, j2 + prefix))
    if suffix:
        ops.append(("equal", o_end, len(original), e_end, len(effective)))
    return ops


def map_to_effective(
    original_text: str, effective_text: str, start: int, end: int
) -> SpanMapping:
    """Map ``original_text[start:end]`` onto ``effective_text``.

    Args:
        original_text: The entry's immutable ``original_text``.
        effective_text: The entry's current effective ``text``.
        start: Inclusive codepoint offset into ``original_text``.
        end: Exclusive codepoint offset into ``original_text``.

    Returns:
        A :class:`SpanMapping`. ``exact``: same text, same offsets. ``shifted``:
        same text, new offsets (all of it lies in unchanged text). ``degraded``:
        some of the range was replaced, partly deleted, or split by an
        insertion, or it lay wholly inside a replaced region; the range covers
        the surviving text and the changed text that touches it. ``detached``:
        the range's text was deleted and nothing replaced it.

    Raises:
        ValueError: If the range is empty or outside ``original_text``.
    """
    if type(start) is not int or type(end) is not int:
        raise ValueError("span offsets must be ints")
    if start < 0 or end <= start or end > len(original_text):
        raise ValueError(
            f"span {start}..{end} outside original text of {len(original_text)}"
        )
    if original_text == effective_text:
        return SpanMapping("exact", start, end)

    survivors: list[tuple[int, int]] = []
    touched: list[tuple[str, int, int]] = []
    for tag, i1, i2, j1, j2 in _bounded_opcodes(original_text, effective_text):
        if tag == "equal":
            lo, hi = max(start, i1), min(end, i2)
            if lo < hi:
                survivors.append((j1 + lo - i1, j1 + hi - i1))
        elif tag == "insert":
            if start < i1 < end:
                touched.append((tag, j1, j2))
        elif i1 < end and i2 > start:
            touched.append((tag, j1, j2))

    if not touched:
        new_start, new_end = survivors[0]
        return SpanMapping(
            "exact" if new_start == start else "shifted", new_start, new_end
        )
    if not survivors and all(tag == "delete" for tag, _, _ in touched):
        return SpanMapping("detached", None, None)
    lows = [s for s, _ in survivors] + [j1 for _, j1, _ in touched]
    highs = [e for _, e in survivors] + [j2 for _, _, j2 in touched]
    return SpanMapping("degraded", min(lows), max(highs))

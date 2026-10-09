"""Split validation and expansion helpers for the live speaker journal.

``split`` ops divide one transcript line into sub-entries whose ids are
``<parent>~1 .. <parent>~(len(at_words) + 1)``. This module owns the shared
definition of that id space and of the ``at_words`` payload so the fold and
the runtime handler agree on what a sub-entry is.
"""

from __future__ import annotations

from collections.abc import Sequence
from itertools import pairwise

MAX_AT_WORDS = 3
MAX_SUB_ENTRIES = MAX_AT_WORDS + 1


def validate_at_words(value: object) -> list[int]:
    """Validate ``split.at_words``: 1..3 strictly ascending integer indexes."""
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError("at_words must be a list of 1 to 3 integers")
    words = list(value)
    if not 1 <= len(words) <= MAX_AT_WORDS:
        raise ValueError("at_words must contain 1 to 3 word indexes")
    for word in words:
        if isinstance(word, bool) or not isinstance(word, int) or word < 1:
            raise ValueError("at_words entries must be integers of at least 1")
    if any(left >= right for left, right in pairwise(words)):
        raise ValueError("at_words must be strictly ascending")
    return words


def sub_entry_ids(parent: str, at_words: Sequence[int]) -> list[str]:
    """Sub-entry ids ``<parent>~1 .. <parent>~(len(at_words) + 1)``."""
    return [f"{parent}~{index}" for index in range(1, len(at_words) + 2)]


def split_parent(entry_id: str) -> str | None:
    """Parent id of a ``<parent>~<k>`` sub-entry id, or None when plain."""
    parent, separator, suffix = entry_id.partition("~")
    if not separator or not parent or not suffix:
        return None
    if not suffix.isascii() or not suffix.isdigit():
        return None
    if not 1 <= int(suffix) <= MAX_SUB_ENTRIES:
        return None
    return parent

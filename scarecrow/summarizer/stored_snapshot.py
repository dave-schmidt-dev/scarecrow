"""Store a summary admission's frozen projection without duplicate lists (C11).

A recording projection carries every entry in ``entries`` and again, filtered,
in ``effective_transcript`` and ``annotations``. When a filtered list equals
the plain filter of ``entries`` the stored admission omits it, and readers
rebuild it with ``expand_snapshot``. A list that differs (live splits and
speaker names resolved by ``recording_effective_snapshot``) is kept verbatim.
Admissions written before this kept both lists and load unchanged.
"""

from __future__ import annotations

import json

_DERIVED = {
    "effective_transcript": "transcript",
    "annotations": "note",
}


def _derive(entries: list[dict], entry_type: str) -> list[dict]:
    return [v for v in entries if v["entry_type"] == entry_type and not v["is_deleted"]]


def compact_snapshot(projection: dict) -> dict:
    """Return *projection* without the lists ``expand_snapshot`` can rebuild."""
    value = json.loads(json.dumps(projection))
    for key, entry_type in _DERIVED.items():
        if key in value and value[key] == _derive(value["entries"], entry_type):
            del value[key]
    return value


def expand_snapshot(snapshot: dict) -> dict:
    """Return the full projection for a stored (possibly compact) snapshot."""
    value = json.loads(json.dumps(snapshot))
    for key, entry_type in _DERIVED.items():
        if key not in value:
            value[key] = _derive(value["entries"], entry_type)
    return value

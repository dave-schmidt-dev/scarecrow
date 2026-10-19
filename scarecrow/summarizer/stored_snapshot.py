"""Store a summary admission's transcript once (round-2 audit C11, capacity).

A recording projection carries every entry in ``entries`` and again, filtered,
in ``effective_transcript`` and ``annotations``; the admission's ``events``
carry each line a third time. Stored admissions therefore keep:

* ``entries`` as ``entry_table``: each distinct key set once, one value row per
  entry, and ``original_text`` folded into ``text`` when the two are equal;
* the filtered lists only when they differ from the plain filter of
  ``entries`` (live splits and speaker names resolved by
  ``recording_effective_snapshot`` are kept verbatim);
* ``events`` as ``event_refs``: an event backed by a snapshot entry names that
  entry and lists only the fields it does not share with it.

Every encoding is kept only when it expands back to the exact canonical value,
so nothing a summary was built from can change. Readers rebuild values with
``expand_snapshot`` and ``admission_events``. Admissions written before this
(full ``entries`` and ``events``, with or without the filtered lists) carry
none of the new keys and load unchanged.
"""

from __future__ import annotations

import json

from .requests import canonical

_DERIVED = {
    "effective_transcript": "transcript",
    "annotations": "note",
}
_SAME_AS_TEXT = "original_text=text"
# The admission keys that store events, legacy first.
EVENT_KEYS = ("events", "event_refs")
# Event fields an entry-backed event may inherit, in mask bit order.
_INHERITED = (
    "type",
    "text",
    "source",
    "timestamp",
    "elapsed",
    "speaker",
    "_source_entry_digest",
    "_recording_projection_digest",
    "_human_voice_override",
)


def _same(a: object, b: object) -> bool:
    return canonical(a, limit=None) == canonical(b, limit=None)


def _derive(entries: list[dict], entry_type: str) -> list[dict]:
    return [v for v in entries if v["entry_type"] == entry_type and not v["is_deleted"]]


def _table(entries: list[dict]) -> dict:
    shapes: list[list[str]] = []
    index: dict[tuple, int] = {}
    rows = []
    for entry in entries:
        folded = "original_text" in entry and _same(
            entry["original_text"], entry.get("text")
        )
        keys = [k for k in sorted(entry) if not (folded and k == "original_text")]
        shape = index.setdefault((*keys, folded), len(shapes))
        if shape == len(shapes):
            shapes.append([*keys, _SAME_AS_TEXT] if folded else keys)
        rows.append([shape, *(entry[k] for k in keys)])
    return {"shapes": shapes, "rows": rows}


def _untable(table: dict) -> list[dict]:
    entries = []
    for shape, *values in table["rows"]:
        keys = table["shapes"][shape]
        folded = keys[-1:] == [_SAME_AS_TEXT]
        entry = dict(zip(keys[:-1] if folded else keys, values, strict=True))
        if folded:
            entry["original_text"] = entry["text"]
        entries.append(entry)
    return entries


def snapshot_entries(snapshot: dict) -> list[dict]:
    """Return the full ``entries`` list of a stored (possibly compact) snapshot."""
    if "entry_table" in snapshot:
        return _untable(snapshot["entry_table"])
    return json.loads(canonical(snapshot["entries"], limit=None))


def compact_snapshot(projection: dict) -> dict:
    """Return *projection* without the lists ``expand_snapshot`` can rebuild."""
    value = json.loads(canonical(projection, limit=None))
    for key, entry_type in _DERIVED.items():
        if key in value and _same(value[key], _derive(value["entries"], entry_type)):
            del value[key]
    table = _table(value["entries"])
    if _same(_untable(table), value["entries"]):
        del value["entries"]
        value["entry_table"] = table
    return value


def expand_snapshot(snapshot: dict) -> dict:
    """Return the full projection for a stored (possibly compact) snapshot."""
    value = json.loads(canonical(snapshot, limit=None))
    if "entry_table" in value:
        value["entries"] = _untable(value.pop("entry_table"))
    for key, entry_type in _DERIVED.items():
        if key not in value:
            value[key] = _derive(value["entries"], entry_type)
    return value


def _template(entry: dict, projection_digest: object) -> dict:
    return {
        "type": entry.get("entry_type"),
        "text": entry.get("text"),
        "source": entry.get("source"),
        "timestamp": entry.get("timestamp"),
        "elapsed": entry.get("elapsed"),
        "speaker": entry.get("speaker"),
        "_source_entry_digest": entry.get("source_digest"),
        "_recording_projection_digest": projection_digest,
        "_human_voice_override": False,
    }


def _expand_events(refs: dict, entries: list[dict]) -> list[dict]:
    common = refs.get("projection_digest")
    events = []
    for item in refs["items"]:
        if "@" not in item:
            events.append(item)
            continue
        position, mask = item["@"]
        template = _template(entries[position], common)
        event = {k: v for k, v in item.items() if k != "@"}
        for bit, key in enumerate(_INHERITED):
            if mask >> bit & 1:
                event[key] = template[key]
        events.append(event)
    return events


def compact_events(events: list[dict], projection: dict) -> dict:
    """Return ``{"event_refs": ...}``, or ``{"events": ...}`` when not exact.

    Args:
        events: The effective summary events (``summary_events``).
        projection: The full projection the events were built from.

    Returns:
        The admission fields that store *events*.
    """
    entries = projection["entries"]
    by_digest: dict[str, int] = {}
    for position, entry in enumerate(entries):
        if entry.get("source_digest"):
            by_digest.setdefault(entry["source_digest"], position)
    common = next(
        (
            e["_recording_projection_digest"]
            for e in events
            if "_recording_projection_digest" in e
        ),
        None,
    )
    if any("@" in event for event in events):
        return {"events": events}
    items = []
    for event in events:
        position = by_digest.get(event.get("_source_entry_digest"))
        if position is None:
            items.append(event)
            continue
        template = _template(entries[position], common)
        mask = 0
        item = {}
        for key, value in event.items():
            if key in template and _same(value, template[key]):
                mask |= 1 << _INHERITED.index(key)
            else:
                item[key] = value
        items.append({"@": [position, mask], **item})
    refs = {"items": items}
    if common is not None:
        refs["projection_digest"] = common
    if not _same(_expand_events(refs, entries), events):
        return {"events": events}
    return {"event_refs": refs}


def admission_events(value: dict) -> list[dict]:
    """Return the effective events of a stored admission, in either format."""
    if "events" in value:
        return value["events"]
    return _expand_events(value["event_refs"], snapshot_entries(value["snapshot"]))


def _expand_prompts(refs: list[dict], entries: list[dict]) -> list[dict]:
    return [
        {
            "system": prompt["system"],
            "user": "".join(
                p if isinstance(p, str) else entries[p]["text"].strip()
                for p in prompt["user"]
            ),
        }
        for prompt in refs
    ]


def _prompt_pieces(user: str, by_text: dict[str, int]) -> list:
    pieces: list = []

    def literal(text: str) -> None:
        if text and pieces and isinstance(pieces[-1], str):
            pieces[-1] += text
        elif text:
            pieces.append(text)

    for number, line in enumerate(user.split("\n")):
        literal("\n" if number else "")
        prefix, body = "", line
        if line.startswith("[") and "]: " in line:  # "[Speaker]: text"
            head, sep, body = line.partition("]: ")
            prefix = head + sep
        position = by_text.get(body) if body else None
        if position is None:
            literal(line)
        else:
            literal(prefix)
            pieces.append(position)
    return pieces


def compact_prompts(prompts: list[dict], projection: dict) -> dict:
    """Return ``{"prompt_refs": ...}``, or ``{"prompts": ...}`` when not exact.

    A prompt line that is an entry's (stripped) text, optionally after a
    ``[Speaker]: `` prefix, is stored as that entry's index. The prompts stay
    the exact admitted model input; only their storage refers to the entries.
    """
    entries = projection["entries"]
    by_text: dict[str, int] = {}
    for position, entry in enumerate(entries):
        text = entry.get("text")
        if isinstance(text, str) and text.strip():
            by_text.setdefault(text.strip(), position)
    refs = [
        {"system": p["system"], "user": _prompt_pieces(p["user"], by_text)}
        for p in prompts
    ]
    if set().union(*map(set, prompts)) != {"system", "user"} or not _same(
        _expand_prompts(refs, entries), prompts
    ):
        return {"prompts": prompts}
    return {"prompt_refs": refs}


def admission_prompts(value: dict) -> list[dict]:
    """Return the exact admitted prompts of a stored admission, in either format."""
    if "prompts" in value:
        return value["prompts"]
    return _expand_prompts(value["prompt_refs"], snapshot_entries(value["snapshot"]))

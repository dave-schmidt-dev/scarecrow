"""Pure prompt, parsing and placeholder helpers for the live summary."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

_PLACEHOLDER = re.compile(r"\[S:([^\]]+)\]")
_STAMP_RE = re.compile(r"^\[(\d+):(\d{2})(?::(\d{2}))?\]\s*")
_LIST_KEYS = ("key_points", "decisions", "action_items", "open_questions")
_EMPTY_SECTIONS: dict[str, object] = {
    "overview": "",
    "key_points": [],
    "decisions": [],
    "action_items": [],
    "open_questions": [],
}

_STYLE = (
    "Critical points only: decisions, commitments and action items with their "
    "owner, open questions, and key facts. Skip greetings, logistics, small talk "
    "and play-by-play. One short sentence per item. Keep speaker markers such as "
    "[S:ls:3] exactly as written; never invent speaker names."
)
PASS_A_SYSTEM = (
    "You maintain a running summary of a live meeting. You get the current summary "
    "(read-only) and only the new transcript lines. Return ONLY a JSON object with "
    "keys overview_add (string: empty unless the topic shifted, at most one "
    "sentence), key_points, decisions, action_items and open_questions (lists of "
    "strings holding only NEW items not already in the summary; empty lists when "
    "nothing new). " + _STYLE
)
PASS_A_REWRITE_SYSTEM = (
    "You summarize a live meeting transcript whose lines start with [m:ss]. Return "
    "ONLY a JSON object with keys overview (string), key_points, decisions, "
    "action_items and open_questions (lists of strings). Start every list item "
    "with the [m:ss] of the earliest line it comes from. " + _STYLE
)
PASS_B_SYSTEM = (
    "You fold operator notes and tasks into a running meeting summary. You get the "
    "transcript-only summary, whose items start with [m:ss], and the current "
    "annotations. Return ONLY a JSON object with keys overview, key_points, "
    "decisions, action_items and open_questions (lists of strings), keeping each "
    "item's [m:ss] prefix. " + _STYLE
)

PASS_B_TEMPLATE = (
    "Transcript-only summary:\n{state}\n\n"
    "Current annotations:\n{annotations}\n\n"
    "Return the annotation-aware JSON summary."
)


def format_stamp(seconds: float) -> str:
    """Format seconds as ``m:ss`` (minutes unbounded, e.g. ``75:02``)."""
    total = max(0, int(seconds))
    mins = total // 60
    secs = total % 60
    return f"{mins}:{secs:02d}"


def parse_stamp_prefix(text: str) -> tuple[float | None, str]:
    """Parse an optional ``[m:ss]`` or ``[h:mm:ss]`` prefix.

    Returns ``(t, rest)`` where *t* is elapsed seconds (or ``None`` when no
    valid prefix is found) and *rest* is the text after the prefix.
    """
    m = _STAMP_RE.match(text)
    if m is None:
        return None, text
    a, b, c = (int(g) if g else 0 for g in m.groups())
    # Three groups mean [h:mm:ss]; two mean [m:ss] with unbounded minutes.
    t = a * 3600 + b * 60 + c if m.group(3) is not None else a * 60 + b
    rest = text[m.end() :]
    return float(t), rest


def normalize_item(text: str) -> str:
    """Lowercase, collapse whitespace, strip surrounding punctuation for dedupe."""
    text = text.lower()
    text = re.sub(r"\s+", " ", text).strip()
    text = text.strip(".,;:!?\"'-")
    return text


def parse_sections(raw: str | None) -> dict[str, object] | None:
    """Parse the strict live-summary JSON contract, or ``None`` when invalid."""
    if not isinstance(raw, str):
        return None
    text = re.sub(r"^```[A-Za-z]*\s*", "", raw.strip())
    text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("overview"), str):
        return None
    for key in _LIST_KEYS:
        value = data.get(key)
        if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
            return None
    return {
        "overview": data["overview"],
        **{key: list(data[key]) for key in _LIST_KEYS},
    }


def parse_new_items(raw: str | None) -> dict[str, object] | None:
    """Parse the append-contract JSON, or ``None`` when invalid.

    Accepts the same fence/brace tolerance as :func:`parse_sections`.
    ``overview_add`` may be missing (defaults to ``""``).
    """
    if not isinstance(raw, str):
        return None
    text = re.sub(r"^```[A-Za-z]*\s*", "", raw.strip())
    text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    overview_add = data.get("overview_add", "")
    if not isinstance(overview_add, str):
        return None
    for key in _LIST_KEYS:
        value = data.get(key, [])
        if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
            return None
    return {
        "overview_add": overview_add,
        **{key: list(data.get(key, [])) for key in _LIST_KEYS},
    }


def _item_text(item: object) -> str:
    """Extract the text from a ``{text, t}`` dict or a legacy string."""
    if isinstance(item, dict):
        return str(item.get("text", ""))
    return str(item) if isinstance(item, str) else ""


def _render_stored_summary(state: Mapping[str, object]) -> str:
    """Render the stored state as human-readable text with [m:ss] stamps."""
    lines: list[str] = []
    overview = state.get("overview", "")
    if overview:
        lines.append(f"Overview: {overview}")
    for key in _LIST_KEYS:
        items = state.get(key, [])
        if not isinstance(items, list) or not items:
            continue
        lines.append(f"{key.replace('_', ' ').title()}:")
        for item in items:
            if isinstance(item, dict):
                t = item.get("t", 0.0)
                text = item.get("text", "")
                lines.append(f"- [{format_stamp(float(t))}] {text}")
            else:
                lines.append(f"- {item}")
    return "\n".join(lines)


def _stamp_index(previous: Mapping[str, object] | None) -> dict[str, float]:
    """Map normalized item text to its time stamp across every section."""
    index: dict[str, float] = {}
    for key in _LIST_KEYS:
        items = previous.get(key, []) if isinstance(previous, Mapping) else []
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and isinstance(item.get("t"), (int, float)):
                index.setdefault(normalize_item(_item_text(item)), float(item["t"]))
    return index


def stamp_sections(
    parsed: Mapping[str, object],
    previous: Mapping[str, object] | None,
    fallback_t: float,
) -> dict[str, object]:
    """Turn a full ``[m:ss]``-prefixed section rewrite into stamped items.

    An item without a valid prefix takes the stamp of a previous item with the
    same normalized text, else ``fallback_t`` (the latest input line).
    """
    known = _stamp_index(previous)
    result: dict[str, object] = {"overview": str(parsed.get("overview", ""))}
    for key in _LIST_KEYS:
        items: list[dict[str, object]] = []
        raw_items = parsed.get(key, [])
        for raw in raw_items if isinstance(raw_items, list) else []:
            t, rest = parse_stamp_prefix(str(raw).strip())
            text = rest.strip()
            if not text:
                continue
            if t is None:
                t = known.get(normalize_item(text), float(fallback_t))
            items.append({"text": text, "t": float(t)})
        result[key] = items
    return result


def append_new_items(
    state: Mapping[str, object] | None,
    new: Mapping[str, object],
    batch_t: float,
) -> tuple[dict[str, object], dict[str, object]]:
    """Append a pass A batch to ``state``; return ``(state, added)``.

    Each new item is stamped ``batch_t`` (the batch's first line). Items whose
    normalized text already exists in that section, or repeats in the batch,
    are dropped. ``overview_add`` extends the overview unless already present.
    """
    base = dict(state) if isinstance(state, Mapping) else dict(_EMPTY_SECTIONS)
    added: dict[str, object] = {"overview_add": ""}
    for key in _LIST_KEYS:
        current = list(base.get(key, []) or [])
        seen = {normalize_item(_item_text(item)) for item in current}
        fresh: list[dict[str, object]] = []
        raw_items = new.get(key, [])
        for raw in raw_items if isinstance(raw_items, list) else []:
            text = parse_stamp_prefix(str(raw).strip())[1].strip()
            norm = normalize_item(text)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            fresh.append({"text": text, "t": float(batch_t)})
        base[key] = current + fresh
        added[key] = fresh
    overview = str(base.get("overview", ""))
    addition = str(new.get("overview_add", "")).strip()
    if addition and normalize_item(addition) not in normalize_item(overview):
        base["overview"] = f"{overview} {addition}".strip()
        added["overview_add"] = addition
    else:
        base["overview"] = overview
    return base, added


def merge_added(
    display: Mapping[str, object], added: Mapping[str, object]
) -> dict[str, object]:
    """Apply items appended to the stored state to a pass B display too."""
    result = dict(display)
    for key in _LIST_KEYS:
        current = list(result.get(key, []) or [])
        seen = {normalize_item(_item_text(item)) for item in current}
        extra = added.get(key, [])
        for item in extra if isinstance(extra, list) else []:
            if normalize_item(_item_text(item)) not in seen:
                current.append(item)
        result[key] = current
    addition = str(added.get("overview_add", ""))
    overview = str(result.get("overview", ""))
    if addition and normalize_item(addition) not in normalize_item(overview):
        result["overview"] = f"{overview} {addition}".strip()
    return result


def _replace_placeholders(
    text: str, names: Mapping[str, str], canonical: Callable[[str], str]
) -> str:
    """Replace ``[S:<id>]`` markers with the current fold display names."""

    def resolve(match: re.Match[str]) -> str:
        sid = match.group(1)
        return names.get(canonical(sid)) or names.get(sid) or match.group(0)

    return _PLACEHOLDER.sub(resolve, text)


def _substitute_names(
    sections: object, names: Mapping[str, str], canonical: Callable[[str], str]
) -> dict[str, object]:
    """Apply name substitution to every string in a section object."""
    if not isinstance(sections, Mapping):
        return dict(_EMPTY_SECTIONS)
    result: dict[str, object] = {}
    for key, value in sections.items():
        if isinstance(value, str):
            result[key] = _replace_placeholders(value, names, canonical)
        elif isinstance(value, list):
            out: list[object] = []
            for item in value:
                if isinstance(item, str):
                    out.append(_replace_placeholders(item, names, canonical))
                elif isinstance(item, dict):
                    new_item = dict(item)
                    if isinstance(new_item.get("text"), str):
                        new_item["text"] = _replace_placeholders(
                            new_item["text"], names, canonical
                        )
                    out.append(new_item)
                else:
                    out.append(item)
            result[key] = out
        else:
            result[key] = value
    return result


@dataclass(frozen=True, slots=True)
class _Line:
    """One transcript line already anchored to its document entry id."""

    entry_id: str
    source: str
    text: str
    elapsed: float = field(default=0.0)


def _build_pass_a_prompt(
    state: Mapping[str, object] | None,
    lines: Sequence[_Line],
    speaker_ids: Mapping[str, str],
    *,
    rewrite: bool = False,
) -> str:
    """Build the pass A prompt.

    *rewrite=True* sends the full stamped transcript (``PASS_A_REWRITE_SYSTEM``
    shape).  *rewrite=False* (default) sends only the new lines plus a
    read-only view of the current summary (``PASS_A_SYSTEM`` shape).
    """
    transcript = "\n".join(
        f"[{format_stamp(line.elapsed)}] "
        f"[S:{speaker_ids.get(line.entry_id, 'unknown')}] {line.text}"
        for line in lines
    )
    if rewrite:
        return f"Transcript lines:\n{transcript}\n\nReturn the full JSON summary."
    summary_text = _render_stored_summary(state) if state else "(empty)"
    return (
        f"Current summary (read-only):\n{summary_text}\n\n"
        f"New transcript lines:\n{transcript}\n\n"
        "Return only NEW items as JSON."
    )


def _build_pass_b_prompt(
    state: Mapping[str, object], annotations: Sequence[Mapping[str, object]]
) -> str:
    """Annotation-aware prompt from stored pass A state and annotations."""
    summary_text = _render_stored_summary(state)
    return PASS_B_TEMPLATE.format(
        state=summary_text,
        annotations=json.dumps(list(annotations), ensure_ascii=False),
    )


__all__ = [
    "PASS_A_REWRITE_SYSTEM",
    "PASS_A_SYSTEM",
    "PASS_B_SYSTEM",
    "PASS_B_TEMPLATE",
    "_EMPTY_SECTIONS",
    "_LIST_KEYS",
    "_PLACEHOLDER",
    "_Line",
    "_build_pass_a_prompt",
    "_build_pass_b_prompt",
    "_item_text",
    "_render_stored_summary",
    "_replace_placeholders",
    "_substitute_names",
    "append_new_items",
    "format_stamp",
    "merge_added",
    "normalize_item",
    "parse_new_items",
    "parse_sections",
    "parse_stamp_prefix",
    "stamp_sections",
]

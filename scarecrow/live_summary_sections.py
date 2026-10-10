"""Pure prompt, parsing and placeholder helpers for the live summary."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

_PLACEHOLDER = re.compile(r"\[S:([^\]]+)\]")
_LIST_KEYS = ("key_points", "decisions", "action_items", "open_questions")
_EMPTY_SECTIONS: dict[str, object] = {
    "overview": "",
    "key_points": [],
    "decisions": [],
    "action_items": [],
    "open_questions": [],
}

PASS_A_SYSTEM = (
    "You maintain a running summary of a live meeting transcript. Return ONLY a JSON "
    "object with keys overview (string), key_points, decisions, action_items and "
    "open_questions (each a list of strings). Keep speaker markers such as [S:ls:3] "
    "exactly as written; never invent speaker names."
)
PASS_B_SYSTEM = (
    "You update a running meeting summary with operator annotations. You are given the "
    "transcript-only summary JSON and the current annotations. Return ONLY the same "
    "JSON shape (overview, key_points, decisions, action_items, open_questions), "
    "incorporating the annotations. Keep speaker markers such as [S:ls:3] exactly as "
    "written."
)
PASS_A_TEMPLATE = (
    "Existing transcript-only summary JSON:\n{state}\n\n"
    "New transcript lines (speaker marker + text):\n{transcript}\n\n"
    "Return the updated JSON summary."
)
PASS_B_TEMPLATE = (
    "Transcript-only summary JSON:\n{state}\n\n"
    "Current annotations:\n{annotations}\n\n"
    "Return the annotation-aware JSON summary."
)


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
            result[key] = [
                _replace_placeholders(item, names, canonical)
                if isinstance(item, str)
                else item
                for item in value
            ]
        else:
            result[key] = value
    return result


@dataclass(frozen=True, slots=True)
class _Line:
    """One transcript line already anchored to its document entry id."""

    entry_id: str
    source: str
    text: str


def _build_pass_a_prompt(
    state: Mapping[str, object] | None,
    lines: Sequence[_Line],
    speaker_ids: Mapping[str, str],
) -> str:
    """Transcript-only prompt; takes no annotation argument by construction."""
    transcript = "\n".join(
        f"[S:{speaker_ids.get(line.entry_id, 'unknown')}] {line.text}" for line in lines
    )
    state_text = json.dumps(state, ensure_ascii=False) if state else "{}"
    return PASS_A_TEMPLATE.format(state=state_text, transcript=transcript)


def _build_pass_b_prompt(
    state: Mapping[str, object], annotations: Sequence[Mapping[str, object]]
) -> str:
    """Annotation-aware prompt from stored pass A state and annotations."""
    return PASS_B_TEMPLATE.format(
        state=json.dumps(state, ensure_ascii=False),
        annotations=json.dumps(list(annotations), ensure_ascii=False),
    )


__all__ = [
    "PASS_A_SYSTEM",
    "PASS_A_TEMPLATE",
    "PASS_B_SYSTEM",
    "PASS_B_TEMPLATE",
    "_EMPTY_SECTIONS",
    "_LIST_KEYS",
    "_PLACEHOLDER",
    "_Line",
    "_build_pass_a_prompt",
    "_build_pass_b_prompt",
    "_replace_placeholders",
    "_substitute_names",
    "parse_sections",
]

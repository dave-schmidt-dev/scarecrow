"""Pure prompt, parsing and placeholder helpers for the live summary."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from scarecrow.live_summary_dedup import (
    deduplicate_section_items,
    is_duplicate_point,
    is_exact_duplicate,
    is_near_duplicate,
    item_ids,
)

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

_STYLE_CORE = (
    "Critical points only: decisions, commitments and action items with their "
    "owner, open questions, and key facts. Skip greetings, logistics, small talk "
    "and play-by-play. Exclude commentary, minor examples, rhetorical points, and "
    "repeated or paraphrased facts already represented. Include only material "
    "key facts, decisions, commitments/actions, and unresolved questions. All-empty "
    "output is valid when nothing material is new. Do not drop commitments or "
    "questions to limit the count. Group related NEW facts within this update "
    "into fewer, fuller substantive points instead of a separate point for each "
    "small detail. Preserve every distinct meaningful fact and keep unrelated "
    "topics separate. Decisions and actions may remain concise when complete. "
    "Combine only supported facts; do not invent connections or rewrite prior "
    "items. "
)
_STYLE_ATTRIBUTION = (
    "Use the supplied speaker ID/name map only. "
    "When transcript evidence supports a speaker, prefix the item with that "
    "speaker's exact [S:id] marker so the app can render the current name. "
    'An item starting with a [S:id] marker must not also say "the speaker" '
    'or "this speaker". '
    "Never guess a speaker or write an inferred name; omit attribution when "
    "the evidence is unclear."
)
_STYLE_UNATTRIBUTED = (
    "No speaker identities are known: do not attribute items to a speaker and "
    "never write [S:...] markers, speaker names or speaker labels."
)
_STYLE = _STYLE_CORE + _STYLE_ATTRIBUTION
_PASS_A_BASE = (
    "You maintain a running summary of a live meeting. You get the current summary "
    "(read-only), active CONTEXT notes, and only the new transcript lines. CONTEXT "
    "is background for interpreting the transcript; never summarize a note or say "
    "that a note establishes context. Return ONLY a JSON object with "
    "keys overview_add (string: empty unless the topic shifted, at most one "
    "sentence), key_points, decisions, action_items and open_questions (lists of "
    "strings holding only NEW items not already in the summary; empty lists when "
    "nothing new). Never rewrite or remove existing items. Return plain item text "
    "without Markdown bullets or timestamp prefixes; the runtime owns stamps. "
    "Each list has at most 3 items, each at most 240 characters; overview_add is "
    "at most 240 characters. "
)
PASS_A_SYSTEM = (
    _PASS_A_BASE + "Never put a supplied speaker name in summary text; "
    "use the exact [S:id] marker for supported speaker attribution. " + _STYLE
)
# Used when no speaker has a name yet: no marker is offered or requested.
PASS_A_SYSTEM_UNATTRIBUTED = _PASS_A_BASE + _STYLE_CORE + _STYLE_UNATTRIBUTED
PASS_B_SYSTEM = (
    "You fold operator notes and tasks into a running meeting summary. Return ONLY "
    "JSON with overview, key_points, decisions, action_items, open_questions. "
    "Each list contains at most 3 short strings (240 characters each). Describe "
    "only this note's contribution. Do not rewrite, repeat or remove transcript "
    "items or other notes. TASK means an action item; CONTEXT is background. "
    "All-empty output is valid. Keep [S:id] markers unchanged. "
    'An item starting with a [S:id] marker must not also say "the speaker" '
    'or "this speaker". '
    "No timestamps or bullets."
)
CONTEXT_REBASE_SYSTEM = (
    "Rewrite one bounded overview segment from the accumulated summary. The user "
    "request supplies exactly one segment, not the entire overview, plus at most "
    "one disjoint group of existing stable-ID items. Apply all supplied CONTEXT "
    "notes using the provided summary and evidence; do not require the entire raw "
    "transcript in one request. For any chunk containing an overview segment, "
    "return ONLY JSON with overview, overview_speaker_ids, and rewrites. Overview "
    "is a complete replacement for this segment, not an appended note or "
    "meta-commentary. When CONTEXT meaningfully clarifies the conversation type "
    "or participant roles, reflect that framing directly in this segment; do not "
    "leave it unchanged or describe the note. Preserve every fact represented "
    "in this segment. "
    "Rewrite every target item only when its meaning or supported attribution "
    "changes; preserve its section and all "
    "unreturned history. Select speaker IDs only when supplied evidence supports "
    "that attribution. Existing leading speaker markers have already been "
    "separated into speaker_ids; do not copy markers or write names in overview "
    "or item text. Return known IDs in the matching ID fields so the app can "
    "render current names. Unknown or ambiguous speakers use no ID. Never "
    "invent identities. "
    "Keep every field within the supplied schema limits."
)
CONTEXT_REBASE_CONTINUATION_SYSTEM = (
    "Continue the active bounded context rebase. Apply the same current CONTEXT "
    "notes and exact speaker ID/name map to this disjoint group of existing "
    "stable-ID items. Overview segments are processed separately; this item-only "
    "request contains no overview. Return "
    "ONLY JSON with rewrites for the supplied target items; do not return or "
    "change the overview. Rewrite each target only when meaning or supported "
    "attribution changes. Preserve section and all unreturned history. Use only "
    "speaker IDs supported by the supplied evidence; never invent identities or "
    "write names or markers in item text. Keep fields within the schema limits."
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


def clean_item_prefix(text: str) -> tuple[float | None, str]:
    """Remove repeated leading bullets/stamps, retaining the first valid stamp.

    Speaker placeholders and interior bracketed text are never changed.
    """
    text = text.strip()
    first = None
    while text:
        bullet = re.match(r"^(?:[-*•]\s+|\d+[.)]\s+)", text)
        if bullet:
            text = text[bullet.end() :].lstrip()
            continue
        stamp, rest = parse_stamp_prefix(text)
        if stamp is None:
            break
        if first is None:
            first = stamp
        text = rest.lstrip()
    return first, text


def normalize_item(text: str) -> str:
    """Lowercase, collapse whitespace, strip surrounding punctuation for dedupe."""
    text = text.lower()
    text = re.sub(r"\s+", " ", text).strip()
    text = text.strip(".,;:!?\"'-")
    return text


def parse_sections(raw: str | None) -> dict[str, object] | None:
    """Validate a bounded single-note output with the independent strict parser."""
    from scarecrow.live_summary_requests import parse_output

    return parse_output(raw, annotation=True)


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
            t, rest = clean_item_prefix(str(raw))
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
    # Assign IDs to legacy rows before filtering
    base = item_ids(base, "transcript")
    added: dict[str, object] = {"overview_add": ""}
    for key in _LIST_KEYS:
        current = list(base.get(key, []) or [])
        fresh: list[dict[str, object]] = []
        raw_items = new.get(key, [])
        for raw in raw_items if isinstance(raw_items, list) else []:
            _, text = clean_item_prefix(str(raw))
            text = text.strip()
            if not text or is_duplicate_point(text, current + fresh):
                continue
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


def _replace_placeholders(
    text: str, names: Mapping[str, str], canonical: Callable[[str], str]
) -> str:
    """Replace ``[S:<id>]`` markers with the current fold display names.

    A marker with no current name is dropped with its own trailing colon and
    spacing, never shown raw; a comma before it goes only in a pure marker
    list (``[S:a], [S:b]:``). A named marker collapses only by identity (see
    ``_marker_collapses``), so ``Dave [S:dave]`` and ``[S:dave] [S:dave]``
    render ``Dave`` once.
    """
    out: list[str] = []
    cursor = 0
    previous_end: int | None = None
    previous_id: str | None = None
    for match in _PLACEHOLDER.finditer(text):
        sid = match.group(1)
        identity = str(canonical(sid))
        name = str(names.get(identity) or names.get(sid) or "").strip()
        before = text[cursor : match.start()]
        cursor = match.end()
        if name:
            previous_end = match.end()
            if _marker_collapses(before, name, identity == previous_id):
                out.append(before.rstrip())
            else:
                out.append(before + name)
            previous_id = identity
            continue
        in_marker_list = previous_end is not None and re.fullmatch(r"\s*,\s*", before)
        previous_end = match.end()
        if in_marker_list:
            before = ""
        else:
            trailing = re.match(r"\s*(?::\s*|,\s*(?=\[S:))?", text[cursor:])
            cursor += trailing.end()
        if cursor >= len(text) or text[cursor] in ".,;:!?":
            before = before.rstrip()
        out.append(before)
    out.append(text[cursor:])
    return "".join(out)


def _marker_collapses(before: str, name: str, same_as_previous: bool) -> bool:
    """Whether a named marker repeats who the text just named.

    ``before`` is the source text since the previous marker. The marker
    collapses when it directly follows a marker for the same speaker (with or
    without whitespace between), or when it follows a space after that
    speaker's exact name as a whole word. Names compare after NFC
    normalization only, never case-folded, so "will [S:will]" keeps both.
    """
    if same_as_previous and not before.strip():
        return True
    stem = before.rstrip()
    return stem != before and _ends_with_word(stem, name)


def _ends_with_word(text: str, word: str) -> bool:
    """True when ``text`` ends with ``word`` (NFC, case-sensitive) as a word."""
    text = unicodedata.normalize("NFC", text)
    word = unicodedata.normalize("NFC", word)
    if not word or not text.endswith(word):
        return False
    start = len(text) - len(word)
    return start == 0 or not (text[start - 1].isalnum() or text[start - 1] in "_'")


def _substitute_names(
    sections: object,
    names: Mapping[str, str],
    canonical: Callable[[str], str],
    *,
    include_attribution: bool = False,
    content_first: bool = False,
) -> dict[str, object]:
    """Render names; publication may hide overview/key-point attribution only."""
    if not isinstance(sections, Mapping):
        return dict(_EMPTY_SECTIONS)
    # This local import keeps the marker parser beside speaker-label rules
    # without creating a module import cycle.
    from scarecrow.live_summary_labels import _display_attributed_text

    result: dict[str, object] = {}
    for key, value in sections.items():
        hide_labels = content_first and key in {"overview", "key_points"}
        if isinstance(value, str):
            result[key] = _display_attributed_text(
                value,
                names,
                canonical,
                include_attribution=False,
                content_first=hide_labels,
            )[0]
        elif isinstance(value, list):
            out: list[object] = []
            for item in value:
                if isinstance(item, str):
                    out.append(
                        _display_attributed_text(
                            item,
                            names,
                            canonical,
                            include_attribution=False,
                            content_first=hide_labels,
                        )[0]
                    )
                elif isinstance(item, dict):
                    new_item = dict(item)
                    if hide_labels:
                        new_item.pop("attribution", None)
                    if isinstance(new_item.get("text"), str):
                        display_text, attribution = _display_attributed_text(
                            new_item["text"],
                            names,
                            canonical,
                            include_attribution=include_attribution,
                            content_first=hide_labels,
                        )
                        new_item["text"] = display_text
                        if include_attribution:
                            new_item.pop("attribution", None)
                            if attribution is not None:
                                new_item["attribution"] = attribution
                    out.append(new_item)
                else:
                    out.append(item)
            result[key] = out
        else:
            result[key] = value
    return result


def speaker_name_map(
    names: Mapping[str, str], canonical: Callable[[str], str]
) -> dict[str, str]:
    """Return only current fold labels keyed by their canonical speaker IDs."""
    result: dict[str, str] = {}
    for speaker_id, raw_name in names.items():
        name = str(raw_name).strip()
        if not name or name.casefold() in {"unknown", "unidentified"}:
            continue
        result[canonical(str(speaker_id))] = name
    return result


@dataclass(frozen=True, slots=True)
class _Line:
    """One transcript line already anchored to its document entry id."""

    entry_id: str
    source: str
    text: str
    elapsed: float = field(default=0.0)
    duration: float = field(default=0.0, compare=False)


def key_point_cap(lines: Sequence[_Line]) -> int:
    """Scale one update's key-point allowance to how much was said.

    A short batch rarely holds more than one new idea; a fixed allowance of
    three becomes a quota and turns the summary into a paraphrase.
    """
    words = sum(len(line.text.split()) for line in lines)
    return 1 if words < 150 else 2 if words < 300 else 3


def _build_pass_a_prompt(
    state: Mapping[str, object] | None,
    lines: Sequence[_Line],
    speaker_ids: Mapping[str, str],
    speaker_names: Mapping[str, str] | None = None,
    context_notes: Sequence[Mapping[str, str]] = (),
) -> str:
    """Include bounded history, current labels/context, and only new lines.

    A speaker marker is rendered only for a speaker present in the name map; with
    no mapped speaker the prompt carries no marker and no (empty) speaker map.
    """
    names = dict(speaker_names or {})

    def marker(line: _Line) -> str:
        speaker = speaker_ids.get(line.entry_id, "unknown")
        return f"[S:{speaker}] " if speaker in names else ""

    transcript = "\n".join(
        f"[{format_stamp(line.elapsed)}] {marker(line)}{line.text}" for line in lines
    )
    summary_text = _render_stored_summary(state) if state else "(empty)"
    contexts = list(context_notes)
    speaker_map = (
        f"Current speaker ID/name map (operator-provided labels only):\n{names}\n\n"
        if names
        else ""
    )
    return (
        f"Current summary (read-only):\n{summary_text}\n\n"
        f"{speaker_map}"
        "Active CONTEXT notes (background only; do not summarize as note content):\n"
        f"{contexts}\n\n"
        f"New transcript lines:\n{transcript}\n\n"
        f"Return at most {key_point_cap(lines)} key_points for these lines, and "
        "none when they only continue or illustrate an existing point. "
        "Return only NEW items as JSON."
    )


__all__ = [
    "CONTEXT_REBASE_SYSTEM",
    "PASS_A_SYSTEM",
    "PASS_A_SYSTEM_UNATTRIBUTED",
    "PASS_B_SYSTEM",
    "_EMPTY_SECTIONS",
    "_LIST_KEYS",
    "_PLACEHOLDER",
    "_Line",
    "_build_pass_a_prompt",
    "_item_text",
    "_render_stored_summary",
    "_replace_placeholders",
    "_substitute_names",
    "append_new_items",
    "deduplicate_section_items",
    "format_stamp",
    "is_duplicate_point",
    "is_exact_duplicate",
    "is_near_duplicate",
    "item_ids",
    "key_point_cap",
    "normalize_item",
    "parse_sections",
    "parse_stamp_prefix",
    "speaker_name_map",
    "stamp_sections",
]

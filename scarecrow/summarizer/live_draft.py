"""Load and render the live-notes draft for seeding the post-stop summary.

The live summary sidecar (``live_summary.json``) is written incrementally
during recording by a smaller model.  After the session stops, the
authoritative 26B summary admits the draft as a starting-point hint, not as
ground truth — the transcript always wins.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

from scarecrow import session_layout as layout

# Name alias kept for test imports; source code routes the path through
# session_layout so a state-directory move needs no change here.
_SIDECAR_FILENAME = layout.LIVE_SUMMARY.name
_SIZE_CAP_BYTES = 256 * 1024  # 256 KiB raw-file cap before parsing
_RENDER_CAP_CHARS = 24_000  # rendered block char cap; return "" if exceeded

_LIST_KEYS = ("key_points", "decisions", "action_items", "open_questions")
_SECTION_LABELS = {
    "key_points": "Key points",
    "decisions": "Decisions",
    "action_items": "Action items",
    "open_questions": "Open questions",
}

_INSTRUCTION = (
    "Use this draft as your starting point. Keep every draft point the "
    "transcript supports, with its time stamp. Add nuance and context, and "
    "add any decisions, commitments, action items and open questions the draft "
    "missed. The transcript is authoritative: if a draft point contradicts it, "
    "follow the transcript. Only if you corrected or removed a draft point, end "
    'the ## Summary section with one sentence starting "Corrected from live '
    'notes:" that names what changed; it is part of that section, not a new one.'
)


def _fmt_stamp(seconds: float) -> str:
    """Format elapsed seconds as ``[m:ss]`` or ``[h:mm:ss]`` from one hour.

    Args:
        seconds: Elapsed recording time in seconds.

    Returns:
        A bracketed timestamp string, e.g. ``[4:37]`` or ``[1:02:15]``.
    """
    total = max(0, math.floor(seconds))
    if total >= 3600:
        h = total // 3600
        m = (total % 3600) // 60
        s = total % 60
        return f"[{h}:{m:02d}:{s:02d}]"
    m = total // 60
    s = total % 60
    return f"[{m}:{s:02d}]"


def _render_item(item: object, schema: int) -> str | None:
    """Return a rendered bullet string or ``None`` for malformed/empty items.

    Args:
        item: A list element from the live-summary sidecar sections.
        schema: The sidecar schema version (1 = plain string; 2 = dict with
            ``text`` and optional ``t``).

    Returns:
        A bullet string like ``"- [4:37] point text"`` or ``"- point text"``,
        or ``None`` when the item is malformed or produces empty text.
    """
    if schema == 2:
        if not isinstance(item, dict):
            return None
        text = item.get("text", "")
        if not isinstance(text, str) or not text.strip():
            return None
        t = item.get("t")
        if isinstance(t, (int, float)) and not isinstance(t, bool) and math.isfinite(t):
            return f"- {_fmt_stamp(t)} {text.strip()}"
        return f"- {text.strip()}"
    # Schema 1: plain string items
    if not isinstance(item, str) or not item.strip():
        return None
    return f"- {item.strip()}"


def load_live_draft(session_dir: Path) -> str:
    """Load and render the live-notes draft from a session directory.

    Reads ``live_summary.json`` from *session_dir*, validates its structure,
    and returns a formatted prompt fragment for seeding the post-stop summary.
    The file must be a regular file (not a symlink) and must not exceed 256 KiB
    before parsing.

    Both schema versions are accepted:

    * **Schema 1** (no ``schema`` key): list sections contain plain strings.
    * **Schema 2** (``schema: 2``): list sections contain ``{"text": str, "t":
      float}`` dicts; ``t`` (elapsed seconds) is optional.  Malformed items
      (non-dict, missing/non-string ``text``, empty text) are silently skipped.

    Returns ``""`` when:

    * The file is absent or unreadable.
    * The file is a symlink.
    * The raw bytes exceed 256 KiB.
    * JSON parsing fails.
    * No non-empty overview or list item is found.
    * The rendered block exceeds 24,000 characters.

    Args:
        session_dir: Path to the session directory containing
            ``live_summary.json``.

    Returns:
        A formatted draft block string, or ``""`` when the draft is absent,
        unreadable, empty, or oversized.
    """
    # New bounded schema2 hint keeps long recordings useful without discarding
    # their full live_summary.json history. Legacy sidecars remain supported.
    seed_path = layout.LIVE_SUMMARY_SEED.at(session_dir)
    path = (
        seed_path
        if seed_path.exists() or seed_path.is_symlink()
        else layout.LIVE_SUMMARY.at(session_dir)
    )
    if path.is_symlink():
        return ""
    try:
        if path.stat().st_size > _SIZE_CAP_BYTES:
            return ""
        with path.open("rb") as handle:
            raw = handle.read(_SIZE_CAP_BYTES + 1)
    except OSError:
        return ""
    if len(raw) > _SIZE_CAP_BYTES:
        return ""
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""

    schema = data.get("schema", 1)
    sections = data.get("seed_sections", data.get("sections"))
    if not isinstance(sections, dict):
        return ""

    overview = sections.get("overview", "")
    if not isinstance(overview, str):
        overview = ""
    overview = overview.strip()

    lines: list[str] = []

    header = (
        "Live notes draft (written during the recording by a smaller model; "
        "time stamps are elapsed recording time):"
    )
    lines.append(header)

    if overview:
        lines.append(f"Overview: {overview}")

    has_content = bool(overview)

    for key in _LIST_KEYS:
        raw_items = sections.get(key, [])
        if not isinstance(raw_items, list):
            continue
        rendered: list[str] = []
        for item in raw_items:
            bullet = _render_item(item, schema)
            if bullet is not None:
                rendered.append(bullet)
        if rendered:
            has_content = True
            lines.append(f"{_SECTION_LABELS[key]}:")
            lines.extend(rendered)

    if not has_content:
        return ""

    lines.append("")
    lines.append(_INSTRUCTION)

    block = "\n".join(lines)
    if len(block) > _RENDER_CAP_CHARS:
        return ""
    return block

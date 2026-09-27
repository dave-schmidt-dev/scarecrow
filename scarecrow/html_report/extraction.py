"""
Session data extraction and formatting: clock/duration formatting, non-transcript event
description, per-minute event bucketing, subject/window/participant extraction,
leftover-task normalization, and task correspondence matching.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

# ---------------------------------------------------------------------------
# Transcript shaping
# ---------------------------------------------------------------------------


def _format_clock(seconds: int) -> str:
    h, rem = divmod(max(0, seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


def _format_duration_long(seconds: int) -> str:
    if seconds <= 0:
        return "0s"
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    if s and not h:
        parts.append(f"{s}s")
    return " ".join(parts) or "0s"


def _describe_non_transcript(item: dict) -> str:
    """Short, human-readable label for a non-transcript item.

    Used as a fallback preview when a minute bucket has no transcript
    line — so the collapsed minute summary still says something useful
    instead of looking empty.
    """
    kind = item.get("kind", "")
    if kind == "note":
        tag = (item.get("tag") or "NOTE").upper()
        text = (item.get("text") or "").strip()
        if not text and tag in ("TASK", "CONTEXT"):
            return f"⚑ [{tag}] moment flagged"
        return f"[{tag}] {text}" if text else f"[{tag}]"
    if kind == "pause":
        return "Recording paused"
    if kind == "resume":
        return "Recording resumed"
    if kind == "divider":
        return "Divider"
    if kind in ("mute", "unmute"):
        source = item.get("source", "mic")
        label = "Mic" if source == "mic" else "Sys audio"
        action = "muted" if kind == "mute" else "unmuted"
        return f"{label} {action}"
    return ""


def _bucket_events_by_minute(events: list[dict]) -> list[dict]:
    """Return a list of {minute, items: [...]} for display.

    Items preserve their order within a minute and carry ``event_idx`` so
    downstream renderers can correlate them with sidebar artifacts (e.g.
    matching TASK notes to action items).  Event types surfaced:
      * transcript (with optional speaker label)
      * note (NOTE / TASK / CONTEXT)
      * divider (visual separator)
      * pause / resume
      * mute / unmute (with source)
    """
    buckets: dict[int, list[dict]] = {}
    for idx, ev in enumerate(events):
        kind = ev.get("type", "")
        if kind not in (
            "transcript",
            "note",
            "divider",
            "pause",
            "resume",
            "mute",
            "unmute",
        ):
            continue
        elapsed = int(ev.get("elapsed", 0) or 0)
        minute = elapsed // 60
        item: dict = {"elapsed": elapsed, "kind": kind, "event_idx": idx}

        if kind == "transcript":
            text = (ev.get("text") or "").strip()
            if not text:
                continue
            item["text"] = text
            item["speaker"] = ev.get("speaker") or None
            item["source"] = ev.get("source")
        elif kind == "note":
            tag = (ev.get("tag") or "NOTE").upper()
            if tag == "SPEAKERS":
                continue
            text = (ev.get("text") or "").strip()
            # Zero-content TASK/CONTEXT notes are moment-flags; let them through.
            if not text and tag not in ("TASK", "CONTEXT"):
                continue
            item["tag"] = tag
            item["text"] = text  # may be "" for marker flags
        elif kind in ("mute", "unmute"):
            item["source"] = ev.get("source", "mic")
        # divider / pause / resume need no extra fields

        buckets.setdefault(minute, []).append(item)

    out: list[dict] = []
    for minute in sorted(buckets):
        out.append({"minute": minute, "items": buckets[minute]})
    return out


def _extract_subject(events: list[dict], fallback: str) -> str:
    """Most recent session_renamed wins; otherwise fall back to dir name."""
    name = ""
    for ev in events:
        if ev.get("type") == "session_renamed":
            candidate = (ev.get("name") or "").strip()
            if candidate:
                name = candidate
    return name or fallback


def _extract_session_window(events: list[dict]) -> tuple[str | None, int]:
    """Return (ISO start timestamp, elapsed seconds)."""
    start: str | None = None
    elapsed = 0
    for ev in events:
        kind = ev.get("type")
        if kind == "session_start" and not start:
            start = ev.get("timestamp")
        if kind == "session_metrics":
            elapsed = max(elapsed, int(ev.get("elapsed", 0) or 0))
        if kind == "segment_boundary":
            elapsed = max(elapsed, int(ev.get("elapsed", 0) or 0))
    return start, elapsed


def _extract_participants(events: list[dict]) -> list[str]:
    """Extract participant names from SPEAKERS notes (latest wins)."""
    names: list[str] = []
    seen: set[str] = set()
    for ev in events:
        if ev.get("type") != "note" or (ev.get("tag") or "").upper() != "SPEAKERS":
            continue
        text = ev.get("text") or ""
        for part in text.split():
            if ":" not in part:
                continue
            _, raw = part.split(":", 1)
            for name in raw.split(","):
                name = name.strip()
                if name and name.lower() not in seen:
                    seen.add(name.lower())
                    names.append(name)
    return names


def _leftover_task_notes(events: list[dict], known: Iterable[str]) -> list[str]:
    """Return [TASK] note texts not already represented in Action Items."""
    known_norm = {_normalize(t) for t in known}
    out: list[str] = []
    seen: set[str] = set()
    for ev in events:
        if ev.get("type") != "note" or (ev.get("tag") or "").upper() != "TASK":
            continue
        text = (ev.get("text") or "").strip()
        if not text:
            continue
        norm = _normalize(text)
        if norm in known_norm or norm in seen:
            continue
        seen.add(norm)
        out.append(text)
    return out


def _normalize(text: str) -> str:
    return re.sub(r"\W+", " ", text).strip().lower()


def _build_task_correspondence(
    events: list[dict], action_items_raw: list[tuple[bool, str]]
) -> tuple[list[dict], dict[int, dict]]:
    """Pair action items with originating ``[TASK]`` notes.

    Returns ``(sidebar_items, source_idx_to_sidebar)``:
      * ``sidebar_items`` — ordered, numbered list of dicts the sidebar
        renderer consumes. Each entry has ``sidebar_id``, ``number``,
        ``checked``, ``text``, ``source_event_idx`` (or None), and
        ``from_transcript`` (True if the entry originated from a TASK note
        with no matching action item).
      * ``source_idx_to_sidebar`` — for each event index that is a TASK note
        backed by a sidebar entry, maps idx → that sidebar entry. Used by
        the minute renderer to emit a "→ #N" badge.
    """
    # Collect TASK note events with their indices and normalized text.
    task_notes: list[tuple[int, str, str]] = []
    for idx, ev in enumerate(events):
        if ev.get("type") != "note" or (ev.get("tag") or "").upper() != "TASK":
            continue
        text = (ev.get("text") or "").strip()
        if not text:
            continue
        task_notes.append((idx, text, _normalize(text)))

    # Group by normalized text for greedy first-match assignment.
    notes_by_norm: dict[str, list[tuple[int, str]]] = {}
    for idx, text, norm in task_notes:
        notes_by_norm.setdefault(norm, []).append((idx, text))

    sidebar_items: list[dict] = []
    used_idxs: set[int] = set()
    source_idx_to_sidebar: dict[int, dict] = {}

    for i, (checked, text) in enumerate(action_items_raw, start=1):
        norm = _normalize(text)
        source_idx: int | None = None
        for cand_idx, _cand_text in notes_by_norm.get(norm, []):
            if cand_idx not in used_idxs:
                source_idx = cand_idx
                used_idxs.add(cand_idx)
                break
        entry = {
            "sidebar_id": f"a{i}",
            "number": i,
            "checked": checked,
            "text": text,
            "source_event_idx": source_idx,
            "from_transcript": False,
        }
        sidebar_items.append(entry)
        if source_idx is not None:
            source_idx_to_sidebar[source_idx] = entry

    # Leftover TASK notes (no matching action item) become additional
    # sidebar entries so nothing the user explicitly tagged gets lost.
    next_number = len(sidebar_items) + 1
    for idx, text, _norm in task_notes:
        if idx in used_idxs:
            continue
        entry = {
            "sidebar_id": f"a{next_number}",
            "number": next_number,
            "checked": False,
            "text": text,
            "source_event_idx": idx,
            "from_transcript": True,
        }
        sidebar_items.append(entry)
        source_idx_to_sidebar[idx] = entry
        next_number += 1

    return sidebar_items, source_idx_to_sidebar

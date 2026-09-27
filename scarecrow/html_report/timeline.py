"""Per-minute timeline block rendering, flattening, and assembly for the report body."""

from __future__ import annotations

import html
import json

from .extraction import _describe_non_transcript, _format_clock


def _render_minute(
    minute: dict, source_idx_to_sidebar: dict[int, dict] | None = None
) -> str:
    source_idx_to_sidebar = source_idx_to_sidebar or {}
    items = minute["items"]
    start_clock = _format_clock(minute["minute"] * 60)
    # Preview: first transcript line for the minute, truncated. When the
    # minute has no transcript (e.g. only a pause/divider/state event),
    # fall back to a short label for the first non-transcript item so the
    # collapsed summary still conveys what's in there.
    preview = ""
    for it in items:
        if it["kind"] == "transcript":
            txt = it["text"]
            preview = (txt[:90] + "…") if len(txt) > 90 else txt
            break
    if not preview:
        for it in items:
            label = _describe_non_transcript(it)
            if label:
                preview = (label[:90] + "…") if len(label) > 90 else label
                break

    rows: list[str] = []
    speakers_seen: set[str] = set()
    for it in items:
        ts = _format_clock(it["elapsed"])
        kind = it["kind"]
        if kind == "transcript":
            speaker = it.get("speaker") or (
                "Mic"
                if it.get("source") == "mic"
                else "Sys"
                if it.get("source") == "sys"
                else ""
            )
            if speaker:
                speakers_seen.add(speaker)
            sp_html = (
                f'<span class="speaker">{html.escape(speaker)}</span>'
                if speaker
                else '<span class="speaker"></span>'
            )
            speaker_attr = (
                f' data-speaker="{html.escape(speaker, quote=True)}"' if speaker else ""
            )
            rows.append(
                f'<div class="line"{speaker_attr}><span class="ts">{ts}</span>{sp_html}'
                f'<span class="text">{html.escape(it["text"])}</span></div>'
            )
        elif kind == "note":
            tag = it["tag"]
            # TASK notes are promoted to standalone callouts between minutes
            # by the assembler in render_session_report; skip them here so
            # they don't render twice.
            if tag == "TASK":
                continue
            css = "context" if tag == "CONTEXT" else "note"
            rows.append(
                f'<div class="line {css}">'
                f'<span class="ts">{ts}</span>'
                f'<span class="speaker">[{html.escape(tag)}]</span>'
                f'<span class="text">{html.escape(it["text"])}</span></div>'
            )
        elif kind == "divider":
            rows.append(
                f'<div class="line divider"><span class="ts">{ts}</span>'
                f'<span class="speaker"></span><span class="text">— divider —</span></div>'
            )
        elif kind == "pause":
            rows.append(
                f'<div class="line event"><span class="ts">{ts}</span>'
                f'<span class="speaker"></span><span class="text">Recording paused</span></div>'
            )
        elif kind == "resume":
            rows.append(
                f'<div class="line event"><span class="ts">{ts}</span>'
                f'<span class="speaker"></span><span class="text">Recording resumed</span></div>'
            )
        elif kind in ("mute", "unmute"):
            source = it.get("source", "mic")
            label = "Mic" if source == "mic" else "Sys audio"
            action = "muted" if kind == "mute" else "unmuted"
            rows.append(
                f'<div class="line event"><span class="ts">{ts}</span>'
                f'<span class="speaker"></span>'
                f'<span class="text">{html.escape(f"{label} {action}")}</span></div>'
            )

    body = "\n".join(rows)
    preview_html = (
        f' <span class="preview">— {html.escape(preview)}</span>' if preview else ""
    )
    speakers_attr = (
        f' data-speakers="{html.escape(json.dumps(sorted(speakers_seen)), quote=True)}"'
        if speakers_seen
        else ""
    )
    return (
        f'<details class="minute"{speakers_attr}><summary>'
        f'<span class="timecode">{start_clock}</span>'
        f"Minute {minute['minute'] + 1}{preview_html}"
        f"</summary>\n"
        f'<div class="body">\n{body}\n</div>\n'
        f"</details>"
    )


def _flatten_minute_blocks(minutes: list[dict]) -> list[dict]:
    """Interleave minute buckets with extracted TASK callouts.

    Returns a flat, chronologically ordered list of blocks where each block
    is either ``{"kind": "minute", ...}`` (rendered as a collapsible
    ``<details>``), ``{"kind": "task", ...}`` (explicit amber callout),
    or ``{"kind": "task_flag", ...}`` (zero-content moment-flag callout,
    rendered with a muted outline style and ⚑ glyph).

    A TASK is placed AFTER its own minute (not at its exact elapsed
    position) so the callout sits between minute rows visually. The
    timecode on the callout preserves the precise moment.
    """
    blocks_with_keys: list[tuple[tuple, dict]] = []
    for bucket in minutes:
        minute_n = bucket["minute"]
        non_task_items: list[dict] = []
        task_items: list[dict] = []
        for item in bucket["items"]:
            if item.get("kind") == "note" and (item.get("tag") or "").upper() == "TASK":
                task_items.append(item)
            else:
                non_task_items.append(item)
        # The minute block sorts first within its slot (sub-key 0).
        if non_task_items:
            blocks_with_keys.append(
                (
                    (minute_n, 0, 0),
                    {"kind": "minute", "minute": minute_n, "items": non_task_items},
                )
            )
        # Tasks sort after the minute (sub-key 1), preserving inter-task order
        # by their elapsed time.  Zero-content notes become task_flag blocks.
        for item in task_items:
            text = (item.get("text") or "").strip()
            block_kind = "task" if text else "task_flag"
            blocks_with_keys.append(
                (
                    (minute_n, 1, item["elapsed"]),
                    {
                        "kind": block_kind,
                        "elapsed": item["elapsed"],
                        "event_idx": item.get("event_idx", -1),
                        "text": text,
                    },
                )
            )
    blocks_with_keys.sort(key=lambda kv: kv[0])
    return [b for _, b in blocks_with_keys]


def _assemble_timeline_blocks(
    minutes: list[dict], sidebar_items: list[dict]
) -> list[dict]:
    """Same as _flatten_minute_blocks plus a closing 'outcomes' section
    for sidebar items not anchored to a transcript TASK note.

    The closing section is a header block + one ``outcome`` block per
    unanchored sidebar item, in sidebar order.
    """
    blocks = _flatten_minute_blocks(minutes)
    outcomes = [item for item in sidebar_items if item.get("source_event_idx") is None]
    if outcomes:
        blocks.append({"kind": "outcomes_header"})
        for entry in outcomes:
            blocks.append({"kind": "outcome", "sidebar_entry": entry})
    return blocks

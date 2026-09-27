"""Task and outcome callout HTML rendering."""

from __future__ import annotations

import html

from .extraction import _format_clock
from .markdown import _render_inline


def _render_task_callout(
    block: dict, source_idx_to_sidebar: dict[int, dict] | None = None
) -> str:
    """Render a standalone TASK milestone that sits between minute rows."""
    source_idx_to_sidebar = source_idx_to_sidebar or {}
    sidebar = source_idx_to_sidebar.get(block.get("event_idx", -1))
    ts = _format_clock(block["elapsed"])
    id_attr = ""
    badge_html = ""
    if sidebar:
        id_attr = f' id="task-src-{sidebar["sidebar_id"]}"'
        badge_html = (
            f' <a class="task-link" href="#{sidebar["sidebar_id"]}" '
            f'title="Jump to Task #{sidebar["number"]} in sidebar">'
            f"→ #{sidebar['number']}</a>"
        )
    return (
        f'<div class="task-callout"{id_attr}>'
        f'<span class="ts">{ts}</span>'
        f'<span class="marker">Task</span>'
        f'<span class="text">{html.escape(block["text"])}{badge_html}</span>'
        f"</div>"
    )


def _render_task_flag_callout(block: dict, events: list[dict] | None = None) -> str:
    """Render a zero-content TASK moment-flag between minute rows.

    Uses the preceding transcript line (from the same minute bucket) as a
    preview so the timeline rail still reads.  Visual style: muted dashed
    border, ⚑ glyph — distinct from the amber explicit-task callout.
    """
    ts = _format_clock(block["elapsed"])
    event_idx = block.get("event_idx", -1)

    # Find the preceding transcript line to use as preview context.
    preview = ""
    if events and event_idx > 0:
        for i in range(event_idx - 1, -1, -1):
            ev = events[i]
            if ev.get("type") == "transcript":
                txt = (ev.get("text") or "").strip()
                if txt:
                    preview = (txt[:80] + "…") if len(txt) > 80 else txt
                    break

    preview_html = (
        f' <span style="font-weight:400;opacity:0.7;">— {html.escape(preview)}</span>'
        if preview
        else ""
    )
    return (
        f'<div class="task-flag-callout">'
        f'<span class="ts">{ts}</span>'
        f'<span class="marker">⚑ Task</span>'
        f'<span class="text">moment flagged{preview_html}</span>'
        f"</div>"
    )


def _render_tasks(sidebar_items: list[dict]) -> str:
    """Render the numbered Tasks list with cross-links back to transcript.

    Every entry gets a ``↗`` link to its representation on the timeline:
    inline TASK callout for entries with a transcript anchor, or the
    closing "Outcomes from this call" block for entries without one. The
    target id is the same (``task-src-<sidebar_id>``) in both cases.
    """
    if not sidebar_items:
        return '<p class="meta">No action items.</p>'
    rows: list[str] = []
    for entry in sidebar_items:
        checked = entry["checked"]
        attr = " checked" if checked else ""
        sidebar_id = entry["sidebar_id"]
        title = (
            "Jump to source in transcript"
            if entry.get("source_event_idx") is not None
            else "Jump to outcomes section"
        )
        src_html = (
            f' <a class="task-link" href="#task-src-{sidebar_id}" title="{title}">↗</a>'
        )
        from_tag = (
            '<span class="from-transcript">from [TASK] note</span>'
            if entry.get("from_transcript")
            else ""
        )
        rows.append(
            f'<li id="{sidebar_id}">'
            f'<span class="num">#{entry["number"]}</span>'
            f'<input type="checkbox" disabled{attr}>'
            f'<span class="task-text">{_render_inline(entry["text"])}{src_html}</span>'
            f"{from_tag}"
            f"</li>"
        )
    return '<ul class="tasklist">\n' + "\n".join(rows) + "\n</ul>"


def _render_outcomes_header() -> str:
    return (
        '<div class="outcomes-header">'
        "<h3>Outcomes from this call</h3>"
        '<p class="meta">These action items came from the model\'s overall '
        "analysis and aren't anchored to a specific moment. "
        "Tip: tag moments with <code>[TASK]</code> mid-call to place them on "
        "the timeline at their exact time."
        "</p>"
        "</div>"
    )


def _render_outcome_callout(block: dict) -> str:
    """Outcome callout — same visual family as a task callout, but explicitly
    labeled as not having a timeline anchor (no timestamp, 'Outcome' marker).
    """
    entry = block["sidebar_entry"]
    sidebar_id = entry["sidebar_id"]
    badge_html = (
        f' <a class="task-link" href="#{sidebar_id}" '
        f'title="Jump to Task #{entry["number"]} in sidebar">'
        f"→ #{entry['number']}</a>"
    )
    return (
        f'<div class="task-callout outcome" id="task-src-{sidebar_id}">'
        f'<span class="ts">—</span>'
        f'<span class="marker">Outcome</span>'
        f'<span class="text">{html.escape(entry["text"])}{badge_html}</span>'
        f"</div>"
    )

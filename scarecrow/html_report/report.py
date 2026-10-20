"""Module logger and the top-level HTML session report assembly/writing entry point."""

from __future__ import annotations

import html
import logging
from datetime import datetime
from pathlib import Path

from scarecrow.annotations import project_annotations

from .assets import _CSS, _CSS_PRINT, _REPORT_JS
from .callouts import (
    _render_outcome_callout,
    _render_outcomes_header,
    _render_task_callout,
    _render_task_flag_callout,
    _render_tasks,
)
from .extraction import (
    _bucket_events_by_minute,
    _build_task_correspondence,
    _extract_participants,
    _extract_session_window,
    _extract_subject,
    _format_duration_long,
)
from .markdown import (
    _extract_action_items,
    _render_bullets,
    _render_paragraphs,
    _split_sections,
)
from .timeline import _assemble_timeline_blocks, _render_minute

log = logging.getLogger("scarecrow.html_report")


def render_session_report(
    session_dir: Path,
    *,
    summary_md_text: str,
    events: list[dict],
    stats: dict | None = None,
    output_name: str = "summary.html",
    print_mode: bool = False,
    subject_fallback: str | None = None,
) -> Path:
    """Render summary.html (or a print-mode variant) for a session.

    Args:
        session_dir: Directory containing transcript.jsonl and summary.md.
        summary_md_text: The structured markdown produced by the LLM (with or
            without the metadata footer).
        events: Raw transcript events (as parsed from transcript.jsonl, with
            speaker labels already applied).
        stats: Optional dict with keys: model, backend_info, transcript_words,
            summary_words, total_tokens, summarize_seconds, n_segments.
        output_name: Output filename (default ``summary.html``).
        print_mode: When True, render a print-friendly DIGEST variant — a
            2-4 page shareable meeting brief, not the full transcript:
            - Keeps header, Summary of events, Key Points, Tasks & TODOs
              (linearised after Key Points), "Outcomes from this call",
              and the Data band.
            - The minute-by-minute timeline is REPLACED by a compact
              "Flagged moments" section: only explicit ``[TASK]`` amber
              callouts and zero-content ⚑ flag callouts, chronological,
              with timestamp + preview. Omitted cleanly when none exist.
            - Sticky positioning disabled; chips are plain spans; the
              Expand/Collapse-all toggle and all interactive JS are omitted.
            - ``print-color-adjust: exact`` CSS so the dark theme survives
              printing; ``@page`` margins and ``break-inside: avoid``.
            When False (default), output is byte-identical to the previous
            behaviour and existing tests pass unmodified.
        subject_fallback: Title used when no ``session_renamed`` event names
            the session. Defaults to ``session_dir.name``; version renders in a
            staging directory pass the recording's directory name so the
            title, and therefore the bytes, do not depend on the staging name.
    """
    events = project_annotations(events)
    stats = stats or {}
    sections = _split_sections(summary_md_text)

    folded = {
        heading.casefold().rstrip(":").strip(): text
        for heading, text in sections.items()
    }
    summary_block = folded.get("summary", "")
    key_points_block = folded.get("key points", "")
    action_block = folded.get("action items", "")

    subject = _extract_subject(events, fallback=subject_fallback or session_dir.name)
    participants = _extract_participants(events)
    start_iso, elapsed = _extract_session_window(events)
    minutes = _bucket_events_by_minute(events)
    action_items = _extract_action_items(action_block)
    sidebar_items, source_idx_to_sidebar = _build_task_correspondence(
        events, action_items
    )

    # Header rendering
    start_display = ""
    end_display = ""
    if start_iso:
        try:
            start_dt = datetime.fromisoformat(start_iso)
            start_display = start_dt.strftime("%a %b %-d, %Y · %-I:%M %p")
            if elapsed:
                end_dt = start_dt.fromtimestamp(start_dt.timestamp() + elapsed)
                end_display = end_dt.strftime("%-I:%M %p")
        except ValueError:
            start_display = start_iso

    # In print mode, render chips as plain spans (no click-to-filter).
    if print_mode:
        chips = (
            "".join(
                f'<span class="chip">{html.escape(name)}</span>'
                for name in participants
            )
            or '<span class="meta">No participants tagged</span>'
        )
    else:
        chips = (
            "".join(
                f'<button type="button" class="chip" data-speaker="{html.escape(name, quote=True)}">'
                f"{html.escape(name)}</button>"
                for name in participants
            )
            or '<span class="meta">No participants tagged</span>'
        )

    stats_rows: list[tuple[str, str]] = []
    if stats.get("model"):
        stats_rows.append(("Model", str(stats["model"])))
    if stats.get("backend_info"):
        stats_rows.append(("Backend", str(stats["backend_info"])))
    if stats.get("transcript_words") is not None:
        stats_rows.append(("Transcript", f"{stats['transcript_words']:,} words"))
    if stats.get("summary_words") is not None:
        stats_rows.append(("Summary", f"{stats['summary_words']:,} words"))
    if stats.get("total_tokens"):
        stats_rows.append(("Tokens", f"{stats['total_tokens']:,}"))
    if stats.get("summarize_seconds"):
        stats_rows.append(("Generation", f"{stats['summarize_seconds']:.1f}s"))
    if stats.get("n_segments") and stats["n_segments"] > 1:
        stats_rows.append(("Segments", str(stats["n_segments"])))
    stats_rows.append(("Session", _format_duration_long(elapsed)))
    stats_rows.append(("Started", start_display or "unknown"))
    if end_display:
        stats_rows.append(("Ended", end_display))

    stats_html = "\n".join(
        f"<dt>{html.escape(k)}</dt><dd>{html.escape(v)}</dd>" for k, v in stats_rows
    )

    timeline_blocks = _assemble_timeline_blocks(minutes, sidebar_items)

    def render_callout(block: dict) -> str | None:
        """Render a non-minute block (task, flag, outcomes); None for minutes."""
        kind = block["kind"]
        if kind == "task":
            return _render_task_callout(block, source_idx_to_sidebar)
        if kind == "task_flag":
            return _render_task_flag_callout(block, events)
        if kind == "outcomes_header":
            return _render_outcomes_header()
        if kind == "outcome":
            return _render_outcome_callout(block)
        return None

    if print_mode:
        # Digest variant: NO minute-by-minute transcript. Only the flagged
        # moments (explicit TASK callouts + ⚑ moment-flags, chronological)
        # and the closing "Outcomes from this call" block survive.
        flagged_parts: list[str] = []
        outcome_parts: list[str] = []
        for block in timeline_blocks:
            rendered = render_callout(block)
            if rendered is None:
                continue
            if block["kind"] in ("task", "task_flag"):
                flagged_parts.append(rendered)
            else:
                outcome_parts.append(rendered)
        flagged_html = "\n".join(flagged_parts)
        outcomes_html = "\n".join(outcome_parts)
        minutes_html = ""  # unused in the print template
    else:
        flagged_html = ""
        outcomes_html = ""
        if timeline_blocks:
            rendered_blocks: list[str] = []
            for block in timeline_blocks:
                if block["kind"] == "minute":
                    rendered_blocks.append(_render_minute(block))
                else:
                    rendered = render_callout(block)
                    if rendered is not None:
                        rendered_blocks.append(rendered)
            minutes_html = "\n".join(rendered_blocks)
        else:
            minutes_html = '<p class="meta">No transcript events.</p>'

    summary_html = (
        _render_paragraphs(summary_block) or '<p class="meta">No summary.</p>'
    )
    key_points_html = (
        _render_bullets(key_points_block) or '<p class="meta">No key points.</p>'
    )
    tasks_html = _render_tasks(sidebar_items)

    generated_at = ""
    if start_iso:
        generated_at = (
            f"Source: <code>{html.escape(session_dir.name)}/summary.md</code>"
        )

    # Build the CSS block and JS payload for this render mode.
    css_block = _CSS + ("\n" + _CSS_PRINT if print_mode else "")
    # In print mode, omit all interactive JS so the document is inert.
    js_block = "" if print_mode else f"<script>{_REPORT_JS}</script>"

    # In print mode, the tasks sidebar is placed after key points (before the
    # minute timeline) so it reads naturally in a single-column flow. The Tasks
    # section already carries its own heading, so it sits logically there.
    # In normal mode the grid layout controls placement, so the order in the
    # HTML source doesn't matter for screen rendering.
    if print_mode:
        tasks_section = f"""
<div class="tasks-frame">
  <section class="tasks">
    <h2>Tasks &amp; TODOs</h2>
    {tasks_html}
  </section>
</div>"""
        grid_tasks_section = ""
    else:
        tasks_section = ""
        grid_tasks_section = f"""
<div class="tasks-frame">
  <section class="tasks">
    <h2>Tasks &amp; TODOs</h2>
    {tasks_html}
  </section>
</div>"""

    # Timeline area. Print mode: compact "Flagged moments" digest section
    # (omitted cleanly when the session has no TASK callouts/flags) plus the
    # "Outcomes from this call" block. Normal mode: full minute-by-minute
    # timeline with the Expand-all toggle.
    if print_mode:
        timeline_parts: list[str] = []
        if flagged_html:
            timeline_parts.append(
                '<section class="minutes flagged">\n'
                "  <h2>Flagged moments</h2>\n"
                f"  {flagged_html}\n"
                "</section>"
            )
        if outcomes_html:
            timeline_parts.append(
                f'<section class="minutes outcomes">\n  {outcomes_html}\n</section>'
            )
        timeline_section = "\n".join(timeline_parts)
    else:
        minutes_header = (
            '<div class="section-head">'
            "<h2>Minute by minute</h2>"
            '<button type="button" class="toggle-all" data-toggle-minutes>Expand all</button>'
            "</div>"
        )
        timeline_section = (
            '<section class="minutes">\n'
            f"  {minutes_header}\n"
            f"  {minutes_html}\n"
            "</section>"
        )

    # Header participants hint: omit "click to filter" in print mode.
    if print_mode:
        participants_heading = "<h3>Participants</h3>"
    else:
        participants_heading = (
            '<h3>Participants <span class="filter-hint">'
            "— click to filter the transcript</span></h3>"
        )

    document = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(subject)} — Scarecrow session report</title>
<style>{css_block}</style>
</head>
<body>
<main class="page">

<header class="session-header">
  <h1>{html.escape(subject)}</h1>
  <p class="meta">{html.escape(start_display)}{f" — {html.escape(end_display)}" if end_display else ""} · {html.escape(_format_duration_long(elapsed))}</p>
  {participants_heading}
  <div class="chips">{chips}{"" if print_mode else '<button type="button" class="chip chip-clear" data-clear>Clear</button>'}</div>
</header>

<section class="summary">
  <h2>Summary of events</h2>
  {summary_html}
  <h3>Key points</h3>
  {key_points_html}
</section>
{tasks_section}
{timeline_section}
{grid_tasks_section}
<section class="data">
  <h2>Data</h2>
  <dl class="stats">
    {stats_html}
  </dl>
</section>

<footer>
  Generated by Scarecrow. {generated_at}
</footer>

</main>
{js_block}
</body>
</html>
"""

    out_path = session_dir / output_name
    out_path.write_text(document, encoding="utf-8")
    log.info("HTML report written to %s", out_path)
    return out_path

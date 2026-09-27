"""
Print-mode rendering: no interactive JS/details, flagged-moments section, page-break and
print-color-adjust CSS, and empty-transcript zero-content behavior.
"""

from __future__ import annotations

from pathlib import Path

from scarecrow.html_report import (
    render_session_report,
)
from tests._html_report_support import _SAMPLE_EVENTS, _SAMPLE_SUMMARY

# ---------------------------------------------------------------------------
# Print-mode tests (Task 5)
# ---------------------------------------------------------------------------


def test_print_mode_contains_no_details(tmp_path: Path) -> None:
    """The digest print mode must NOT contain any minute <details> sections —
    the full minute-by-minute timeline is replaced by Flagged moments."""
    out = render_session_report(
        tmp_path,
        summary_md_text=_SAMPLE_SUMMARY,
        events=_SAMPLE_EVENTS,
        stats={"model": "x"},
        output_name="summary.print.html",
        print_mode=True,
    )
    text = out.read_text(encoding="utf-8")
    assert "<details" not in text
    # No minute timeline heading in the body (the phrase also appears in a
    # CSS comment, so assert on the markup form).
    assert "<h2>Minute by minute</h2>" not in text


def test_print_mode_flagged_moments_section_with_callouts(tmp_path: Path) -> None:
    """The digest must render a Flagged moments section containing the
    explicit [TASK] amber callouts and zero-content ⚑ flag callouts, each
    with timestamp + preview text, in chronological order."""
    summary_md = (
        "## Summary\nbody\n\n## Key Points\n- one\n\n"
        "## Action Items\n- [ ] Send recap email\n"
    )
    events = [
        {"type": "session_start", "timestamp": "2026-06-08T13:00:00"},
        {"type": "transcript", "elapsed": 10, "text": "We should fix the deploy."},
        {"type": "note", "tag": "TASK", "elapsed": 30, "text": ""},  # ⚑ flag
        {"type": "note", "tag": "TASK", "elapsed": 70, "text": "Send recap email"},
    ]
    out = render_session_report(
        tmp_path,
        summary_md_text=summary_md,
        events=events,
        stats={"model": "x"},
        output_name="summary.print.html",
        print_mode=True,
    )
    text = out.read_text(encoding="utf-8")
    assert "<h2>Flagged moments</h2>" in text
    # Explicit amber callout with its text and timestamp
    assert '<div class="task-callout"' in text
    assert "Send recap email" in text
    assert ">1:10<" in text  # 70s timestamp
    # ⚑ flag callout with preceding-transcript preview and timestamp
    assert 'class="task-flag-callout"' in text
    assert "We should fix the deploy." in text
    assert ">0:30<" in text  # 30s timestamp
    # Chronological: flag (0:30) before explicit task (1:10)
    assert text.index('class="task-flag-callout"') < text.index(
        '<div class="task-callout"'
    )


def test_print_mode_flagged_moments_omitted_when_none(tmp_path: Path) -> None:
    """A session without TASK callouts/flags must omit Flagged moments cleanly."""
    summary_md = (
        "## Summary\nbody\n\n## Key Points\n- one\n\n## Action Items\n- [ ] Thing\n"
    )
    events = [
        {"type": "session_start", "timestamp": "2026-06-08T13:00:00"},
        {"type": "transcript", "elapsed": 10, "text": "Plain talk, nothing flagged."},
    ]
    out = render_session_report(
        tmp_path,
        summary_md_text=summary_md,
        events=events,
        stats={"model": "x"},
        output_name="summary.print.html",
        print_mode=True,
    )
    text = out.read_text(encoding="utf-8")
    # The phrase also appears in a CSS comment; assert on the markup forms.
    assert "<h2>Flagged moments</h2>" not in text
    assert 'class="minutes flagged"' not in text
    # The unanchored action item still gets its Outcomes block
    assert "Outcomes from this call" in text


def test_print_mode_full_transcript_absent(tmp_path: Path) -> None:
    """The digest must NOT contain the full transcript text — only callout
    previews. _SAMPLE_EVENTS' TASK notes are explicit (no ⚑ flags), so no
    transcript line should leak into the print output at all."""
    out = render_session_report(
        tmp_path,
        summary_md_text=_SAMPLE_SUMMARY,
        events=_SAMPLE_EVENTS,
        stats={"model": "x"},
        output_name="summary.print.html",
        print_mode=True,
    )
    text = out.read_text(encoding="utf-8")
    assert "I need help with my Widget Pro." not in text
    assert "Thanks for the help." not in text
    assert "Let me look that up" not in text
    # Explicit TASK callouts still present (they're flagged moments)
    assert "Order replacement part" in text


def test_print_mode_no_expand_all_toggle(tmp_path: Path) -> None:
    """In print_mode, the Expand/Collapse-all toggle must be absent."""
    out = render_session_report(
        tmp_path,
        summary_md_text=_SAMPLE_SUMMARY,
        events=_SAMPLE_EVENTS,
        stats={"model": "x"},
        output_name="summary.print.html",
        print_mode=True,
    )
    text = out.read_text(encoding="utf-8")
    assert "data-toggle-minutes" not in text
    assert ">Expand all<" not in text


def test_print_mode_sidebar_not_sticky(tmp_path: Path) -> None:
    """In print_mode, the print CSS linearises the sidebar (position: static)."""
    out = render_session_report(
        tmp_path,
        summary_md_text=_SAMPLE_SUMMARY,
        events=_SAMPLE_EVENTS,
        stats={"model": "x"},
        output_name="summary.print.html",
        print_mode=True,
    )
    text = out.read_text(encoding="utf-8")
    # The print CSS block overrides position to static for .tasks
    assert "position: static" in text
    # The regular sticky rule must still be present (inherited from _CSS),
    # but the print override appears after it.
    assert "position: sticky" in text
    sticky_pos = text.index("position: sticky")
    static_pos = text.index("position: static")
    assert static_pos > sticky_pos, (
        "print override (static) must appear after the base sticky rule"
    )


def test_print_mode_has_print_color_adjust(tmp_path: Path) -> None:
    """In print_mode, the CSS must contain print-color-adjust: exact."""
    out = render_session_report(
        tmp_path,
        summary_md_text=_SAMPLE_SUMMARY,
        events=_SAMPLE_EVENTS,
        stats={"model": "x"},
        output_name="summary.print.html",
        print_mode=True,
    )
    text = out.read_text(encoding="utf-8")
    assert "print-color-adjust: exact" in text
    assert "-webkit-print-color-adjust: exact" in text


def test_print_mode_dark_background_preserved(tmp_path: Path) -> None:
    """In print_mode, the dark theme background variable must be present."""
    out = render_session_report(
        tmp_path,
        summary_md_text=_SAMPLE_SUMMARY,
        events=_SAMPLE_EVENTS,
        stats={"model": "x"},
        output_name="summary.print.html",
        print_mode=True,
    )
    text = out.read_text(encoding="utf-8")
    assert "--bg: #0f1419" in text


def test_print_mode_chips_are_plain_spans(tmp_path: Path) -> None:
    """In print_mode, participant chips must be plain <span> elements, not buttons."""
    out = render_session_report(
        tmp_path,
        summary_md_text=_SAMPLE_SUMMARY,
        events=_SAMPLE_EVENTS,
        stats={"model": "x"},
        output_name="summary.print.html",
        print_mode=True,
    )
    text = out.read_text(encoding="utf-8")
    # No <button data-speaker="..."> chip in print mode (chips section uses spans).
    # Note: "button" may appear in CSS comments; "data-speaker" may appear on
    # transcript line div attributes — check that they don't co-occur in a button tag.
    import re

    chip_buttons = re.findall(r"<button[^>]*data-speaker[^>]*>", text)
    assert chip_buttons == [], (
        f"Found chip <button data-speaker> in print mode: {chip_buttons}"
    )
    # Plain span chips must be present for participants
    assert '<span class="chip">Alice</span>' in text


def test_print_mode_no_js(tmp_path: Path) -> None:
    """In print_mode, no interactive JS payload should be present."""
    out = render_session_report(
        tmp_path,
        summary_md_text=_SAMPLE_SUMMARY,
        events=_SAMPLE_EVENTS,
        stats={"model": "x"},
        output_name="summary.print.html",
        print_mode=True,
    )
    text = out.read_text(encoding="utf-8")
    assert "<script>" not in text
    assert "active === c.dataset.speaker" not in text


def test_non_print_output_unchanged(tmp_path: Path) -> None:
    """Non-print-mode output must work whether print_mode is omitted or False;
    existing test assertions on interactive features must continue to pass."""
    import re

    dir_default = tmp_path / "default"
    dir_default.mkdir()
    dir_false = tmp_path / "false"
    dir_false.mkdir()

    out_default = render_session_report(
        dir_default,
        summary_md_text=_SAMPLE_SUMMARY,
        events=_SAMPLE_EVENTS,
        stats={"model": "x"},
    )
    out_false = render_session_report(
        dir_false,
        summary_md_text=_SAMPLE_SUMMARY,
        events=_SAMPLE_EVENTS,
        stats={"model": "x"},
        print_mode=False,
    )

    # Both files must contain interactive JS
    for out in (out_default, out_false):
        text = out.read_text(encoding="utf-8")
        assert "data-toggle-minutes" in text
        assert "active === c.dataset.speaker" in text
        assert 'data-speaker="Alice"' in text
        assert "<script>" in text
        # Minute details must NOT have open attribute in normal mode
        details_tags = re.findall(r'<details class="minute"[^>]*>', text)
        for tag in details_tags:
            assert " open" not in tag, f"Unexpected 'open' on non-print tag: {tag}"


def test_print_mode_has_page_break_css(tmp_path: Path) -> None:
    """In print_mode, break-inside: avoid must appear for callouts/minutes."""
    out = render_session_report(
        tmp_path,
        summary_md_text=_SAMPLE_SUMMARY,
        events=_SAMPLE_EVENTS,
        stats={"model": "x"},
        output_name="summary.print.html",
        print_mode=True,
    )
    text = out.read_text(encoding="utf-8")
    assert "break-inside: avoid" in text
    assert "@page" in text


def test_print_mode_empty_task_and_context_with_ids_appear(tmp_path: Path) -> None:
    """Empty-text TASK and CONTEXT notes with an id must survive projection
    and appear in render_session_report(print_mode=True) and print_mode=False."""
    summary_md = (
        "## Summary\nbody\n\n## Key Points\n- one\n\n"
        "## Action Items\n- [ ] Send recap email\n"
    )
    events = [
        {"type": "session_start", "timestamp": "2026-06-08T13:00:00"},
        {"type": "transcript", "elapsed": 10, "text": "We should fix the deploy."},
        {
            "type": "note",
            "tag": "TASK",
            "elapsed": 30,
            "text": "",
            "annotation_id": "task-empty-1",
        },
        {
            "type": "note",
            "tag": "CONTEXT",
            "elapsed": 45,
            "text": "",
            "annotation_id": "ctx-empty-1",
        },
        {
            "type": "note",
            "tag": "NOTE",
            "elapsed": 50,
            "text": "",
            "annotation_id": "note-empty-1",
        },
        {
            "type": "note",
            "tag": "TASK",
            "elapsed": 70,
            "text": "Send recap email",
            "annotation_id": "task-explicit-2",
        },
        {
            "type": "annotation_update",
            "annotation_id": "task-explicit-2",
            "operation_id": "up-empty-1",
            "text": "",
        },
    ]
    dir_print = tmp_path / "print"
    dir_print.mkdir()
    out_print = render_session_report(
        dir_print,
        summary_md_text=summary_md,
        events=events,
        stats={"model": "x"},
        output_name="summary.print.html",
        print_mode=True,
    )
    text_print = out_print.read_text(encoding="utf-8")

    # In print_mode, Flagged moments section renders the zero-content TASK flag callout
    assert "<h2>Flagged moments</h2>" in text_print
    assert '<div class="task-flag-callout"' in text_print
    assert "We should fix the deploy." in text_print
    assert ">0:30<" in text_print

    # Explicit task callout is present with original text (empty update rejected)
    assert '<div class="task-callout"' in text_print
    assert "Send recap email" in text_print
    assert ">1:10<" in text_print

    # Empty NOTE was rejected by projection and does not appear
    assert "note-empty-1" not in text_print

    # In non-print mode, minute items include empty CONTEXT note line
    dir_normal = tmp_path / "normal"
    dir_normal.mkdir()
    out_normal = render_session_report(
        dir_normal,
        summary_md_text=summary_md,
        events=events,
        stats={"model": "x"},
        print_mode=False,
    )
    text_normal = out_normal.read_text(encoding="utf-8")
    assert 'class="line context"' in text_normal
    assert "[CONTEXT]" in text_normal

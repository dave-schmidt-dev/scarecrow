"""
Zero-content TASK/CONTEXT markers, flagged-moment callouts, and multiword speaker-name
rendering.
"""

from __future__ import annotations

from pathlib import Path

from scarecrow.html_report import (
    render_session_report,
)

# ---------------------------------------------------------------------------
# Zero-content TASK flag callout tests (Task 3)
# ---------------------------------------------------------------------------


def test_bucket_events_passes_zero_content_task_through() -> None:
    """Zero-content TASK notes must appear in minute buckets (as marker flags)."""
    from scarecrow.html_report import _bucket_events_by_minute

    events = [
        {"type": "transcript", "elapsed": 10, "text": "Some speech"},
        {"type": "note", "tag": "TASK", "elapsed": 30, "text": ""},
    ]
    minutes = _bucket_events_by_minute(events)
    items = [item for bucket in minutes for item in bucket["items"]]
    flag_items = [
        it for it in items if it.get("kind") == "note" and it.get("tag") == "TASK"
    ]
    assert len(flag_items) == 1
    assert flag_items[0]["text"] == ""


def test_flatten_minute_blocks_zero_content_task_becomes_task_flag() -> None:
    """Zero-content TASK notes must become task_flag blocks, not task blocks."""
    from scarecrow.html_report import _bucket_events_by_minute, _flatten_minute_blocks

    events = [
        {"type": "transcript", "elapsed": 10, "text": "hello"},
        {"type": "note", "tag": "TASK", "elapsed": 30, "text": ""},  # flag
        {"type": "note", "tag": "TASK", "elapsed": 45, "text": "Buy milk"},  # explicit
    ]
    minutes = _bucket_events_by_minute(events)
    blocks = _flatten_minute_blocks(minutes)
    kinds = [b["kind"] for b in blocks]
    assert "task_flag" in kinds
    assert "task" in kinds
    # Flag and explicit should be separate blocks
    assert kinds.count("task_flag") == 1
    assert kinds.count("task") == 1


def test_render_flag_callout_has_distinct_css_class(tmp_path: Path) -> None:
    """A zero-content TASK note must render as task-flag-callout, not task-callout."""
    summary_md = "## Summary\nbody\n\n## Key Points\n- one\n\n## Action Items\n"
    events = [
        {"type": "session_start", "timestamp": "2026-06-08T13:00:00"},
        {"type": "transcript", "elapsed": 10, "text": "We need to fix the pipeline."},
        {"type": "note", "tag": "TASK", "elapsed": 30, "text": ""},
    ]
    out = render_session_report(
        tmp_path, summary_md_text=summary_md, events=events, stats={"model": "x"}
    )
    text = out.read_text(encoding="utf-8")
    assert 'class="task-flag-callout"' in text
    # Must NOT be mistakenly rendered as the amber callout
    assert '<div class="task-callout"' not in text


def test_render_flag_callout_uses_preceding_transcript_as_preview(
    tmp_path: Path,
) -> None:
    """The flag callout must use the preceding transcript line as preview text."""
    summary_md = "## Summary\nbody\n\n## Key Points\n- one\n\n## Action Items\n"
    events = [
        {"type": "session_start", "timestamp": "2026-06-08T13:00:00"},
        {"type": "transcript", "elapsed": 10, "text": "We need to fix the pipeline."},
        {"type": "note", "tag": "TASK", "elapsed": 30, "text": ""},
    ]
    out = render_session_report(
        tmp_path, summary_md_text=summary_md, events=events, stats={"model": "x"}
    )
    text = out.read_text(encoding="utf-8")
    # The preceding transcript text should appear inside the flag callout
    assert "We need to fix the pipeline." in text


def test_render_flag_callout_does_not_appear_in_sidebar(tmp_path: Path) -> None:
    """Zero-content TASK notes must NOT add an entry to the Tasks sidebar."""
    summary_md = "## Summary\nbody\n\n## Key Points\n- one\n\n## Action Items\n"
    events = [
        {"type": "session_start", "timestamp": "2026-06-08T13:00:00"},
        {"type": "transcript", "elapsed": 10, "text": "hello"},
        {"type": "note", "tag": "TASK", "elapsed": 30, "text": ""},
    ]
    out = render_session_report(
        tmp_path, summary_md_text=summary_md, events=events, stats={"model": "x"}
    )
    text = out.read_text(encoding="utf-8")
    assert "No action items." in text  # sidebar empty
    assert 'class="tasklist"' not in text


def test_render_explicit_task_still_amber_callout(tmp_path: Path) -> None:
    """Explicit TASK notes with text must still render as the amber task-callout."""
    summary_md = (
        "## Summary\nbody\n\n## Key Points\n- one\n\n"
        "## Action Items\n- [ ] Fix the pipeline\n"
    )
    events = [
        {"type": "session_start", "timestamp": "2026-06-08T13:00:00"},
        {"type": "transcript", "elapsed": 10, "text": "hello"},
        {"type": "note", "tag": "TASK", "elapsed": 30, "text": "Fix the pipeline"},
    ]
    out = render_session_report(
        tmp_path, summary_md_text=summary_md, events=events, stats={"model": "x"}
    )
    text = out.read_text(encoding="utf-8")
    assert '<div class="task-callout"' in text
    assert 'class="task-flag-callout"' not in text


def test_leftover_task_notes_excludes_zero_content() -> None:
    """_leftover_task_notes must not surface zero-content TASK notes as leftovers."""
    from scarecrow.html_report import _leftover_task_notes

    events = [
        {"type": "note", "tag": "TASK", "elapsed": 30, "text": ""},  # flag — skip
        {"type": "note", "tag": "TASK", "elapsed": 60, "text": "Real task"},  # keep
    ]
    leftover = _leftover_task_notes(events, known=[])
    assert leftover == ["Real task"]


def test_build_task_correspondence_excludes_zero_content() -> None:
    """_build_task_correspondence must ignore zero-content TASK notes."""
    from scarecrow.html_report import _build_task_correspondence

    events = [
        {"type": "note", "tag": "TASK", "elapsed": 10, "text": ""},
        {"type": "note", "tag": "TASK", "elapsed": 20, "text": "Real task"},
    ]
    sidebar, _src_map = _build_task_correspondence(events, [(False, "Real task")])
    # Only 1 sidebar entry (the real one), not 2
    assert len(sidebar) == 1
    assert sidebar[0]["text"] == "Real task"


def test_render_minute_data_speakers_roundtrips_multiword_names() -> None:
    """The ``data-speakers`` attribute must survive multi-word speaker names.

    Regression test: the attribute used to be built with ``" ".join(names)``
    and read back client-side with a whitespace split, which silently
    shredded any name containing a space (e.g. "Dr. Smith") into bogus
    single-word speakers. It must now round-trip via JSON.
    """
    import html as html_mod
    import json
    import re

    from scarecrow.html_report import _render_minute

    minute = {
        "minute": 0,
        "items": [
            {
                "kind": "transcript",
                "elapsed": 5,
                "speaker": "Dr. Smith",
                "text": "Hello there.",
            },
            {
                "kind": "transcript",
                "elapsed": 10,
                "speaker": "Jane Doe",
                "text": "Hi Dr. Smith.",
            },
        ],
    }
    rendered = _render_minute(minute)
    match = re.search(r'data-speakers="([^"]*)"', rendered)
    assert match is not None, f"No data-speakers attribute found in: {rendered}"
    decoded = json.loads(html_mod.unescape(match.group(1)))
    assert decoded == sorted(["Dr. Smith", "Jane Doe"])

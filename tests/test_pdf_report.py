"""Tests for pdf_report — Chrome-based PDF generation."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from scarecrow.pdf_report import find_chrome, render_pdf

# ---------------------------------------------------------------------------
# find_chrome
# ---------------------------------------------------------------------------


def test_find_chrome_returns_config_override_when_file_exists(tmp_path: Path) -> None:
    """find_chrome must return the override path when the file exists."""
    fake_chrome = tmp_path / "chrome"
    fake_chrome.write_text("#!/bin/sh\n", encoding="utf-8")
    result = find_chrome(config_override=str(fake_chrome))
    assert result == str(fake_chrome)


def test_find_chrome_ignores_missing_override_and_falls_back(tmp_path: Path) -> None:
    """find_chrome must warn and fall back to known-path discovery on a
    missing override."""
    missing = str(tmp_path / "no_such_chrome")
    # With no known paths present either, result should be None.
    with patch("scarecrow.pdf_report._KNOWN_PATHS", []):
        result = find_chrome(config_override=missing)
    assert result is None


def test_find_chrome_returns_none_when_nothing_found() -> None:
    """find_chrome must return None if neither override nor known paths exist."""
    with patch("scarecrow.pdf_report._KNOWN_PATHS", ["/nonexistent/chrome"]):
        result = find_chrome()
    assert result is None


def test_find_chrome_discovers_first_existing_known_path(tmp_path: Path) -> None:
    """find_chrome must return the first known-path binary that exists on disk."""
    chrome_a = tmp_path / "chrome_a"
    chrome_a.write_text("#!/bin/sh\n", encoding="utf-8")
    chrome_b = tmp_path / "chrome_b"
    chrome_b.write_text("#!/bin/sh\n", encoding="utf-8")
    with patch(
        "scarecrow.pdf_report._KNOWN_PATHS",
        ["/nonexistent/first", str(chrome_a), str(chrome_b)],
    ):
        result = find_chrome()
    assert result == str(chrome_a)


# ---------------------------------------------------------------------------
# render_pdf — graceful failure cases (no Chrome required)
# ---------------------------------------------------------------------------


def test_render_pdf_returns_false_for_missing_binary(tmp_path: Path) -> None:
    """render_pdf must return False (not raise) when the Chrome binary is absent."""
    html = tmp_path / "test.html"
    html.write_text("<html><body>hi</body></html>", encoding="utf-8")
    pdf = tmp_path / "out.pdf"
    result = render_pdf(html, pdf, chrome_path="/nonexistent/chrome/binary")
    assert result is False
    assert not pdf.exists()


def test_render_pdf_returns_false_for_missing_html(tmp_path: Path) -> None:
    """render_pdf must return False when the source HTML file does not exist."""
    # Use a real chrome path if available, otherwise the missing-HTML guard fires first.
    html = tmp_path / "nonexistent.html"
    pdf = tmp_path / "out.pdf"
    result = render_pdf(html, pdf, chrome_path="/nonexistent/chrome/binary")
    assert result is False


def test_render_pdf_returns_false_when_no_chrome_found(tmp_path: Path) -> None:
    """render_pdf returns False gracefully when find_chrome returns None."""
    html = tmp_path / "test.html"
    html.write_text("<html><body>hi</body></html>", encoding="utf-8")
    pdf = tmp_path / "out.pdf"
    # Patch config to have no chrome path and no known paths.
    with (
        patch("scarecrow.pdf_report._KNOWN_PATHS", []),
        patch("scarecrow.pdf_report.find_chrome", return_value=None),
    ):
        result = render_pdf(html, pdf)
    assert result is False


# ---------------------------------------------------------------------------
# render_pdf — real Chrome render test (skips when Chrome absent)
# ---------------------------------------------------------------------------

_CHROME_PATH = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
_CHROME_AVAILABLE = Path(_CHROME_PATH).is_file()


@pytest.mark.skipif(
    not _CHROME_AVAILABLE,
    reason="Google Chrome not installed at expected path — skipping real PDF render",
)
def test_render_pdf_produces_valid_pdf_file(tmp_path: Path) -> None:
    """Real Chrome render: generates a PDF that starts with %PDF."""
    html = tmp_path / "test.html"
    html.write_text(
        "<!doctype html><html><head>"
        "<style>body{background:#0f1419;color:#f0f3f7;}</style>"
        "</head><body><h1>Scarecrow PDF test</h1>"
        "<p>Dark theme test paragraph.</p></body></html>",
        encoding="utf-8",
    )
    pdf = tmp_path / "out.pdf"
    result = render_pdf(html, pdf, chrome_path=_CHROME_PATH, timeout=60.0)
    assert result is True, "render_pdf returned False — check Chrome output"
    assert pdf.exists(), "PDF file was not created"
    assert pdf.stat().st_size > 0, "PDF file is empty"
    magic = pdf.read_bytes()[:4]
    assert magic == b"%PDF", f"File does not start with %PDF; got {magic!r}"


# ---------------------------------------------------------------------------
# Staleness regression (Task 5 bug fix)
# ---------------------------------------------------------------------------


def test_task_review_rewrite_updates_html(tmp_path: Path) -> None:
    """After a simulated task-review rewrite, summary.html must reflect the
    reviewed Action Items — regression test for the pre-Task-5 staleness bug
    where rewrite_summary_action_items updated summary.md without re-rendering
    the HTML.

    | files: scarecrow/task_review.py, scarecrow/summarizer.py, scarecrow/app.py
    """
    import json

    from scarecrow.html_report import render_session_report
    from scarecrow.task_review import rewrite_summary_action_items

    # Write a transcript (no TASK note matching the action item: the
    # generated action item below exists ONLY in summary.md, so its absence
    # from the re-rendered HTML genuinely proves the Action Items refresh —
    # TASK note events would legitimately persist in the timeline rail).
    transcript = tmp_path / "transcript.jsonl"
    events = [
        {
            "type": "session_start",
            "timestamp": "2026-06-09T10:00:00",
            "schema_version": 1,
        },
        {
            "type": "transcript",
            "elapsed": 10,
            "speaker": "Dave",
            "text": "Let us discuss.",
        },
    ]
    transcript.write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )

    # Write the initial summary.md with a model-generated action item.
    summary = tmp_path / "summary.md"
    summary.write_text(
        "## Summary\nMeeting notes.\n\n"
        "## Key Points\n- One point.\n\n"
        "## Action Items\n- [ ] Stale generated action item\n\n"
        "---\n*Generated by Scarecrow · model: test · 10 words*\n",
        encoding="utf-8",
    )

    # Render initial summary.html (simulates what summarize_session does).
    render_session_report(
        tmp_path,
        summary_md_text=summary.read_text(encoding="utf-8"),
        events=events,
        stats={"model": "test"},
    )
    initial_html = (tmp_path / "summary.html").read_text(encoding="utf-8")
    assert "Stale generated action item" in initial_html

    # Simulate task review rewrite (the bug: HTML was not re-rendered after this).
    rewrite_summary_action_items(summary, ["Reviewed and corrected task"])
    rewritten_md = summary.read_text(encoding="utf-8")
    assert "Reviewed and corrected task" in rewritten_md
    assert "Stale generated action item" not in rewritten_md

    # THE FIX: re-render HTML from the updated summary.md (this is what
    # render_html_and_pdf_from_disk does in app.py's phase-2 shutdown).
    render_session_report(
        tmp_path,
        summary_md_text=rewritten_md,
        events=events,
        stats={"model": "test"},
    )
    updated_html = (tmp_path / "summary.html").read_text(encoding="utf-8")

    # The updated HTML must contain the reviewed task, not the stale one.
    assert "Reviewed and corrected task" in updated_html, (
        "summary.html does not show the reviewed task after re-render"
    )
    assert "Stale generated action item" not in updated_html, (
        "summary.html still contains the pre-review action item — staleness bug"
    )


def test_render_html_and_pdf_from_disk_rerenders_html(tmp_path: Path) -> None:
    """render_html_and_pdf_from_disk must re-render summary.html from the
    on-disk summary.md (the shared re-render helper used by app.py phase-2
    shutdown and scripts/resummarize.py). PDF generation is disabled here so
    the test does not depend on Chrome."""
    import json

    from scarecrow.summarizer import render_html_and_pdf_from_disk

    events = [
        {
            "type": "session_start",
            "timestamp": "2026-06-09T10:00:00",
            "schema_version": 1,
        },
        {"type": "transcript", "elapsed": 10, "speaker": "Dave", "text": "Hello."},
    ]
    (tmp_path / "transcript.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
    )
    (tmp_path / "summary.md").write_text(
        "## Summary\nBody text here.\n\n"
        "## Key Points\n- A point.\n\n"
        "## Action Items\n- [ ] Reviewed task from disk\n",
        encoding="utf-8",
    )

    with patch("scarecrow.config.PDF_REPORT_ENABLED", False):
        ok = render_html_and_pdf_from_disk(tmp_path, obsidian_dir=None)

    assert ok is True
    html_path = tmp_path / "summary.html"
    assert html_path.exists(), "summary.html was not re-rendered from disk"
    text = html_path.read_text(encoding="utf-8")
    assert "Reviewed task from disk" in text
    # The transient print HTML must not linger.
    assert not (tmp_path / "summary.print.html").exists()


def test_render_html_and_pdf_from_disk_returns_false_without_summary(
    tmp_path: Path,
) -> None:
    """render_html_and_pdf_from_disk must return False when summary.md is missing."""
    from scarecrow.summarizer import render_html_and_pdf_from_disk

    ok = render_html_and_pdf_from_disk(tmp_path, obsidian_dir=None)
    assert ok is False


def test_parse_footer_stats_recovers_render_stats() -> None:
    """_parse_footer_stats must recover the stats baked into a summary.md
    footer so the disk-driven re-render keeps the Data band populated."""
    from scarecrow.summarizer import _parse_footer_stats

    summary_text = (
        "## Summary\nBody.\n\n"
        "## Action Items\n- [ ] A task\n\n"
        "---\n"
        "*Generated by Scarecrow · model: gemma-4-26b-a4b-it-4bit · "
        "7,408 words transcribed, summarized in 412 words · "
        "11258 tokens used · mlx · 311.4s · "
        "participants: Dave, Mike · session: 52 min*\n"
    )
    stats = _parse_footer_stats(summary_text)
    assert stats["model"] == "gemma-4-26b-a4b-it-4bit"
    assert stats["transcript_words"] == 7408
    assert stats["summary_words"] == 412
    assert stats["total_tokens"] == 11258
    assert stats["backend_info"] == "mlx"
    assert stats["summarize_seconds"] == 311.4


def test_parse_footer_stats_handles_missing_footer() -> None:
    """_parse_footer_stats must return {} for a summary without a footer."""
    from scarecrow.summarizer import _parse_footer_stats

    assert _parse_footer_stats("## Summary\nNo footer here.\n") == {}

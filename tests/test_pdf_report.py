"""Tests for pdf_report — subprocess-isolated WeasyPrint PDF generation."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from scarecrow import pdf_report
from scarecrow.pdf_report import render_pdf

# ---------------------------------------------------------------------------
# render_pdf
# ---------------------------------------------------------------------------


def test_render_pdf_returns_false_for_missing_html(tmp_path: Path) -> None:
    """render_pdf must return False when the source HTML file does not exist."""
    html = tmp_path / "nonexistent.html"
    pdf = tmp_path / "out.pdf"
    result = render_pdf(html, pdf)
    assert result is False


def test_render_pdf_returns_false_when_weasyprint_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """render_pdf returns False when the worker subprocess reports WeasyPrint
    is unavailable. The render now happens in a subprocess (see
    ``test_render_pdf_child_renders_real_pdf`` for the real round-trip), so an
    import failure inside the worker can only be observed at the
    subprocess-invocation boundary — mock ``subprocess.run`` to return the
    same non-zero exit + stderr the worker would produce for an ImportError.
    """
    html = tmp_path / "test.html"
    html.write_text("<html><body>hi</body></html>", encoding="utf-8")
    pdf = tmp_path / "out.pdf"

    def _fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0] if args else kwargs.get("args"),
            returncode=1,
            stdout="",
            stderr="weasyprint unavailable: No module named 'weasyprint'",
        )

    monkeypatch.setattr(pdf_report.subprocess, "run", _fake_run)

    result = render_pdf(html, pdf)
    assert result is False


def test_render_pdf_child_renders_real_pdf(tmp_path: Path) -> None:
    """Real subprocess round trip (no mocking): the only CI signal covering
    the DYLD env pass-through to the worker, base_url resolution for
    relatively-referenced assets, and the ``python -m
    scarecrow._pdf_render_worker`` module invocation path."""
    html = tmp_path / "test.html"
    (tmp_path / "style.css").write_text(
        "body{background:#0f1419;color:#f0f3f7;}", encoding="utf-8"
    )
    html.write_text(
        '<!doctype html><html><head><link rel="stylesheet" href="style.css">'
        "</head><body><h1>Scarecrow PDF test</h1>"
        "<p>Dark theme test paragraph.</p></body></html>",
        encoding="utf-8",
    )
    pdf = tmp_path / "out.pdf"

    result = render_pdf(html, pdf)

    assert result is True, "render_pdf returned False — check WeasyPrint output"
    assert pdf.exists(), "PDF file was not created"
    assert pdf.stat().st_size > 0, "PDF file is empty"
    magic = pdf.read_bytes()[:4]
    assert magic == b"%PDF", f"File does not start with %PDF; got {magic!r}"


def test_render_pdf_timeout_unlinks_and_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker timeout must unlink any stale/partial PDF, log a warning,
    print a user-facing line on the post-exit channel, and return False
    (INV-6: failures are always surfaced, never silently swallowed)."""
    html = tmp_path / "test.html"
    html.write_text("<html><body>hi</body></html>", encoding="utf-8")
    pdf = tmp_path / "out.pdf"
    pdf.write_bytes(b"stale partial pdf bytes")  # simulate a prior partial write

    def _raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(
            cmd="scarecrow._pdf_render_worker", timeout=60.0
        )

    monkeypatch.setattr(pdf_report.subprocess, "run", _raise_timeout)

    result = render_pdf(html, pdf)

    assert result is False
    assert not pdf.exists(), "stale/partial PDF must be unlinked on timeout"
    captured = capsys.readouterr()
    assert "⚠" in captured.out


def test_render_pdf_subprocess_run_oserror_returns_false(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """subprocess.run raising OSError (e.g. the worker binary can't be
    launched) must be caught, not propagated -- render_pdf returns False and
    still surfaces the failure to the user."""
    html = tmp_path / "test.html"
    html.write_text("<html><body>hi</body></html>", encoding="utf-8")
    pdf = tmp_path / "out.pdf"

    def _raise_oserror(*args, **kwargs):
        raise OSError("could not launch worker")

    monkeypatch.setattr(pdf_report.subprocess, "run", _raise_oserror)

    result = render_pdf(html, pdf)

    assert result is False
    captured = capsys.readouterr()
    assert "⚠" in captured.out


def test_render_pdf_mkdir_oserror_returns_false(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Path.mkdir raising OSError (e.g. a permission error creating the
    destination directory) must be caught, not propagated -- render_pdf
    returns False rather than crashing the caller."""
    html = tmp_path / "test.html"
    html.write_text("<html><body>hi</body></html>", encoding="utf-8")
    pdf = tmp_path / "out.pdf"

    def _raise_oserror(*args, **kwargs):
        raise OSError("permission denied")

    monkeypatch.setattr(pdf_report.Path, "mkdir", _raise_oserror)

    result = render_pdf(html, pdf)

    assert result is False
    captured = capsys.readouterr()
    assert "⚠" in captured.out


def test_render_pdf_nonzero_exit_unlinks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A non-zero worker exit must unlink any stale/partial PDF, log a
    warning, print a user-facing line, and return False."""
    html = tmp_path / "test.html"
    html.write_text("<html><body>hi</body></html>", encoding="utf-8")
    pdf = tmp_path / "out.pdf"
    pdf.write_bytes(b"stale partial pdf bytes")

    def _fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0] if args else kwargs.get("args"),
            returncode=1,
            stdout="",
            stderr="PDF render failed: boom",
        )

    monkeypatch.setattr(pdf_report.subprocess, "run", _fake_run)

    result = render_pdf(html, pdf)

    assert result is False
    assert not pdf.exists(), "stale/partial PDF must be unlinked on worker failure"
    captured = capsys.readouterr()
    assert "⚠" in captured.out


def test_render_pdf_produces_valid_pdf_file(tmp_path: Path) -> None:
    """WeasyPrint render: generates a PDF that starts with %PDF."""
    html = tmp_path / "test.html"
    html.write_text(
        "<!doctype html><html><head>"
        "<style>body{background:#0f1419;color:#f0f3f7;}</style>"
        "</head><body><h1>Scarecrow PDF test</h1>"
        "<p>Dark theme test paragraph.</p></body></html>",
        encoding="utf-8",
    )
    pdf = tmp_path / "out.pdf"
    result = render_pdf(html, pdf)
    assert result is True, "render_pdf returned False — check WeasyPrint output"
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
    """Export refreshed HTML/PDF beside the actual derivative, preserving originals."""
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

    (tmp_path / "summary.html").write_text("Original HTML", encoding="utf-8")
    (tmp_path / "summary.pdf").write_bytes(b"Original PDF")
    originals = {
        name: (tmp_path / name).read_bytes()
        for name in ("summary.md", "transcript.jsonl", "summary.html", "summary.pdf")
    }
    with patch("scarecrow.config.PDF_REPORT_ENABLED", True):
        exported = render_html_and_pdf_from_disk(tmp_path, obsidian_dir=None)

    assert isinstance(exported, Path) and exported.is_file()
    assert exported.name == "summary.md"
    assert exported.parent.parent == tmp_path / "legacy_derivatives"
    assert exported.resolve().is_relative_to(
        (tmp_path / "legacy_derivatives").resolve()
    )
    html_path = exported.with_suffix(".html")
    assert html_path.exists(), "summary.html was not re-rendered beside the derivative"
    text = html_path.read_text(encoding="utf-8")
    assert "Reviewed task from disk" in text
    pdf_path = exported.with_suffix(".pdf")
    assert pdf_path.is_file() and pdf_path.read_bytes().startswith(b"%PDF")
    assert not (exported.parent / "summary.print.html").exists()
    assert {name: (tmp_path / name).read_bytes() for name in originals} == originals


def test_render_html_and_pdf_from_disk_returns_false_without_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """render_html_and_pdf_from_disk must return False when summary.md is missing."""
    from scarecrow.summarizer import render_html_and_pdf_from_disk

    def unexpected(*args, **kwargs):
        raise AssertionError("missing input must refuse before allocation or rendering")

    monkeypatch.setattr(
        "scarecrow.legacy_summary.pipeline.derivative_directory", unexpected
    )
    monkeypatch.setattr(
        "scarecrow.legacy_summary.render_html_and_pdf_from_disk", unexpected
    )
    ok = render_html_and_pdf_from_disk(tmp_path, obsidian_dir=None)
    assert ok is False
    assert list(tmp_path.iterdir()) == []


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

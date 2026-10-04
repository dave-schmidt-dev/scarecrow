"""
run_post_session_pipeline step sequencing/gating, and run_summary_task_review's
should_continue_review loop/obsidian-resync fork.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from scarecrow.pipeline import (
    run_post_session_pipeline,
    run_summary_task_review,
)
from scarecrow.summary_review import SummaryReviewOutcome

# ---------------------------------------------------------------------------
# run_post_session_pipeline: sequencing + gating
# ---------------------------------------------------------------------------


def test_pipeline_runs_all_steps_in_order() -> None:
    """compress -> diarize -> speaker_review -> summarize -> review, in order."""
    calls: list[str] = []

    def compress() -> None:
        calls.append("compress")

    def diarize() -> tuple[bool, list[dict], float]:
        calls.append("diarize")
        return True, [{"speaker": "A"}], 1.0

    def speaker_review(events: list[dict]) -> None:
        calls.append("speaker_review")
        assert events == [{"speaker": "A"}]

    def summarize() -> Path:
        calls.append("summarize")
        return Path("/tmp/summary.md")

    def review(result: Path) -> Path:
        calls.append("review")
        return result

    result = run_post_session_pipeline(
        Path("/tmp/session"),
        progress_callback=lambda msg: None,
        compress_fn=compress,
        diarize_fn=diarize,
        speaker_review_hook=speaker_review,
        summarize_fn=summarize,
        review_fn=review,
    )

    assert calls == ["compress", "diarize", "speaker_review", "summarize", "review"]
    assert result.summary_path == Path("/tmp/summary.md")
    assert result.diar_ran is True


def test_pipeline_skips_speaker_review_when_diarization_did_not_run() -> None:
    """speaker_review_hook must not fire when diarize_fn reports diar_ran=False."""
    calls: list[str] = []

    def diarize() -> tuple[bool, list[dict], float]:
        return False, [], 0.5

    def speaker_review(events: list[dict]) -> None:
        calls.append("speaker_review")

    def summarize() -> Path | None:
        calls.append("summarize")
        return None

    run_post_session_pipeline(
        Path("/tmp/session"),
        progress_callback=lambda msg: None,
        diarize_fn=diarize,
        speaker_review_hook=speaker_review,
        summarize_fn=summarize,
    )

    assert calls == ["summarize"]


def test_pipeline_skip_summary_runs_compress_but_nothing_else() -> None:
    """Quick quit: compression still happens, everything else is skipped."""
    calls: list[str] = []
    progress_messages: list[str] = []

    def compress() -> None:
        calls.append("compress")

    def diarize() -> tuple[bool, list[dict], float]:
        calls.append("diarize")
        return True, [], 0.0

    def summarize() -> Path | None:
        calls.append("summarize")
        return Path("/tmp/summary.md")

    result = run_post_session_pipeline(
        Path("/tmp/session"),
        progress_callback=progress_messages.append,
        compress_fn=compress,
        skip_summary=True,
        diarize_fn=diarize,
        summarize_fn=summarize,
    )

    assert calls == ["compress"]
    assert result.skipped is True
    assert progress_messages == ["Summary skipped (quick quit)."]


def test_pipeline_skips_review_when_summarize_returns_none() -> None:
    """review_fn must not fire if summarize_fn produced no result."""
    calls: list[str] = []

    def summarize() -> None:
        return None

    def review(result: Path) -> Path:
        calls.append("review")
        return result

    result = run_post_session_pipeline(
        Path("/tmp/session"),
        progress_callback=lambda msg: None,
        summarize_fn=summarize,
        review_fn=review,
    )

    assert calls == []
    assert result.summary_path is None


# ---------------------------------------------------------------------------
# run_summary_task_review: fork (a) — should_continue_review controls looping
# ---------------------------------------------------------------------------


def test_run_summary_task_review_single_pass_by_default(tmp_path: Path) -> None:
    """should_continue_review=None (live's old behavior) => exactly one pass."""
    summary_path = tmp_path / "summary.md"
    summary_path.write_text("Original body.")

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_version_review",
            side_effect=lambda path, **kw: SummaryReviewOutcome(path, True, False),
        ) as review_mock,
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ) as task_mock,
        patch(
            "scarecrow.summarizer.render_html_and_pdf_from_disk",
            side_effect=lambda root, **kw: kw["summary_path"],
        ) as render_mock,
    ):
        run_summary_task_review(
            tmp_path,
            summary_path,
            legacy=True,
            regenerate_fn=lambda _rounds=None: None,
            obsidian_dir=None,
            progress_callback=None,
            should_continue_review=None,
        )

    assert summary_path.read_text() == "Original body."
    assert review_mock.call_count == 1
    assert task_mock.call_count == 1
    assert render_mock.call_count == 1


def test_run_summary_task_review_loops_while_hook_returns_true(
    tmp_path: Path,
) -> None:
    """should_continue_review's return value (reprocess's Y/e/q prompt) drives
    looping — exactly as many passes as the hook demands, then render once."""
    summary_path = tmp_path / "summary.md"
    summary_path.write_text("Original body.")
    continue_flags = iter([True, False])

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_version_review",
            side_effect=lambda path, **kw: SummaryReviewOutcome(path, True, False),
        ) as review_mock,
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch(
            "scarecrow.summarizer.render_html_and_pdf_from_disk",
            side_effect=lambda root, **kw: kw["summary_path"],
        ) as render_mock,
    ):
        run_summary_task_review(
            tmp_path,
            summary_path,
            legacy=True,
            regenerate_fn=lambda _rounds=None: None,
            obsidian_dir=None,
            progress_callback=None,
            should_continue_review=lambda: next(continue_flags),
        )

    assert summary_path.read_text() == "Original body."
    assert review_mock.call_count == 2
    assert render_mock.call_count == 1


def test_run_summary_task_review_obsidian_resync_only_on_edit(
    tmp_path: Path,
) -> None:
    """render_html_and_pdf_from_disk gets obsidian_dir only when an edit/rewrite
    happened during any pass — matches both callers' pre-refactor gating."""
    summary_path = tmp_path / "summary.md"
    summary_path.write_text("Original body.")
    vault = Path("/tmp/fake-vault")

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_version_review",
            side_effect=lambda path, **kw: SummaryReviewOutcome(
                path, True, True
            ),  # manually edited
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch(
            "scarecrow.summarizer.render_html_and_pdf_from_disk",
            side_effect=lambda root, **kw: kw["summary_path"],
        ) as render_mock,
    ):
        run_summary_task_review(
            tmp_path,
            summary_path,
            legacy=True,
            regenerate_fn=lambda _rounds=None: None,
            obsidian_dir=vault,
            progress_callback=None,
            should_continue_review=None,
        )

    assert summary_path.read_text() == "Original body."
    _, kwargs = render_mock.call_args
    assert kwargs["obsidian_dir"] == vault

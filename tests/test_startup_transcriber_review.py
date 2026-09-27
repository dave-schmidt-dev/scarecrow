"""
Transcriber instantiation, preload_batch_model failure handling, and the reprocess-
review loop (accept/re-review, HTML/PDF rendering with and without Obsidian, edit-flag
accumulation).
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# 4. Transcriber construction
# ---------------------------------------------------------------------------


def test_transcriber_can_be_instantiated() -> None:
    """Transcriber() must construct without raising or loading models.

    Catches import-time errors (missing deps, ONNX model not found, etc.)
    that would crash the app before prepare() is even called.
    """
    from scarecrow.transcriber import Transcriber

    t = Transcriber()
    assert not t.is_ready


def test_main_handles_preload_batch_model_failure(tmp_path: Path) -> None:
    """main() must handle preload_batch_model() failures with a clean exit."""
    from scarecrow import __main__

    fake_transcriber = MagicMock()
    fake_transcriber.prepare.return_value = None
    fake_transcriber.preload_batch_model.side_effect = RuntimeError("MLX OOM")

    with (
        patch("scarecrow.config.DEFAULT_RECORDINGS_DIR", tmp_path / "recordings"),
        patch("scarecrow.__main__.Path.home", return_value=tmp_path),
        patch("scarecrow.__main__._project_root", return_value=tmp_path),
        patch("scarecrow.capture_factories.aggregate_factory", return_value=None),
        patch("scarecrow.transcriber.Transcriber", return_value=fake_transcriber),
        patch("scarecrow.__main__._wait_for_enter_or_timeout"),
        pytest.raises(SystemExit) as exc_info,
    ):
        __main__.main()

    assert exc_info.value.code == 1


def test_reprocess_review_loop_accepts_immediately(tmp_path: Path) -> None:
    """Reprocess review loop should stop after the first satisfied answer."""
    from scarecrow import __main__

    summary = tmp_path / "summary.md"
    summary.write_text("## Summary\n\nDraft.\n", encoding="utf-8")

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            return_value=(True, False),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk"),
        patch("builtins.input", return_value="y"),
    ):
        result = __main__._review_reprocessed_summary(
            tmp_path,
            n_segments=1,
            backend=None,
            model=None,
            initial_result=summary,
        )

    assert result == summary


def test_reprocess_review_loop_can_review_again_then_accept(tmp_path: Path) -> None:
    """Reprocess review loop should allow another review pass before accept."""
    from scarecrow import __main__

    summary = tmp_path / "summary.md"
    summary.write_text("## Summary\n\nDraft.\n", encoding="utf-8")

    answers = iter(["e", "y"])
    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            return_value=(True, False),
        ) as review_mock,
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk"),
        patch("builtins.input", side_effect=lambda _: next(answers)),
    ):
        result = __main__._review_reprocessed_summary(
            tmp_path,
            n_segments=1,
            backend=None,
            model=None,
            initial_result=summary,
        )

    assert result == summary
    assert review_mock.call_count == 2


def test_reprocess_review_loop_renders_html_pdf_without_obsidian_on_no_edits(
    tmp_path: Path,
) -> None:
    """No manual edit, no task rewrite → render once with obsidian_dir=None."""
    from scarecrow import __main__

    summary = tmp_path / "summary.md"
    summary.write_text("## Summary\n\nDraft.\n", encoding="utf-8")

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            return_value=(True, False),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk") as render_mock,
        patch("builtins.input", return_value="y"),
    ):
        __main__._review_reprocessed_summary(
            tmp_path,
            n_segments=1,
            backend=None,
            model=None,
            initial_result=summary,
        )

    assert render_mock.call_count == 1
    _, kwargs = render_mock.call_args
    assert kwargs["obsidian_dir"] is None


def test_reprocess_review_loop_renders_with_obsidian_on_manual_edit(
    tmp_path: Path,
) -> None:
    """Manual edit during review → render passes Obsidian dir for re-sync."""
    from scarecrow import __main__

    summary = tmp_path / "summary.md"
    summary.write_text("## Summary\n\nDraft.\n", encoding="utf-8")

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            return_value=(True, True),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk") as render_mock,
        patch("scarecrow.config.OBSIDIAN_VAULT_DIR", Path("/tmp/fake-vault")),
        patch("builtins.input", return_value="y"),
    ):
        __main__._review_reprocessed_summary(
            tmp_path,
            n_segments=1,
            backend=None,
            model=None,
            initial_result=summary,
        )

    assert render_mock.call_count == 1
    _, kwargs = render_mock.call_args
    assert kwargs["obsidian_dir"] == Path("/tmp/fake-vault")


def test_reprocess_review_loop_renders_with_obsidian_on_tasks_rewritten(
    tmp_path: Path,
) -> None:
    """Task rewrite during review → render passes Obsidian dir for re-sync."""
    from scarecrow import __main__

    summary = tmp_path / "summary.md"
    summary.write_text("## Summary\n\nDraft.\n", encoding="utf-8")

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            return_value=(True, False),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(["task A"], True),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk") as render_mock,
        patch("scarecrow.config.OBSIDIAN_VAULT_DIR", Path("/tmp/fake-vault")),
        patch("builtins.input", return_value="y"),
    ):
        __main__._review_reprocessed_summary(
            tmp_path,
            n_segments=1,
            backend=None,
            model=None,
            initial_result=summary,
        )

    assert render_mock.call_count == 1
    _, kwargs = render_mock.call_args
    assert kwargs["obsidian_dir"] == Path("/tmp/fake-vault")


def test_reprocess_review_loop_accumulates_edit_flags_across_iterations(
    tmp_path: Path,
) -> None:
    """First iter has manual edit; second iter has none → still re-sync Obsidian."""
    from scarecrow import __main__

    summary = tmp_path / "summary.md"
    summary.write_text("## Summary\n\nDraft.\n", encoding="utf-8")

    summary_review_returns = iter([(True, True), (True, False)])
    task_review_returns = iter([(None, False), (None, False)])
    answers = iter(["e", "y"])

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            side_effect=lambda *a, **kw: next(summary_review_returns),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            side_effect=lambda *a, **kw: next(task_review_returns),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk") as render_mock,
        patch("scarecrow.config.OBSIDIAN_VAULT_DIR", Path("/tmp/fake-vault")),
        patch("builtins.input", side_effect=lambda _: next(answers)),
    ):
        __main__._review_reprocessed_summary(
            tmp_path,
            n_segments=1,
            backend=None,
            model=None,
            initial_result=summary,
        )

    assert render_mock.call_count == 1
    _, kwargs = render_mock.call_args
    assert kwargs["obsidian_dir"] == Path("/tmp/fake-vault")

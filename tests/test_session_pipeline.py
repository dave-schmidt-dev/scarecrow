"""Tests for scarecrow.pipeline — the shared post-session sequence (Task 6.4).

scarecrow/pipeline.py holds the ONE post-session sequence used by both
scarecrow.app.ScarecrowApp.post_exit_cleanup (the live TUI path) and
scarecrow.__main__._cmd_reprocess (the `scarecrow reprocess` CLI path). See
that module's docstring for the two documented forks between the callers:

  (a) reprocess's accept/re-review loop vs. live's single review pass
  (b) live's post-diarization speaker-review prompt vs. reprocess's total
      absence of it

This file has two halves:
  1. Unit tests for run_post_session_pipeline / run_summary_task_review in
     isolation (step ordering, gating, looping).
  2. A parity test that drives the REAL callers (post_exit_cleanup,
     _cmd_reprocess) with every underlying step function mocked, and asserts
     both produce identical step ordering modulo the two documented forks.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from scarecrow.pipeline import run_post_session_pipeline, run_summary_task_review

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

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            return_value=(True, False),
        ) as review_mock,
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ) as task_mock,
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk") as render_mock,
    ):
        run_summary_task_review(
            tmp_path,
            summary_path,
            regenerate_fn=lambda rounds=None: None,
            obsidian_dir=None,
            progress_callback=None,
            should_continue_review=None,
        )

    assert review_mock.call_count == 1
    assert task_mock.call_count == 1
    assert render_mock.call_count == 1


def test_run_summary_task_review_loops_while_hook_returns_true(
    tmp_path: Path,
) -> None:
    """should_continue_review's return value (reprocess's Y/e/q prompt) drives
    looping — exactly as many passes as the hook demands, then render once."""
    summary_path = tmp_path / "summary.md"
    continue_flags = iter([True, False])

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            return_value=(True, False),
        ) as review_mock,
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk") as render_mock,
    ):
        run_summary_task_review(
            tmp_path,
            summary_path,
            regenerate_fn=lambda rounds=None: None,
            obsidian_dir=None,
            progress_callback=None,
            should_continue_review=lambda: next(continue_flags),
        )

    assert review_mock.call_count == 2
    assert render_mock.call_count == 1


def test_run_summary_task_review_obsidian_resync_only_on_edit(
    tmp_path: Path,
) -> None:
    """render_html_and_pdf_from_disk gets obsidian_dir only when an edit/rewrite
    happened during any pass — matches both callers' pre-refactor gating."""
    summary_path = tmp_path / "summary.md"
    vault = Path("/tmp/fake-vault")

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            return_value=(True, True),  # manually edited
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk") as render_mock,
    ):
        run_summary_task_review(
            tmp_path,
            summary_path,
            regenerate_fn=lambda rounds=None: None,
            obsidian_dir=vault,
            progress_callback=None,
            should_continue_review=None,
        )

    _, kwargs = render_mock.call_args
    assert kwargs["obsidian_dir"] == vault


# ---------------------------------------------------------------------------
# Parity: live (post_exit_cleanup) and reprocess (_cmd_reprocess) must run
# the SAME steps in the SAME relative order, modulo the two documented forks
# (compression + speaker review are live-only).
# ---------------------------------------------------------------------------


def _live_step_order(tmp_path: Path) -> list[str]:
    """Drive the real post_exit_cleanup with every step function mocked;
    return the ordered, deduplicated sequence of steps that fired."""
    from scarecrow.app import ScarecrowApp
    from scarecrow.config import Config
    from scarecrow.session import Session

    calls: list[str] = []

    real_session = Session(base_dir=tmp_path)
    real_session.append_event(
        {"type": "note", "tag": "SPEAKERS", "elapsed": 0, "text": "mic:Dave"}
    )
    real_session.append_event(
        {"type": "transcript", "elapsed": 1, "text": "hello", "source": "mic"}
    )

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)

    app = ScarecrowApp(cfg=cfg)
    app._completed_session = real_session
    app._current_segment = 2
    app._skip_summary = False
    app._sys_audio_enabled = False

    with (
        patch.object(
            real_session,
            "compress_audio_segment",
            side_effect=lambda seg: calls.append("compress") or None,
        ),
        patch(
            "scarecrow.diarizer.diarize_session",
            side_effect=lambda *a, **kw: calls.append("diarize") or True,
        ),
        patch(
            "scarecrow.speaker_review.prompt_for_speaker_review",
            side_effect=lambda *a, **kw: calls.append("speaker_review") or True,
        ),
        patch(
            "scarecrow.summarizer.summarize_session_segments",
            side_effect=lambda *a, **kw: (
                calls.append("summarize") or Path("/tmp/fake-session/summary.md")
            ),
        ),
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            side_effect=lambda *a, **kw: (
                calls.append("review:summary") or (True, False)
            ),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            side_effect=lambda *a, **kw: calls.append("review:tasks") or (None, False),
        ),
        patch(
            "scarecrow.summarizer.render_html_and_pdf_from_disk",
            side_effect=lambda *a, **kw: calls.append("render") or True,
        ),
    ):
        app.post_exit_cleanup()

    return list(dict.fromkeys(calls))


def _reprocess_step_order(tmp_path: Path) -> list[str]:
    """Drive the real _cmd_reprocess with every step function mocked; return
    the ordered, deduplicated sequence of steps that fired."""
    from scarecrow import __main__

    session_dir = tmp_path / "session"
    session_dir.mkdir(parents=True)
    transcript = session_dir / "transcript.jsonl"
    transcript.write_text(
        '{"type": "transcript", "elapsed": 1, "text": "hello", "source": "mic"}\n'
        '{"type": "segment_boundary", "elapsed": 2}\n',
        encoding="utf-8",
    )

    calls: list[str] = []

    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("builtins.input", return_value="y"),
        patch(
            "scarecrow.diarizer.diarize_session",
            side_effect=lambda *a, **kw: calls.append("diarize") or True,
        ),
        patch(
            "scarecrow.summarizer.summarize_session_segments",
            side_effect=lambda *a, **kw: (
                calls.append("summarize") or Path("/tmp/fake-session/summary.md")
            ),
        ),
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            side_effect=lambda *a, **kw: (
                calls.append("review:summary") or (True, False)
            ),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            side_effect=lambda *a, **kw: calls.append("review:tasks") or (None, False),
        ),
        patch(
            "scarecrow.summarizer.render_html_and_pdf_from_disk",
            side_effect=lambda *a, **kw: calls.append("render") or True,
        ),
    ):
        __main__._cmd_reprocess([str(session_dir)])

    return list(dict.fromkeys(calls))


def test_live_and_reprocess_produce_identical_step_ordering(tmp_path: Path) -> None:
    """The live and reprocess callers must run the shared pipeline steps in
    identical relative order, except for the two documented forks:
    compression and speaker review are live-only (reprocess never runs
    them) — everything else (diarize, summarize, review:summary,
    review:tasks, render) must line up exactly.
    """
    live_order = _live_step_order(tmp_path / "live")
    reprocess_order = _reprocess_step_order(tmp_path / "reprocess")

    assert live_order == [
        "compress",
        "diarize",
        "speaker_review",
        "summarize",
        "review:summary",
        "review:tasks",
        "render",
    ]
    assert reprocess_order == [
        "diarize",
        "summarize",
        "review:summary",
        "review:tasks",
        "render",
    ]

    # Modulo the two documented forks (compression + speaker review are
    # live-only), the shared portion of the sequence must match exactly.
    live_shared = [s for s in live_order if s not in {"compress", "speaker_review"}]
    assert live_shared == reprocess_order

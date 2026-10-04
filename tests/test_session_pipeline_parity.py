"""
Live (post_exit_cleanup) vs reprocess (_cmd_reprocess) step-order parity, and INV-6
active-marker phase stamping at each pipeline stage.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from scarecrow.summary_review import SummaryReviewOutcome


def _summary(root):
    path = root / "summary.md"
    path.write_text("## Summary\nSynthetic original.\n")
    return path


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
        patch(
            "scarecrow.legacy_summary.pipeline.compress_legacy_audio",
            side_effect=lambda *_a: calls.append("compress") or None,
        ),
        patch(
            "scarecrow.diarizer.diarize_session",
            side_effect=lambda *_a, **kw: calls.append("diarize") or True,
        ),
        patch(
            "scarecrow.speaker_review.prompt_for_speaker_review",
            side_effect=lambda *_a, **kw: calls.append("speaker_review") or True,
        ),
        patch(
            "scarecrow.summarizer.summarize_session_segments",
            side_effect=lambda root, *_a, **kw: (
                calls.append("summarize") or _summary(root)
            ),
        ),
        patch(
            "scarecrow.summary_review.prompt_for_summary_version_review",
            side_effect=lambda path, **kw: (
                calls.append("review:summary") or SummaryReviewOutcome(path, True)
            ),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            side_effect=lambda *_a, **kw: calls.append("review:tasks") or (None, False),
        ),
        patch(
            "scarecrow.summarizer.render_html_and_pdf_from_disk",
            side_effect=lambda root, **kw: calls.append("render") or kw["summary_path"],
        ),
    ):
        app.post_exit_cleanup()

    assert (
        real_session.session_dir / "summary.md"
    ).read_text() == "## Summary\nSynthetic original.\n"
    assert app._summary_path.is_relative_to(
        real_session.session_dir / "legacy_derivatives"
    )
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
            side_effect=lambda *_a, **kw: calls.append("diarize") or True,
        ),
        patch(
            "scarecrow.summarizer.summarize_session_segments",
            side_effect=lambda root, *_a, **kw: (
                calls.append("summarize") or _summary(root)
            ),
        ),
        patch(
            "scarecrow.summary_review.prompt_for_summary_version_review",
            side_effect=lambda path, **kw: (
                calls.append("review:summary") or SummaryReviewOutcome(path, True)
            ),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            side_effect=lambda *_a, **kw: calls.append("review:tasks") or (None, False),
        ),
        patch(
            "scarecrow.summarizer.render_html_and_pdf_from_disk",
            side_effect=lambda root, **kw: calls.append("render") or kw["summary_path"],
        ),
    ):
        __main__._cmd_reprocess([str(session_dir)])

    assert (
        session_dir / "summary.md"
    ).read_text() == "## Summary\nSynthetic original.\n"
    return list(dict.fromkeys(calls))


def test_deliberate_legacy_live_and_reprocess_preserve_order_and_originals(
    tmp_path: Path,
) -> None:
    """Deliberate legacy consumers retain order while reviewing only copies."""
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


# ---------------------------------------------------------------------------
# INV-6 wiring: the real post_exit_cleanup must actually stamp Session.active
# marker's `phase` before each pipeline stage runs, not just in isolation
# (test_app_interrupted_sessions.py tests Session.stamp_active_phase and
# find_interrupted_sessions as units — this proves app.py's real pipeline
# calls them at the right moments). Without this, deleting all four
# `stamp_active_phase(...)` call sites from app.py would leave every other
# test in the suite green.
# ---------------------------------------------------------------------------


def test_post_exit_pipeline_stamps_marker_phase_at_each_step(tmp_path: Path) -> None:
    """Drive the real post_exit_cleanup and record, at the moment each mocked
    step function fires, what phase the *real* `.active` marker on disk
    claims — pinning both the phase-to-step pairing (e.g. speaker_review
    runs under the "diarize" phase; there is no separate stamp for it) and
    that INV-5 liveness survives every rewrite along the way.
    """
    from scarecrow.app import ScarecrowApp
    from scarecrow.config import Config
    from scarecrow.session import (
        PHASE_COMPRESS,
        PHASE_DIARIZE,
        PHASE_REVIEW,
        PHASE_SUMMARIZE,
        Session,
        read_active_marker,
        session_is_live,
    )

    steps: list[tuple[str, str | None]] = []

    real_session = Session(base_dir=tmp_path)
    real_session.append_event(
        {"type": "note", "tag": "SPEAKERS", "elapsed": 0, "text": "mic:Dave"}
    )
    real_session.append_event(
        {"type": "transcript", "elapsed": 1, "text": "hello", "source": "mic"}
    )

    def _record(step: str) -> None:
        # Re-read from the session object itself (not a Path bound before
        # post_exit_cleanup() ran) — finalize_rename() runs first and could
        # move the directory, and a stale Path would silently pass by
        # reading nothing rather than catching a real break.
        data = read_active_marker(real_session.session_dir)
        steps.append((step, data.get("phase") if data else None))
        if step == "summarize":
            # Mid-pipeline INV-5 check: an external tool (report.py,
            # cleanup.py) consulting the marker DURING phase-2 must still
            # see this session as live, not just before/after the run.
            assert session_is_live(real_session.session_dir) is True

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(cfg=cfg)
    app._completed_session = real_session
    app._current_segment = 1
    app._skip_summary = False
    app._sys_audio_enabled = False

    with (
        patch(
            "scarecrow.legacy_summary.pipeline.compress_legacy_audio",
            side_effect=lambda *_a: _record("compress"),
        ),
        patch(
            "scarecrow.diarizer.diarize_session",
            side_effect=lambda *_a, **kw: _record("diarize") or True,
        ),
        patch(
            "scarecrow.speaker_review.prompt_for_speaker_review",
            side_effect=lambda *_a, **kw: _record("speaker_review") or True,
        ),
        patch(
            "scarecrow.summarizer.summarize_session_segments",
            side_effect=lambda root, *_a, **kw: _record("summarize") or _summary(root),
        ),
        patch(
            "scarecrow.summary_review.prompt_for_summary_version_review",
            side_effect=lambda path, **kw: (
                _record("review:summary") or SummaryReviewOutcome(path, True)
            ),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            side_effect=lambda *_a, **kw: _record("review:tasks") or (None, False),
        ),
        patch(
            "scarecrow.summarizer.render_html_and_pdf_from_disk",
            side_effect=lambda root, **kw: _record("render") or kw["summary_path"],
        ),
    ):
        app.post_exit_cleanup()

    assert steps == [
        ("compress", PHASE_COMPRESS),
        ("diarize", PHASE_DIARIZE),
        ("speaker_review", PHASE_DIARIZE),
        ("summarize", PHASE_SUMMARIZE),
        ("review:summary", PHASE_REVIEW),
        ("review:tasks", PHASE_REVIEW),
        ("render", PHASE_REVIEW),
    ]

    # post_exit_cleanup's `finally` releases the marker once phase-2 (all of
    # the above) actually finishes — the nag must have an off switch.
    assert read_active_marker(real_session.session_dir) is None
    assert session_is_live(real_session.session_dir) is False


def test_legacy_review_rejects_missing_or_foreign_result(tmp_path):
    from scarecrow.pipeline import run_summary_task_review

    outside = tmp_path / "outside.md"
    outside.write_text("Protected foreign")
    session = tmp_path / "session"
    session.mkdir()
    for invalid in (outside, session / "missing.md"):
        with pytest.raises((ValueError, FileNotFoundError)):
            run_summary_task_review(
                session,
                invalid,
                legacy=True,
                regenerate_fn=lambda _rounds: pytest.fail("invalid edited"),
                obsidian_dir=None,
            )
    assert outside.read_text() == "Protected foreign"
    assert not (session / "legacy_derivatives").exists()

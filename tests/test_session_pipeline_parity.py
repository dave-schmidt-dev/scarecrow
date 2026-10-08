"""
Native post-session live vs reprocess (_cmd_reprocess) step-order parity, and INV-6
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


async def _live_step_order(tmp_path: Path, *, phases=False):
    """Observe actual native stages; fake neural, export and decision IO only."""
    import hashlib
    import json
    import threading
    from types import SimpleNamespace

    from scarecrow import speaker_review, summary_review, task_review
    from scarecrow.native_runtime import CommandName, RuntimeCommand
    from scarecrow.session import read_active_marker, session_is_live
    from tests._native_runtime_support import _MIC_AMPLITUDE
    from tests.native_pipeline_harness import (
        inject_mic_burst,
        is_transcript,
        native_pipeline,
        wait_for_event,
    )

    calls, observed, workers = [], [], []
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        session, runtime = owner.session, owner._runtime
        assert runtime.dispatch(
            RuntimeCommand(CommandName.SPEAKER, "speaker", {"text": "mic:Dave"})
        ).ok
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
        assert await wait_for_event(owner, is_transcript("mic")) is not None
        assert runtime.dispatch(RuntimeCommand(CommandName.STOP, "stop")).ok
        assert session._finalized and session_is_live(session.session_dir)
        protected = [session.transcript_path, session.audio_path_for_segment(1)]
        before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in protected}
        finished, done = [], threading.Event()

        def record(step):
            workers.append(threading.current_thread())
            calls.append(step)
            marker = read_active_marker(session.session_dir)
            observed.append((step, marker.get("phase") if marker else None))
            if step == "summarize":
                assert session_is_live(session.session_dir) is True

        def stage(step, original):
            def invoke(*args, **kwargs):
                record(step)
                return original(*args, **kwargs)

            return invoke

        def decision(*_args, **_kwargs):
            return SimpleNamespace(accepted=True, value="accept", note=None)

        def complete(*args, **kwargs):
            finished.append((args, kwargs))
            done.set()

        with (
            patch(
                "scarecrow.legacy_summary.native_pipeline.compress_legacy_audio",
                side_effect=lambda *_a: record("compress"),
            ),
            patch(
                "scarecrow.diarizer.diarize_session",
                side_effect=lambda *_a, **kw: record("diarize") or True,
            ),
            patch.object(
                speaker_review,
                "review_speakers_with_decisions",
                side_effect=stage(
                    "speaker_review", speaker_review.review_speakers_with_decisions
                ),
            ),
            patch(
                "scarecrow.summarizer.summarize_session_segments",
                side_effect=lambda root, *_a, **kw: (
                    record("summarize") or _summary(root)
                ),
            ),
            patch.object(
                summary_review,
                "review_summary_version_with_decision",
                side_effect=stage(
                    "review:summary",
                    summary_review.review_summary_version_with_decision,
                ),
            ),
            patch.object(
                task_review,
                "review_tasks_with_decision",
                side_effect=stage(
                    "review:tasks", task_review.review_tasks_with_decision
                ),
            ),
            patch(
                "scarecrow.summarizer.render_html_and_pdf_from_disk",
                side_effect=lambda root, **kw: record("render") or kw["summary_path"],
            ),
            patch.object(runtime, "request_decision", side_effect=decision),
        ):
            try:
                assert owner.begin_postprocessing(complete)
                assert done.wait(5)
                assert finished[0][0] == (True, None)
            finally:
                for worker in set(workers):
                    worker.join(timeout=2)
                    assert not worker.is_alive()
        assert (
            session.session_dir / "summary.md"
        ).read_text() == "## Summary\nSynthetic original.\n"
        assert {
            p: hashlib.sha256(p.read_bytes()).hexdigest() for p in protected
        } == before
        checkpoint = json.loads(
            (session.session_dir / ".native-pipeline.json").read_text()
        )
        assert (session.session_dir / checkpoint["summary_path"]).is_relative_to(
            session.session_dir / "legacy_derivatives"
        )
        assert checkpoint["provenance"] == "unknown-legacy"
        assert read_active_marker(session.session_dir) is None
        assert session_is_live(session.session_dir) is False
    return observed if phases else list(dict.fromkeys(calls))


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


async def test_deliberate_legacy_live_and_reprocess_preserve_order_and_originals(
    tmp_path: Path,
) -> None:
    """Deliberate legacy consumers retain order while reviewing only copies."""
    live_order = await _live_step_order(tmp_path / "live")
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
# INV-6 wiring: the real native post-session worker must actually stamp Session.active
# marker's `phase` before each pipeline stage runs, not just in isolation
# (test_app_interrupted_sessions.py tests Session.stamp_active_phase and
# find_interrupted_sessions as units — this proves native pipeline
# calls them at the right moments). Without this, deleting all four
# `stamp_active_phase(...)` native call sites would leave every other
# test in the suite green.
# ---------------------------------------------------------------------------


async def test_post_exit_pipeline_stamps_marker_phase_at_each_step(
    tmp_path: Path,
) -> None:
    """Real native worker stamps phases before each effect and releases last."""
    from scarecrow.session import (
        PHASE_COMPRESS,
        PHASE_DIARIZE,
        PHASE_REVIEW,
        PHASE_SUMMARIZE,
    )

    steps = await _live_step_order(tmp_path, phases=True)
    assert steps == [
        ("compress", PHASE_COMPRESS),
        ("diarize", PHASE_DIARIZE),
        ("speaker_review", PHASE_DIARIZE),
        ("summarize", PHASE_SUMMARIZE),
        ("review:summary", PHASE_REVIEW),
        ("review:tasks", PHASE_REVIEW),
        ("render", PHASE_REVIEW),
    ]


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

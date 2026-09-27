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

A third section (bottom of file) covers ``scarecrow.__main__._count_segments``
— the standalone reprocess path's segment counter (Task 13 regression).
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from scarecrow.pipeline import (
    FinalizedArtifact,
    run_finalized_artifact_pipeline,
    run_post_session_pipeline,
    run_summary_task_review,
)

# Captured at module-import time (before the autouse `_no_summarizer` fixture
# in conftest.py patches `scarecrow.summarizer.summarize_session_segments` to
# a no-op) so the P5.1 integration test below can drive the REAL
# implementation through the real `_cmd_reprocess` entrypoint.
from scarecrow.summarizer import (
    summarize_session_segments as _real_summarize_session_segments,
)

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
        patch.object(
            real_session,
            "compress_audio_segment",
            side_effect=lambda seg: _record("compress"),
        ),
        patch(
            "scarecrow.diarizer.diarize_session",
            side_effect=lambda *a, **kw: _record("diarize") or True,
        ),
        patch(
            "scarecrow.speaker_review.prompt_for_speaker_review",
            side_effect=lambda *a, **kw: _record("speaker_review") or True,
        ),
        patch(
            "scarecrow.summarizer.summarize_session_segments",
            side_effect=lambda *a, **kw: (
                _record("summarize") or Path("/tmp/fake-session/summary.md")
            ),
        ),
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            side_effect=lambda *a, **kw: _record("review:summary") or (True, False),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            side_effect=lambda *a, **kw: _record("review:tasks") or (None, False),
        ),
        patch(
            "scarecrow.summarizer.render_html_and_pdf_from_disk",
            side_effect=lambda *a, **kw: _record("render") or True,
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


# ---------------------------------------------------------------------------
# _count_segments (Task 13 regression): a mid-session sys-source switch or
# input-device switch bumps `app.py`'s live `_current_segment` counter but
# writes `sys_source_changed` / `input_device_changed` — never
# `segment_boundary`. The live path (post_exit_cleanup) uses the live
# counter directly and is unaffected, but the standalone reprocess/
# resummarize path derives n_segments by tallying `segment_boundary`
# events only, under-counting and orphaning the post-switch
# audio_seg{N}.wav from diarization/summarization.
# ---------------------------------------------------------------------------


def _write_transcript(session_dir: Path, events: list[dict]) -> Path:
    transcript = session_dir / "transcript.jsonl"
    with transcript.open("w", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")
    return transcript


def test_count_segments_counts_plain_segment_boundary(tmp_path: Path) -> None:
    """Baseline: a normal time-based rotation writes segment_boundary and is
    counted correctly with no on-disk audio files required."""
    from scarecrow import __main__

    session_dir = tmp_path / "session"
    session_dir.mkdir()
    transcript = _write_transcript(
        session_dir,
        [
            {"type": "transcript", "elapsed": 1, "text": "hello", "source": "mic"},
            {"type": "segment_boundary", "elapsed": 900},
        ],
    )

    assert __main__._count_segments(transcript) == 2


def test_count_segments_reconciles_sys_source_switch(tmp_path: Path) -> None:
    """A mid-session sys-source switch bumps the segment and writes
    `sys_source_changed`, never `segment_boundary` — tallying boundaries
    alone would report 1 segment, undercounting the true 2. The on-disk
    audio_seg2.wav (written by `_build_recorders_for_segment` for the
    bumped segment) must be picked up instead."""
    from scarecrow import __main__

    session_dir = tmp_path / "session"
    session_dir.mkdir()
    transcript = _write_transcript(
        session_dir,
        [
            {"type": "transcript", "elapsed": 1, "text": "hello", "source": "mic"},
            {
                "type": "sys_source_changed",
                "elapsed": 900,
                "source": "user",
                "pid": None,
            },
        ],
    )
    (session_dir / "audio_seg2.wav").write_bytes(b"RIFF....")

    assert __main__._count_segments(transcript) == 2


def test_count_segments_reconciles_input_device_switch(tmp_path: Path) -> None:
    """Mirrors the sys-source case for `input_device_changed`."""
    from scarecrow import __main__

    session_dir = tmp_path / "session"
    session_dir.mkdir()
    transcript = _write_transcript(
        session_dir,
        [
            {"type": "transcript", "elapsed": 1, "text": "hello", "source": "mic"},
            {
                "type": "input_device_changed",
                "elapsed": 900,
                "device_id": 3,
                "device_name": "USB Mic",
            },
        ],
    )
    (session_dir / "audio_seg2.wav").write_bytes(b"RIFF....")

    assert __main__._count_segments(transcript) == 2


def test_count_segments_reconciles_eventless_segment_bump(
    tmp_path: Path,
) -> None:
    """An eventless segment transition is reconciled from on-disk audio.

    The transcript alone cannot distinguish this from a single-segment
    session; only the on-disk audio file reveals the true count.
    """
    from scarecrow import __main__

    session_dir = tmp_path / "session"
    session_dir.mkdir()
    transcript = _write_transcript(
        session_dir,
        [{"type": "transcript", "elapsed": 1, "text": "hello", "source": "mic"}],
    )
    (session_dir / "audio_seg2.wav").write_bytes(b"RIFF....")

    assert __main__._count_segments(transcript) == 2


def test_count_segments_checks_sys_channel_and_flac(tmp_path: Path) -> None:
    """The on-disk reconciliation checks both mic and sys channels, and
    both extensions (a compressed .flac-only segment, e.g. the mic
    recorder failed to start for that bump, must still be counted)."""
    from scarecrow import __main__

    session_dir = tmp_path / "session"
    session_dir.mkdir()
    transcript = _write_transcript(
        session_dir,
        [{"type": "transcript", "elapsed": 1, "text": "hello", "source": "mic"}],
    )
    (session_dir / "audio_sys_seg3.flac").write_bytes(b"fLaC....")

    assert __main__._count_segments(transcript) == 3


def test_reprocess_diarizes_all_segments_after_sys_source_switch(
    tmp_path: Path,
) -> None:
    """End-to-end regression: `scarecrow reprocess` on a session with a
    mid-session sys-source switch must diarize using the TRUE segment
    count derived by `_count_segments`, not just the segment_boundary
    tally, so the post-switch segment isn't silently dropped."""
    from scarecrow import __main__

    session_dir = tmp_path / "session"
    session_dir.mkdir()
    _write_transcript(
        session_dir,
        [
            {"type": "transcript", "elapsed": 1, "text": "hello", "source": "mic"},
            {
                "type": "sys_source_changed",
                "elapsed": 900,
                "source": "user",
                "pid": None,
            },
        ],
    )
    (session_dir / "audio_seg2.wav").write_bytes(b"RIFF....")

    captured: dict[str, int] = {}

    def _fake_diarize(session_dir, n_segments, events, **kwargs):
        captured["n_segments"] = n_segments
        return True

    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("builtins.input", return_value="y"),
        patch("scarecrow.diarizer.diarize_session", side_effect=_fake_diarize),
        patch(
            "scarecrow.summarizer.summarize_session_segments",
            return_value=Path("/tmp/fake-session/summary.md"),
        ),
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            return_value=(True, False),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk", return_value=True),
    ):
        __main__._cmd_reprocess([str(session_dir)])

    assert captured["n_segments"] == 2


# ---------------------------------------------------------------------------
# P5.1 — `reprocess --model X` on a multi-segment session must use the SAME
# model-derived filename (summary_<model>.md) at every stage: summarize,
# review/feedback-edit, and re-render. A prior bug let the multi-segment
# branch skip the model-derived name entirely (and separately, the re-render
# call always re-read/wrote the hardcoded "summary.md" default) — a partial
# fix that only touched one call site would just move the split-brain rather
# than close it, so this drives the REAL `_cmd_reprocess` entrypoint end to
# end rather than asserting on any single function in isolation.
# ---------------------------------------------------------------------------


def test_reprocess_model_override_multisegment_consistent_output_name(
    tmp_path: Path,
) -> None:
    """Full `reprocess --model X` flow on a multi-segment session drives
    summarize -> review/feedback-edit -> re-render, and every stage must
    read/write ``summary_X.md`` — never the unnamespaced ``summary.md``."""
    from scarecrow import __main__

    session_dir = tmp_path / "session"
    session_dir.mkdir()
    _write_transcript(
        session_dir,
        [
            {
                "type": "transcript",
                "elapsed": 1,
                "text": "Segment one content.",
                "source": "mic",
            },
            {"type": "segment_boundary", "segment": 1, "elapsed": 60},
            {
                "type": "transcript",
                "elapsed": 61,
                "text": "Segment two content.",
                "source": "mic",
            },
        ],
    )

    # Fake GGUF discovery so `_create_backend`/`_load_model` never touch a
    # real model file.
    fake_gguf_dir = tmp_path / "models--test--model-GGUF"
    fake_gguf_dir.mkdir(parents=True)
    fake_gguf = fake_gguf_dir / "snapshots" / "abc" / "model.gguf"
    fake_gguf.parent.mkdir(parents=True)
    fake_gguf.touch()

    call_count = 0

    def mock_generate(gguf, sp, uc, ctx, *, llm=None):
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            return f"## Summary\nSegment {call_count} summary", 100
        if call_count == 3:
            return "## Summary\nOriginal synthesized summary", 150
        # 4th+ call: the targeted-edit (feedback) regenerate pass.
        return "## Summary\nEDITED synthesized summary", 120

    # Drive the real interactive review loop: choose [e]dit, give one round
    # of feedback, then [a]ccept; then answer "y" to the reprocess loop's
    # "Happy with the reviewed summary/tasks?" prompt to stop looping.
    choice_calls = iter(["e", "a"])
    input_calls = iter(["Fix a typo", "", "y"])

    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("builtins.input", side_effect=lambda *a, **k: next(input_calls)),
        patch(
            "scarecrow.summary_review._read_single_key",
            side_effect=lambda *a, **k: next(choice_calls),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch("scarecrow.config.PDF_REPORT_ENABLED", False),
        patch(
            "scarecrow.summarizer.gguf_discovery._discover_gguf", return_value=fake_gguf
        ),
        patch("scarecrow.summarizer.backends._generate", side_effect=mock_generate),
        patch("scarecrow.summarizer.backends._load_model", return_value=MagicMock()),
        # Undo conftest's autouse `_no_summarizer` no-op patch for this test
        # only — we need the real multi-segment summarization path to run.
        patch(
            "scarecrow.summarizer.summarize_session_segments",
            side_effect=_real_summarize_session_segments,
        ),
    ):
        __main__._cmd_reprocess(
            [str(session_dir), "--no-diarize", "--model", "gemma-test"]
        )

    # Stage 1 (summarize) + stage 2 (feedback-edit) must both land in the
    # SAME model-derived file.
    summary_path = session_dir / "summary_gemma-test.md"
    assert summary_path.exists(), "summarize/edit did not write summary_gemma-test.md"
    content = summary_path.read_text(encoding="utf-8")
    assert "EDITED synthesized summary" in content

    # No split-brain: the unnamespaced default must never be created.
    assert not (session_dir / "summary.md").exists()

    # Stage 3 (re-render) must have read the SAME file, not a stale/wrong
    # summary.md — proven by the edited feedback text showing up in the
    # re-rendered HTML.
    html_path = session_dir / "summary.html"
    assert html_path.exists()
    html_content = html_path.read_text(encoding="utf-8")
    assert "EDITED synthesized summary" in html_content


# ---------------------------------------------------------------------------
# run_finalized_artifact_pipeline: pending rename before phase-2 execution
# ---------------------------------------------------------------------------


def test_run_finalized_artifact_pipeline_uses_renamed_session_dir(
    tmp_path: Path,
) -> None:
    """A pending rename must move the session directory before phase-2 runs,
    and all downstream consumers (diarize, summarize) must receive the
    renamed directory rather than the pre-rename path. After the pipeline
    completes, the .active liveness marker must be released.
    """
    from scarecrow.session import Session, read_active_marker

    real_session = Session(base_dir=tmp_path)
    real_session.set_pending_name("renamed-topic")
    orig_dir = real_session.session_dir
    assert (orig_dir / ".active").exists()

    artifact = FinalizedArtifact(
        session=real_session,
        n_segments=1,
        sys_audio_enabled=False,
        skip_summary=False,
    )

    with (
        patch("scarecrow.diarizer.diarize_session", return_value=True) as mock_diarize,
        patch("scarecrow.speaker_review.prompt_for_speaker_review"),
        patch(
            "scarecrow.summarizer.summarize_session_segments", return_value=None
        ) as mock_summarize,
    ):
        run_finalized_artifact_pipeline(
            artifact,
            progress_callback=lambda msg: None,
        )

    renamed_dir = real_session.session_dir
    assert renamed_dir != orig_dir
    assert not orig_dir.exists()
    assert renamed_dir.exists()

    mock_diarize.assert_called_once()
    assert mock_diarize.call_args[0][0] == renamed_dir

    mock_summarize.assert_called_once()
    assert mock_summarize.call_args[0][0] == renamed_dir

    assert not (renamed_dir / ".active").exists()
    assert read_active_marker(renamed_dir) is None

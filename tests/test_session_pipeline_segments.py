"""
_count_segments regression coverage (sys-source/input-device switches, eventless bumps),
the P5.1 reprocess model-derived-filename consistency end-to-end test, and
run_finalized_artifact_pipeline's pending-rename handling.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from scarecrow.pipeline import (
    FinalizedArtifact,
    run_finalized_artifact_pipeline,
)
from scarecrow.summarizer import render_html_and_pdf_from_disk as real_export
from scarecrow.summarizer import (
    summarize_session_segments as _real_summarize_session_segments,
)
from scarecrow.summary_review import SummaryReviewOutcome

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

    (session_dir / "summary.md").write_text("Synthetic summary.")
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
            return_value=session_dir / "summary.md",
        ),
        patch(
            "scarecrow.summary_review.prompt_for_summary_version_review",
            side_effect=lambda path, **kw: SummaryReviewOutcome(path, True),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch(
            "scarecrow.summarizer.render_html_and_pdf_from_disk",
            side_effect=lambda root, **kw: kw["summary_path"],
        ),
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

    def mock_generate(gguf, _sp, _uc, _ctx, *, llm=None):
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
    exports = []
    transcript_before = (session_dir / "transcript.jsonl").read_bytes()

    def export_current(root, **kwargs):
        actual = real_export(root, **kwargs)
        exports.append(actual)
        return actual

    choice_calls = iter(["e", "a"])
    input_calls = iter(["Fix a typo", "", "y"])

    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("builtins.input", side_effect=lambda *_a, **k: next(input_calls)),
        patch(
            "scarecrow.legacy_summary.review._read_single_key",
            side_effect=lambda *_a, **k: next(choice_calls),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch("scarecrow.config.PDF_REPORT_ENABLED", False),
        patch(
            "scarecrow.summarizer.render_html_and_pdf_from_disk",
            side_effect=export_current,
        ),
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

    original = session_dir / "summary_gemma-test.md"
    assert original.exists()
    assert "Original synthesized summary" in original.read_text()
    assert "EDITED synthesized summary" not in original.read_text()
    assert (session_dir / "transcript.jsonl").read_bytes() == transcript_before
    assert not (session_dir / "summary.md").exists()
    assert exports and exports[-1].name == "summary_gemma-test.md"
    assert exports[-1].is_relative_to(session_dir / "legacy_derivatives")
    assert "EDITED synthesized summary" in exports[-1].read_text()
    html = exports[-1].parent / "summary.html"
    assert html.exists() and "EDITED synthesized summary" in html.read_text()
    original_html = session_dir / "summary.html"
    assert "Original synthesized summary" in original_html.read_text()
    assert "EDITED synthesized summary" not in original_html.read_text()
    assert call_count == 4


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

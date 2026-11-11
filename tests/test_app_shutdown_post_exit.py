"""Actual native post-session phases and durable marker ownership.

Native metrics/events replace the terminal summary string. An incomplete native
pipeline retains .active and publishes a failed completion; the old unconditional
marker release on pipeline exceptions is intentionally superseded.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import patch

import numpy as np
import soundfile as sf

from scarecrow import diarizer, summarizer
from scarecrow.native_runtime import CommandName, RuntimeCommand
from tests._native_runtime_support import _MIC_AMPLITUDE
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import inject_mic_burst, native_pipeline


def _stop(owner, *, quick=True):
    name = CommandName.STOP_WITHOUT_SUMMARY if quick else CommandName.STOP
    return owner._runtime.dispatch(RuntimeCommand(name))


async def _pipeline(owner):
    owner._runtime.drain_events()
    assert owner._runtime.start_pending_postprocessing()
    thread = owner._pipeline_thread
    events = []
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        events.extend(owner._runtime.drain_events())
        completed = [e for e in events if e.name.value == "pipeline_finished"]
        if completed:
            if thread is not None:
                await asyncio.to_thread(thread.join, 1)
                assert not thread.is_alive()
            return completed[-1], events
        await asyncio.sleep(0.005)
    raise AssertionError("Native post-session worker did not finish")


async def test_shutdown_summary_saved_on_quit() -> None:
    """Native saves duration/words durably before pipeline startup."""
    async with native_pipeline(with_runtime=True) as owner:
        session = owner.session
        assert _stop(owner).ok
        metrics = [
            e
            for e in _read_jsonl(session.transcript_path)
            if e.get("type") == "session_metrics"
        ]
        assert (
            len(metrics) == 1 and "elapsed" in metrics[0] and "word_count" in metrics[0]
        )
        assert session._finalized and owner.post_processing_pending


async def test_post_exit_cleanup_calls_diarize_session(tmp_path: Path) -> None:
    async with native_pipeline(
        with_runtime=True, sys_audio=True, recordings_dir=tmp_path
    ) as owner:
        session = owner.session
        owner._cfg.OBSIDIAN_VAULT_DIR = None
        session.append_event(
            {
                "type": "note",
                "tag": "SPEAKERS",
                "elapsed": 0,
                "text": "mic:Dave sys:Mike",
            }
        )
        owner._on_batch_transcript("Hello", 5, source="sys")
        assert _stop(owner, quick=False).ok
        order = []
        actual_diarize, actual_summarize = (
            diarizer.diarize_session,
            summarizer.summarize_session_segments,
        )

        def diarize(*args, **kwargs):
            order.append("diarize")
            return actual_diarize(*args, **kwargs)

        def summarize(*args, **kwargs):
            order.append("summarize")
            return actual_summarize(*args, **kwargs)

        with (
            patch.object(diarizer, "diarize_session", side_effect=diarize),
            patch.object(
                summarizer, "summarize_session_segments", side_effect=summarize
            ),
            patch.object(
                diarizer,
                "_load_pipeline",
                side_effect=RuntimeError("synthetic neural loader unavailable"),
            ),
            patch(
                "scarecrow.legacy_summary._create_backend",
                side_effect=RuntimeError("synthetic inference unavailable"),
            ),
        ):
            completed, events = await _pipeline(owner)
        assert order == ["diarize", "summarize"]
        assert not completed.payload["success"] and session.active_marker_path.exists()
        assert any(
            "Post-processing incomplete" in e.payload.get("message", "") for e in events
        )


async def test_post_exit_cleanup_skips_diarize_on_quick_quit(tmp_path: Path) -> None:
    async with native_pipeline(
        with_runtime=True, sys_audio=True, recordings_dir=tmp_path
    ) as owner:
        assert _stop(owner).ok
        with patch.object(
            diarizer, "diarize_session", wraps=diarizer.diarize_session
        ) as diarize:
            completed, _events = await _pipeline(owner)
        diarize.assert_not_called()
        assert completed.payload["success"] and completed.payload["summary_skipped"]
        assert not owner.session.active_marker_path.exists()


async def test_post_exit_processing_replaces_raw_wav_with_verified_flac(
    tmp_path: Path,
) -> None:
    """A finished recording keeps its samples: the WAV becomes a verified FLAC.

    Reverses AUDIT-20261018-DATA-SAFETY's "keep the WAV" (owner decision
    2026-11-11); the unread ``legacy_derivatives`` copy step stays gone.
    """
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)
        session = owner.session
        assert _stop(owner).ok
        wav = session.audio_path_for_segment(1)
        samples, rate = sf.read(wav, dtype="int16")
        completed, events = await _pipeline(owner)
        assert completed.payload["success"]
        assert not wav.exists()
        flac = wav.with_suffix(".flac")
        decoded, decoded_rate = sf.read(flac, dtype="int16")
        assert decoded_rate == rate and np.array_equal(decoded, samples)
        assert (session.session_dir / "audio_compaction.json").is_file()
        assert not (session.session_dir / ".audio-compaction").exists()
        assert not (session.session_dir / "legacy_derivatives").exists()
        messages = [e.payload.get("message", "") for e in events]
        assert not any("ompress" in m for m in messages)


async def test_post_exit_cleanup_keeps_marker_live_during_phase2(
    tmp_path: Path,
) -> None:
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        session = owner.session
        assert _stop(owner).ok
        assert session._finalized and session.active_marker_path.exists()
        observed = []
        from scarecrow.legacy_summary import native_pipeline as shared_pipeline

        actual_run = shared_pipeline.run_post_session_pipeline

        def run_steps(*args, **kwargs):
            observed.append(session.active_marker_path.exists())
            return actual_run(*args, **kwargs)

        with patch.object(
            shared_pipeline, "run_post_session_pipeline", side_effect=run_steps
        ):
            completed, _events = await _pipeline(owner)
        assert observed == [True] and completed.payload["success"]
        assert (
            not session.active_marker_path.exists()
            and not owner.post_processing_pending
        )


async def test_post_exit_cleanup_releases_marker_even_if_pipeline_raises(
    tmp_path: Path,
) -> None:
    """Native disposition: failed actual pipeline keeps protected marker live."""
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        session = owner.session
        assert _stop(owner).ok
        from scarecrow.legacy_summary import native_pipeline as checkpoints

        write_text = checkpoints.atomic_write_text

        def fail_checkpoint(path, *args, **kwargs):
            if ".native-pipeline.json" in Path(path).name:
                raise OSError("boom: synthetic checkpoint failure")
            return write_text(path, *args, **kwargs)

        with patch.object(checkpoints, "atomic_write_text", new=fail_checkpoint):
            completed, events = await _pipeline(owner)
        assert not completed.payload["success"] and "boom" in completed.payload["error"]
        assert session.active_marker_path.exists() and owner.post_processing_pending
        assert owner.session is session and session._finalized
        assert any(
            e.name.value == "warning"
            and "Post-processing incomplete" in e.payload.get("message", "")
            for e in events
        )

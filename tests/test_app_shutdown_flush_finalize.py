"""Real native terminal flush, persistence and replay.

Native retains failed batch/session ownership after interruption; it cannot
truthfully finalize an unproven archive. Native closed-session callback fencing
replaces the Textual post-to-UI debug-only presentation path.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from pathlib import Path
from unittest.mock import patch

from scarecrow.native_runtime import CommandName, RuntimeCommand
from scarecrow.session import Session
from tests._native_runtime_support import _MIC_AMPLITUDE, _MIC_TEXT, _fake_stt
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import inject_mic_burst, native_pipeline


def _stop(owner):
    return owner._runtime.dispatch(RuntimeCommand(CommandName.STOP))


def _texts(session):
    return [
        e.get("text", "")
        for e in _read_jsonl(session.transcript_path)
        if e.get("type") == "transcript"
    ]


def _rpc(text):
    return lambda audio, **kwargs: {
        "text": text if _fake_stt(audio, **kwargs)["text"] == _MIC_TEXT else ""
    }


async def test_flush_final_batch_writes_to_transcript_file(tmp_path: Path) -> None:
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        session = owner.session
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)
        with patch(
            "scarecrow.transcriber.client.stt_pcm",
            side_effect=_rpc("final transcribed text"),
        ):
            assert _stop(owner).ok
        assert "final transcribed text" in _texts(session) and session._finalized


async def test_flush_final_batch_disables_async_callback_path(tmp_path: Path) -> None:
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        session, transcriber = owner.session, owner._transcriber
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)
        with (
            patch(
                "scarecrow.transcriber.client.stt_pcm",
                side_effect=_rpc("one final line"),
            ),
            patch.object(
                transcriber, "transcribe_batch", wraps=transcriber.transcribe_batch
            ) as transcribe,
            patch.object(
                owner._batch._impl, "_on_result", wraps=owner._batch._impl._on_result
            ) as callback,
        ):
            assert _stop(owner).ok
        assert (
            len(transcribe.call_args_list) == 1
            and transcribe.call_args.kwargs["emit_callback"] is False
        )
        callback.assert_not_called()
        assert _texts(session).count("one final line") == 1


async def test_ctrl_c_cleanup_after_exit_flushes_and_finalizes(tmp_path: Path) -> None:
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        raw, stream, session, transcriber = (
            owner.audio_recorder,
            owner.audio_recorder._stream,
            owner.session,
            owner._transcriber,
        )
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)
        with patch(
            "scarecrow.transcriber.client.stt_pcm", side_effect=_rpc("ctrl c text")
        ):
            owner._runtime.shutdown()
        assert "ctrl c text" in _texts(session) and session._finalized
        assert (
            raw.is_durably_closed and stream.stop_count == 1 and stream.close_count == 1
        )
        assert not transcriber.is_ready and owner.audio_recorder is None
        assert owner.session is session and owner.post_processing_pending


async def test_cleanup_after_exit_is_idempotent_for_normal_quit() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        raw, stream, transcriber = (
            owner.audio_recorder,
            owner.audio_recorder._stream,
            owner._transcriber,
        )
        with patch.object(
            transcriber, "shutdown", wraps=transcriber.shutdown
        ) as shutdown:
            owner._runtime.shutdown()
            owner._runtime.shutdown()
        shutdown.assert_called_once()
        assert (
            raw.is_durably_closed and stream.stop_count == 1 and stream.close_count == 1
        )


async def test_cleanup_after_exit_step_order_and_no_swallowed_errors(
    tmp_path: Path,
) -> None:
    """Pin actual native domain ordering; delegate every observed effect."""
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        session, raw, batch, transcriber = (
            owner.session,
            owner.audio_recorder,
            owner._batch,
            owner._transcriber,
        )
        order = []
        expected = [
            "join-workers",
            "raw-stop",
            "batch-terminal",
            "transcriber-shutdown",
            "metrics",
            "end-header",
            "finalize",
            "rename",
            "retire-sources",
            "Stopped",
        ]

        def observed(label, fn):
            def call(*args, **kwargs):
                order.append(label)
                return fn(*args, **kwargs)

            return call

        append = session.append_event

        def append_event(event, *args, **kwargs):
            if event.get("type") == "session_metrics":
                order.append("metrics")
            return append(event, *args, **kwargs)

        status = owner._runtime_status

        def status_event(message, **kwargs):
            if message == "Stopped":
                order.append(message)
            return status(message, **kwargs)

        with contextlib.ExitStack() as stack:
            for obj, name, label in (
                (owner, "_join_terminal_workers", "join-workers"),
                (raw, "stop", "raw-stop"),
                (batch, "terminate", "batch-terminal"),
                (transcriber, "shutdown", "transcriber-shutdown"),
                (session, "write_end_header", "end-header"),
                (session, "finalize", "finalize"),
                (owner, "_finalize_session_rename", "rename"),
                (owner, "_retire_terminal_sources", "retire-sources"),
            ):
                stack.enter_context(
                    patch.object(
                        obj, name, side_effect=observed(label, getattr(obj, name))
                    )
                )
            stack.enter_context(
                patch.object(session, "append_event", side_effect=append_event)
            )
            stack.enter_context(
                patch.object(owner, "_runtime_status", side_effect=status_event)
            )
            logger = stack.enter_context(
                patch("scarecrow.capture_executor.primitives.log.exception")
            )
            assert _stop(owner).ok
        assert order == expected
        logger.assert_not_called()
        assert (
            batch._impl._terminal_outcome.ok
            and raw.is_durably_closed
            and session._finalized
        )


async def test_post_to_ui_after_idle_logs_debug() -> None:
    """Native closed-owner public delivery fence must not mutate or error."""
    async with native_pipeline(with_runtime=True) as owner:
        session, batch = owner.session, owner._batch
        assert _stop(owner).ok
        before = session.transcript_path.read_bytes()
        owner._runtime.drain_events()
        batch.on_result("late UI result", 0)
        assert session.transcript_path.read_bytes() == before
        assert not any(
            e.name.value in {"error", "transcript"}
            for e in owner._runtime.drain_events()
        )


async def test_wait_for_batch_workers_captures_completed_text(tmp_path: Path) -> None:
    entered, release = threading.Event(), threading.Event()
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        session = owner.session
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)
        drain = owner.audio_recorder.drain_buffer_with_spans()

        def rpc(audio, **kwargs):
            entered.set()
            assert release.wait(3)
            return _rpc("inflight batch text")(audio, **kwargs)

        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=rpc):
            try:
                assert owner._batch.submit("mic", drain.audio, 30, drain.span_map)
                assert entered.wait(1)
                handle = owner._runtime.dispatch_operation(
                    RuntimeCommand(CommandName.STOP), deadline=2
                )
                release.set()
                assert (await asyncio.to_thread(handle.wait, 2)).ok
            finally:
                release.set()
        matching = [
            e
            for e in _read_jsonl(session.transcript_path)
            if e.get("text") == "inflight batch text"
        ]
        assert (
            len(matching) == 1
            and matching[0]["source"] == "mic"
            and matching[0]["elapsed"] == 30
        )
        assert (
            owner.session is session
            and session._finalized
            and owner.post_processing_pending
        )


def test_session_finalize_idempotent_after_interrupt(tmp_path: Path) -> None:
    session = Session(base_dir=tmp_path)
    try:
        session.append_event({"type": "transcript", "text": "before interrupt"})
        session._finalized = True
        session.finalize()
        assert (
            session.append_event({"type": "transcript", "text": "after finalize"})
            is False
        )
        content = session.transcript_path.read_text()
        assert "before interrupt" in content and "after finalize" not in content
    finally:
        if session._transcript_file is not None:
            session._transcript_file.close()
        session.release_active_marker()


async def test_cleanup_handles_keyboard_interrupt_during_batch_wait(
    tmp_path: Path,
) -> None:
    """Native typed interrupted batch retains session instead of false finalize."""
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        session, batch = owner.session, owner._batch
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)
        with patch(
            "scarecrow.transcriber.client.stt_pcm", side_effect=KeyboardInterrupt
        ):
            result = _stop(owner)
        assert not result.ok and owner.session is session and not session._finalized
        assert session.active_marker_path.exists() and session.transcript_path.exists()
        assert not batch._impl._terminal_outcome.ok
        assert any(
            isinstance(e, KeyboardInterrupt)
            for e in batch._impl._terminal_outcome.errors
        )
        assert owner.resource_snapshot.state.value == "quarantined"
        before = session.transcript_path.read_bytes()
        batch.on_result("late interrupted result", 0)
        assert session.transcript_path.read_bytes() == before
        assert not _stop(owner).ok
        session._transcript_file.close()


async def test_flush_final_batch_skips_retries(tmp_path: Path) -> None:
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)
        transcriber = owner._transcriber
        with patch.object(
            transcriber, "transcribe_batch", wraps=transcriber.transcribe_batch
        ) as transcribe:
            assert _stop(owner).ok
        assert (
            transcribe.call_count == 1
            and transcribe.call_args.kwargs["max_retries"] == 0
        )
        assert transcribe.call_args.kwargs["emit_callback"] is False

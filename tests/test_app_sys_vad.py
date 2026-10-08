"""Actual native system VAD and timed rotation, including caller fault injection."""

from __future__ import annotations

import asyncio
import threading
import time
from unittest.mock import patch

import sounddevice as sd

from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime import CommandName, RuntimeCommand
from tests.native_pipeline_harness import (
    inject_sys_burst,
    is_transcript,
    native_pipeline,
    wait_for_event,
)


async def _until(predicate):
    deadline = time.monotonic() + 2
    while not predicate():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.005)


async def test_sys_vad_calls_drain_to_silence():
    async with native_pipeline(sys_audio=True) as owner:
        system = owner.sys_capture
        with patch.object(
            system,
            "drain_to_silence_with_spans",
            wraps=system.drain_to_silence_with_spans,
        ) as drain:
            owner._batch.poll_drain(None, system, 0)
            drain.assert_called_once()


async def test_sys_vad_skips_when_no_sys_capture():
    async with native_pipeline() as owner:
        assert owner.sys_capture is None
        owner._batch.poll_drain(None, owner.sys_capture, 0)
        assert owner._batch.snapshot.pending_count == 0


async def test_sys_vad_submits_batch_when_audio_ready():
    async with native_pipeline(sys_audio=True) as owner:
        inject_sys_burst(owner, amplitude=16000)
        with patch.object(
            owner._transcriber,
            "transcribe_batch",
            wraps=owner._transcriber.transcribe_batch,
        ) as transcribe:
            owner._batch.poll_drain(None, owner.sys_capture, 2)
            assert await wait_for_event(owner, is_transcript("sys")) is not None
            transcribe.assert_called()


async def test_on_vad_poll_runs_sys_vad_when_not_muted():
    async with native_pipeline(sys_audio=True) as owner:
        assert not owner._sys_muted
        system = owner.sys_capture
        with patch.object(
            system,
            "drain_to_silence_with_spans",
            wraps=system.drain_to_silence_with_spans,
        ) as drain:
            owner.poll(0)
            drain.assert_called()


async def test_on_vad_poll_skips_sys_vad_when_muted():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert owner._runtime.dispatch(
            RuntimeCommand(
                CommandName.MUTE, "sys-mute", {"source": "sys", "muted": True}
            )
        ).ok
        system = owner.sys_capture
        with patch.object(
            system,
            "drain_to_silence_with_spans",
            wraps=system.drain_to_silence_with_spans,
        ) as drain:
            owner.poll(0)
            drain.assert_not_called()


async def test_check_segment_boundary_triggers_at_threshold():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner._cfg.SEGMENT_DURATION_SECONDS = 30
        assert owner._segment == 1
        factory = sd.InputStream
        entered, release = threading.Event(), threading.Event()

        def blocked_open(**kwargs):
            entered.set()
            assert release.wait(2)
            return factory(**kwargs)

        with patch("sounddevice.InputStream", side_effect=blocked_open):
            pending = asyncio.create_task(asyncio.to_thread(owner.poll, 31))
            try:
                await _until(entered.is_set)
                assert (
                    owner._runtime.lifecycle.active.token.kind is OperationKind.ROTATION
                )
            finally:
                release.set()
                await pending
        assert owner._segment == 2
        assert owner._runtime.lifecycle.active is None


async def test_check_segment_boundary_skips_when_paused():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner._cfg.SEGMENT_DURATION_SECONDS = 30
        owner.pause()
        owner._join_pause_drain_locked()
        owner.poll(31)
        assert owner._segment == 1 and owner._runtime.lifecycle.active is None


async def test_check_segment_boundary_no_trigger_before_threshold():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner._cfg.SEGMENT_DURATION_SECONDS = 30
        owner.poll(29)
        assert owner._segment == 1 and owner._runtime.lifecycle.active is None


async def test_finalize_rotation_resets_pending_on_exception(caplog):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner._cfg.SEGMENT_DURATION_SECONDS = 30
        session = owner.session
        # Explicit caller fault injection: real Session absorbs lower IO errors.
        with patch.object(
            session, "write_segment_boundary", side_effect=OSError("disk full")
        ):
            owner.poll(31)
        assert owner._runtime.lifecycle.active is None
        assert not owner._operation_tokens
        assert any(
            "Segment rotation failed" in record.getMessage()
            for record in caplog.records
        )


async def test_poll_rotation_flush_resets_pending_on_exception(caplog):
    """Explicit caller fault injection at the real coordinator snapshot seam."""
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        batch = owner._batch
        with patch.object(
            batch._impl, "_snapshot", side_effect=RuntimeError("corrupt snapshot")
        ):
            handle = owner._runtime.dispatch_capture_operation(
                OperationKind.ROTATION,
                lambda token: owner._rotate_segment_transaction(31, token=token),
            )
            handle.wait(2)
        assert owner._batch is batch
        assert owner._runtime.lifecycle.active is None
        assert any(
            "Segment rotation failed" in record.getMessage()
            for record in caplog.records
        )

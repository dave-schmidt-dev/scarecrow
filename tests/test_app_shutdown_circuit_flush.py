"""Actual native circuit, flush and terminal batch ownership.

Native invalid-state responses replace idle TUI no-ops. The actual Transcriber
owns no executor; its terminal readiness and the batch's finite deadline prove
shutdown instead of the legacy mocked timeout argument.
"""

from __future__ import annotations

import asyncio
import math
import threading
import time
from unittest.mock import patch

import numpy as np

from scarecrow.native_runtime import CommandName, EventName, RuntimeCommand
from tests._native_runtime_support import _MIC_AMPLITUDE, _SYS_AMPLITUDE, _fake_stt
from tests.native_pipeline_harness import (
    inject_mic_burst,
    inject_sys_burst,
    native_pipeline,
)


def _command(owner, name):
    return owner._runtime.dispatch(RuntimeCommand(name, name.value, {}))


def _speech():
    return np.full(16000, _MIC_AMPLITUDE / 32768, np.float32)


async def test_circuit_breaker_stops_batch_submission() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        transcriber = owner._transcriber
        with patch(
            "scarecrow.transcriber.client.stt_pcm", side_effect=RuntimeError("GPU OOM")
        ):
            for _ in range(3):
                assert (
                    transcriber.transcribe_batch(
                        _speech(), 0, emit_callback=False, max_retries=0
                    )
                    is None
                )
        assert transcriber.consecutive_failures == 3
        owner._runtime.drain_events()
        assert not owner._batch.submit("mic", _speech(), 0)
        assert owner._batch.snapshot.loss.breaker_skips == 1
        warnings = [
            e for e in owner._runtime.drain_events() if e.name is EventName.WARNING
        ]
        assert (
            len(warnings) == 1
            and "Transcription unavailable" in warnings[0].payload["message"]
        )


async def test_cleanup_after_exit_uses_timeout_for_transcriber_shutdown() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        transcriber, batch = owner._transcriber, owner._batch
        with patch.object(
            transcriber, "shutdown", wraps=transcriber.shutdown
        ) as shutdown:
            assert _command(owner, CommandName.STOP).ok
        shutdown.assert_called_once()
        assert not transcriber.is_ready
        outcome = batch._impl._terminal_outcome
        assert outcome.ok and outcome.executor_terminated
        assert math.isfinite(owner._terminal_admitted_deadline)


async def test_cleanup_after_exit_shuts_down_batch_executor() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        batch = owner._batch
        assert batch.submit("mic", _speech(), 0)
        executor = batch._impl._executor
        assert _command(owner, CommandName.STOP).ok
        assert (
            batch._impl._terminal_outcome.ok
            and batch._impl._terminal_outcome.executor_terminated
        )
        assert executor._shutdown and all(not t.is_alive() for t in executor._threads)
        assert batch.snapshot.pending_count == 0


async def test_flush_does_not_lose_audio_when_batch_busy() -> None:
    entered, release = threading.Event(), threading.Event()
    async with native_pipeline(with_runtime=True) as owner:

        def rpc(audio, **kwargs):
            entered.set()
            assert release.wait(3)
            return _fake_stt(audio, **kwargs)

        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=rpc):
            try:
                assert owner._batch.submit("mic", _speech(), 0)
                assert entered.wait(1)
                inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)
                raw = owner.audio_recorder
                size = raw.buffer_seconds
                with patch.object(
                    raw, "drain_buffer_with_spans", wraps=raw.drain_buffer_with_spans
                ) as drain:
                    assert _command(owner, CommandName.FLUSH).ok
                    drain.assert_not_called()
                assert size > 0 and raw.buffer_seconds == size
            finally:
                release.set()


async def test_flush_noop_when_not_recording() -> None:
    async with native_pipeline(with_runtime=True, start=False) as owner:
        result = _command(owner, CommandName.FLUSH)
        assert not result.ok and result.error_code.value == "invalid_state"
        assert owner.audio_recorder is None and owner.session is None


async def test_flush_does_not_block_event_loop() -> None:
    entered, release = threading.Event(), threading.Event()
    async with native_pipeline(with_runtime=True) as owner:
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)

        def rpc(audio, **kwargs):
            entered.set()
            assert release.wait(3)
            return _fake_stt(audio, **kwargs)

        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=rpc):
            try:
                started = time.monotonic()
                assert _command(owner, CommandName.FLUSH).ok
                assert time.monotonic() - started < 0.5
                assert entered.wait(1)
                await asyncio.sleep(0)
                assert not release.is_set() and owner._batch.snapshot.active_count == 1
            finally:
                release.set()


async def test_flush_sys_failure_surfaces_warning() -> None:
    async with native_pipeline(with_runtime=True, sys_audio=True) as owner:
        inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE, silent_chunks=0)
        with patch(
            "scarecrow.transcriber.client.stt_pcm", side_effect=RuntimeError("GPU OOM")
        ):
            assert _command(owner, CommandName.FLUSH).ok
            deadline = time.monotonic() + 2
            while owner._batch.snapshot.pending_count and time.monotonic() < deadline:
                owner._batch.reap()
                await asyncio.sleep(0.01)
            owner._batch.reap()
        warnings = [
            e.payload["message"]
            for e in owner._runtime.drain_events()
            if e.name is EventName.WARNING
        ]
        assert warnings and any(
            "GPU OOM" in w or "transcription failed" in w.lower() for w in warnings
        )


async def test_ignore_batch_results_set_before_wait() -> None:
    entered, release = threading.Event(), threading.Event()
    async with native_pipeline(with_runtime=True) as owner:
        batch, session = owner._batch, owner.session

        def rpc(audio, **kwargs):
            entered.set()
            assert release.wait(3)
            return _fake_stt(audio, **kwargs)

        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=rpc):
            try:
                assert batch.submit("mic", _speech(), 0)
                assert entered.wait(1)
                # The deadline also covers this test's own waits below; on a
                # loaded host 2 s ran out before teardown finished.
                handle = owner._runtime.dispatch_operation(
                    RuntimeCommand(CommandName.STOP), deadline=10
                )
                limit = time.monotonic() + 1
                while (
                    not batch._impl._ignore_batch_results and time.monotonic() < limit
                ):
                    await asyncio.sleep(0.005)
                assert batch._impl._ignore_batch_results
                owner._runtime.drain_events()
                batch.on_result("late result", 0)
                added = owner._runtime.drain_events()
                assert not any(e.name is EventName.TRANSCRIPT for e in added)
                session.force_flush()
                assert "late result" not in session.transcript_path.read_text()
                release.set()
                assert (await asyncio.to_thread(handle.wait, 10)).ok
                assert session._finalized and batch._impl._terminal_outcome.ok
            finally:
                release.set()


async def test_flush_final_batch_handles_transcription_error() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)
        with patch(
            "scarecrow.transcriber.client.stt_pcm", side_effect=RuntimeError("GPU OOM")
        ):
            owner._batch.flush_final(owner.audio_recorder, None, include_ui=True)
        errors = [
            e for e in owner._runtime.drain_events() if e.name is EventName.WARNING
        ]
        assert (
            len(errors) == 1
            and "transcription failed" in errors[0].payload["message"].lower()
        )


async def test_flush_final_batch_handles_sys_transcription_error() -> None:
    async with native_pipeline(with_runtime=True, sys_audio=True) as owner:
        inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE, silent_chunks=0)
        with patch(
            "scarecrow.transcriber.client.stt_pcm", side_effect=RuntimeError("GPU OOM")
        ):
            owner._batch.flush_final(None, owner.sys_capture, include_ui=True)
        errors = [
            e for e in owner._runtime.drain_events() if e.name is EventName.WARNING
        ]
        assert (
            len(errors) == 1
            and "transcription failed" in errors[0].payload["message"].lower()
        )

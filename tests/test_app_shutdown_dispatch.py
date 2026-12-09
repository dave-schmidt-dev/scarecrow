"""Native terminal admission and lifecycle presentation counterparts.

Textual loop/exit timers map to offthread native operation handles; Processing
state publication precedes terminal completion, and durable metrics replace the
TUI shutdown-summary string.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from scarecrow.native_runtime import CommandName, RuntimeCommand, RuntimeState
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import SyntheticInputStream, native_pipeline


@pytest.mark.parametrize("command", [CommandName.STOP, CommandName.DISCARD])
async def test_admitted_tui_terminal_callback_does_not_self_wait(command) -> None:
    async with native_pipeline(with_runtime=True) as owner:
        raw, batch = owner.audio_recorder, owner._batch
        session, transcript = owner.session, owner.session._transcript_file
        handle = owner._runtime.dispatch_operation(RuntimeCommand(command), deadline=1)
        assert (await asyncio.to_thread(handle.wait, 1)).ok
        assert raw.is_durably_closed and batch._impl._terminal_outcome.ok
        assert owner._terminal_done and owner._runtime.lifecycle.active is None
        assert (
            transcript.closed
            and session._transcript_file is None
            and session._finalized
        )


async def test_admitted_tui_callback_runs_on_textual_loop() -> None:
    """Native counterpart: actual source effects leave the caller asyncio loop."""
    async with native_pipeline(with_runtime=True) as owner:
        caller = threading.get_ident()
        observed = []
        actual = owner.audio_recorder._stream.stop

        def stop():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            observed.append((threading.get_ident(), loop))
            return actual()

        with patch.object(owner.audio_recorder._stream, "stop", side_effect=stop):
            handle = owner._runtime.dispatch_operation(
                RuntimeCommand(CommandName.STOP), deadline=1
            )
            assert (await asyncio.to_thread(handle.wait, 1)).ok
        assert (
            len(observed) == 1 and observed[0][0] != caller and observed[0][1] is None
        )


async def test_shutdown_writes_shutting_down_message() -> None:
    """Native exposes Processing before terminal close, replacing TUI copy."""
    entered, release = threading.Event(), threading.Event()
    async with native_pipeline(with_runtime=True) as owner:
        actual = owner.audio_recorder._stream.stop

        def stop():
            entered.set()
            assert release.wait(3)
            return actual()

        with patch.object(owner.audio_recorder._stream, "stop", side_effect=stop):
            try:
                handle = owner._runtime.dispatch_operation(
                    RuntimeCommand(CommandName.STOP), deadline=2
                )
                assert entered.wait(1) and not handle.done
                assert owner._runtime.state is RuntimeState.PROCESSING
                events = owner._runtime.drain_events()
                assert any(
                    e.name.value == "state" and e.payload.get("state") == "processing"
                    for e in events
                )
                assert not any(e.payload.get("message") == "Stopped" for e in events)
                release.set()
                assert (await asyncio.to_thread(handle.wait, 2)).ok
            finally:
                release.set()


async def test_action_quit_does_not_call_exit_immediately() -> None:
    """Native terminal admission returns an unfinished handle without self-wait."""
    entered, release = threading.Event(), threading.Event()
    async with native_pipeline(with_runtime=True) as owner:
        actual = owner.audio_recorder._stream.stop

        def stop():
            entered.set()
            assert release.wait(3)
            return actual()

        with patch.object(owner.audio_recorder._stream, "stop", side_effect=stop):
            try:
                start = time.monotonic()
                handle = owner._runtime.dispatch_operation(
                    RuntimeCommand(CommandName.STOP), deadline=2
                )
                assert time.monotonic() - start < 0.5
                assert (
                    entered.wait(1) and not handle.done and not owner.session._finalized
                )
                release.set()
                assert (await asyncio.to_thread(handle.wait, 2)).ok
            finally:
                release.set()


async def test_deferred_quit_exits_without_blocking_on_cleanup() -> None:
    """Native caller asyncio loop remains runnable while real cleanup waits."""
    entered, release = threading.Event(), threading.Event()
    async with native_pipeline(with_runtime=True) as owner:
        actual = owner.audio_recorder._stream.stop

        def stop():
            entered.set()
            assert release.wait(3)
            return actual()

        with patch.object(owner.audio_recorder._stream, "stop", side_effect=stop):
            try:
                handle = owner._runtime.dispatch_operation(
                    RuntimeCommand(CommandName.STOP), deadline=2
                )
                assert entered.wait(1)
                await asyncio.sleep(0)
                assert not handle.done and not release.is_set()
                release.set()
                assert (await asyncio.to_thread(handle.wait, 2)).ok
            finally:
                release.set()


async def test_shutdown_summary_contains_metrics() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        session = owner.session
        owner._started_at -= 125
        owner._on_batch_transcript(" ".join(["word"] * 42), 0)
        assert owner._runtime.dispatch(RuntimeCommand(CommandName.STOP)).ok
        metrics = [
            e
            for e in _read_jsonl(session.transcript_path)
            if e.get("type") == "session_metrics"
        ]
        assert (
            len(metrics) == 1
            and metrics[0]["elapsed"] == 125
            and metrics[0]["word_count"] == 42
        )
        assert session._finalized


async def test_start_recording_unwinds_recorder_when_recorder_start_fails(
    tmp_path: Path,
) -> None:
    streams = []
    actual_start = SyntheticInputStream.start

    def fail(stream):
        streams.append(stream)
        if stream.dtype == "int16":
            raise RuntimeError("mic unavailable")
        return actual_start(stream)

    async with native_pipeline(
        with_runtime=True, start=False, recordings_dir=tmp_path
    ) as owner:
        with patch.object(SyntheticInputStream, "start", new=fail):
            result = owner._runtime.dispatch(
                RuntimeCommand(
                    CommandName.START, payload={"name": "2026-01-01_00-00-00"}
                )
            )
        assert not result.ok and "mic unavailable" in result.error
        assert (
            owner.audio_recorder is None
            and owner.session is None
            and not owner._recording
        )
        assert owner._runtime.state is RuntimeState.ERROR
        assert len(streams) == 1 and streams[0].closed and streams[0].close_count == 1
        assert not (tmp_path / "2026-01-01_00-00-00" / ".active").exists()

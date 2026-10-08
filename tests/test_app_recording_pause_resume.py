"""Actual native device faults, force flush and mic-independent sys controls."""

from __future__ import annotations

from unittest.mock import patch

from scarecrow.native_runtime import CommandName, RuntimeCommand, RuntimeState
from tests._native_runtime_support import (
    _MIC_AMPLITUDE,
    _MIC_TEXT,
    _SYS_AMPLITUDE,
    _SYS_TEXT,
)
from tests.native_pipeline_harness import (
    inject_mic_burst,
    inject_sys_burst,
    is_transcript,
    native_pipeline,
    wait_for_event,
)


def _command(owner, command):
    return owner._runtime.dispatch(RuntimeCommand(command, command.value, {}))


def _retire_raw(owner):
    """Model the original absent raw slot only after its actual durable close.

    The aggregate remains the native far producer. This fixture does not
    claim that initial native startup tolerates a failed raw construction.
    """
    recorder = owner.audio_recorder
    recorder.stop()
    assert recorder.is_durably_closed and recorder._writer_thread is None
    owner._audio_recorder = None
    owner._sync_resource_projection()
    assert owner.resource_view.mic is None


async def test_pause_handles_stream_stop_failure() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        assert owner._runtime.state is RuntimeState.RECORDING
        with patch.object(
            owner.audio_recorder._stream,
            "stop",
            side_effect=OSError("device disconnected"),
        ):
            assert _command(owner, CommandName.PAUSE).ok
        assert owner._runtime.state is RuntimeState.PAUSED
        assert owner.audio_recorder.is_paused


async def test_resume_handles_stream_start_failure() -> None:
    """A native failed response replaces the TUI's swallowed exception."""
    async with native_pipeline(with_runtime=True) as owner:
        assert _command(owner, CommandName.PAUSE).ok
        assert owner._runtime.state is RuntimeState.PAUSED
        with patch.object(
            owner.audio_recorder._stream, "start", side_effect=OSError("device gone")
        ):
            response = _command(owner, CommandName.RESUME)
        assert not response.ok and "device gone" in response.error
        assert owner._runtime.state is RuntimeState.ERROR
        # Existing owner intent transitions before the failed hardware call.
        assert not owner._paused and owner._recording
        assert not owner.audio_recorder._stream.active


async def test_pause_flushes_remaining_audio_buffer() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        recorder = owner.audio_recorder
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)
        assert recorder.buffer_seconds > 0
        with patch.object(
            recorder, "drain_buffer_with_spans", wraps=recorder.drain_buffer_with_spans
        ) as drain:
            assert _command(owner, CommandName.PAUSE).ok
            event = await wait_for_event(owner, is_transcript("mic"))
        assert owner._runtime.state is RuntimeState.PAUSED
        drain.assert_called()
        assert recorder.buffer_seconds == 0
        assert event is not None and event["text"] == _MIC_TEXT


async def test_pause_drains_and_pauses_sys_when_mic_absent() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        system = owner.sys_capture
        inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE, silent_chunks=0)
        _retire_raw(owner)
        with (
            patch.object(
                system, "drain_buffer_with_spans", wraps=system.drain_buffer_with_spans
            ) as drain,
            patch.object(system, "pause", wraps=system.pause) as pause,
        ):
            assert _command(owner, CommandName.PAUSE).ok
            event = await wait_for_event(owner, is_transcript("sys"))
        assert owner._runtime.state is RuntimeState.PAUSED
        drain.assert_called()
        pause.assert_called_once()
        assert system._paused and system.buffer_seconds == 0
        assert event is not None and event["text"] == _SYS_TEXT


async def test_resume_resumes_sys_when_mic_absent() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert _command(owner, CommandName.PAUSE).ok
        assert owner._runtime.state is RuntimeState.PAUSED
        _retire_raw(owner)
        system = owner.sys_capture
        with patch.object(system, "resume", wraps=system.resume) as resume:
            assert _command(owner, CommandName.RESUME).ok
        assert owner._runtime.state is RuntimeState.RECORDING
        resume.assert_called_once()
        assert not system._paused
        inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE)
        event = await wait_for_event(owner, is_transcript("sys"))
        assert event is not None and event["text"] == _SYS_TEXT

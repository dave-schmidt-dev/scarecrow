"""Native bounded publication, FIFO dedup, commands and persisted text flow."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from scarecrow.native_runtime import CommandName, RuntimeCommand, RuntimeState
from tests._native_runtime_support import _MIC_AMPLITUDE, _MIC_TEXT, _fake_stt
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import (
    inject_mic_burst,
    is_transcript,
    native_pipeline,
    wait_for_event,
)


def _command(owner, name, **payload):
    return owner._runtime.dispatch(RuntimeCommand(name, name.value, payload))


async def test_grid_pruned_to_max_buckets() -> None:
    """Presentation: bounded native event publication replaces TUI bucket cap."""
    async with native_pipeline(with_runtime=True) as owner:
        runtime = owner._runtime
        runtime.drain_events()
        cap = runtime.events.capacity
        for index in range(cap + 50):
            owner._on_batch_transcript(f"line {index}", index * 5)
        assert len(runtime.events) <= cap
        events = runtime.drain_events()
        transcripts = [event for event in events if event.name.value == "transcript"]
        assert transcripts[-1].payload["text"] == f"line {cap + 49}"
        assert runtime.events.dropped >= 50
        owner.session.force_flush()
        assert (
            len(
                [
                    e
                    for e in _read_jsonl(owner.session.transcript_path)
                    if e.get("type") == "transcript"
                ]
            )
            == cap + 50
        )


async def test_record_transcript_dedup_evicts_oldest_key_first(tmp_path: Path) -> None:
    async with native_pipeline(with_runtime=True) as owner:
        keys = [("mic", 0, f"text {index}") for index in range(201)]
        for _source, elapsed, text in keys:
            owner._on_batch_transcript(text, elapsed)
        assert len(owner._recorded_keys) == 200
        assert keys[0] not in owner._recorded_keys
        for key in keys[1:]:
            assert key in owner._recorded_keys
        owner._on_batch_transcript(keys[-1][2], 0)
        owner.session.force_flush()
        assert (
            len(
                [
                    e
                    for e in _read_jsonl(owner.session.transcript_path)
                    if e.get("type") == "transcript"
                ]
            )
            == 201
        )


async def test_on_unmount_noop_when_executor_already_cleaned() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        recorder, stream = owner.audio_recorder, owner.audio_recorder._stream
        assert _command(owner, CommandName.STOP).ok
        owner._runtime.shutdown()
        owner._runtime.shutdown()
        assert stream.stop_count == stream.close_count == 1
        assert recorder.is_durably_closed and recorder._writer_thread is None


async def test_end_to_end_recording_session_text_appears_in_view() -> None:
    """Persisted text precedes bounded real native transcript publication."""
    async with native_pipeline(with_runtime=True) as owner:
        assert owner._runtime.state is RuntimeState.RECORDING
        text = "hello from the batch transcriber"
        runtime = owner._runtime
        publish = runtime.emit_transcript
        entered, release = threading.Event(), threading.Event()

        def held_publication(value, **kwargs):
            if value == text and kwargs.get("source") == "mic":
                entered.set()
                if not release.wait(5.0):
                    raise TimeoutError("synthetic publication barrier was not released")
            return publish(value, **kwargs)

        def matching(event):
            return (
                event.name.value == "transcript"
                and event.payload.get("text") == text
                and event.payload.get("source") == "mic"
            )

        with (
            patch(
                "scarecrow.transcriber.client.stt_pcm",
                side_effect=lambda audio, **kwargs: {
                    "text": text
                    if _fake_stt(audio, **kwargs)["text"] == _MIC_TEXT
                    else ""
                },
            ),
            patch.object(runtime, "emit_transcript", side_effect=held_publication),
        ):
            try:
                inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
                event = await wait_for_event(owner, is_transcript("mic"))
                assert event is not None and event["text"] == text
                async with asyncio.timeout(2.0):
                    while not entered.is_set():
                        await asyncio.sleep(0.01)
                # Negative control: the old immediate assertion fails while
                # the real callback has persisted text but cannot publish yet.
                with pytest.raises(AssertionError):
                    assert any(matching(event) for event in runtime.drain_events())
            finally:
                release.set()
            events = []
            async with asyncio.timeout(2.0):
                while not any(matching(event) for event in events):
                    events.extend(runtime.drain_events())
                    if not any(matching(event) for event in events):
                        await asyncio.sleep(0.01)
            assert any(matching(event) for event in events)


async def test_end_to_end_session_append_event_called() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        assert owner._runtime.state is RuntimeState.RECORDING
        text = "verified sentence text"
        with patch(
            "scarecrow.transcriber.client.stt_pcm",
            side_effect=lambda audio, **kwargs: {
                "text": text if _fake_stt(audio, **kwargs)["text"] == _MIC_TEXT else ""
            },
        ):
            inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
            event = await wait_for_event(owner, is_transcript("mic"))
        assert event is not None and event["text"] == text
        assert any(
            event.get("text") == text
            for event in _read_jsonl(owner.session.transcript_path)
        )


async def test_action_pause_from_idle_is_noop() -> None:
    """Native protocol error preserves IDLE and makes no resource effect."""
    async with native_pipeline(with_runtime=True, start=False) as owner:
        assert owner._runtime.state is RuntimeState.IDLE
        response = _command(owner, CommandName.PAUSE)
        assert not response.ok and response.error_code.value == "invalid_state"
        assert owner._runtime.state is RuntimeState.IDLE
        assert owner.session is None and owner.audio_recorder is None


async def test_double_start_is_idempotent() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        first_session, first_recorder = owner.session, owner.audio_recorder
        stream = first_recorder._stream
        response = _command(owner, CommandName.START)
        assert not response.ok and response.error_code.value == "busy"
        assert "already active" in response.error
        assert owner.session is first_session and owner.audio_recorder is first_recorder
        assert owner._runtime.state is RuntimeState.RECORDING
        assert stream.start_count == 1 and not stream.closed


async def test_rapid_pause_resume_no_exceptions() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        assert owner._runtime.state is RuntimeState.RECORDING
        for command in (CommandName.PAUSE, CommandName.RESUME, CommandName.PAUSE):
            assert _command(owner, command).ok
        assert owner._runtime.state is RuntimeState.PAUSED


async def test_rapid_pause_resume_state_sequence() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        assert owner._runtime.state is RuntimeState.RECORDING
        for command, state in (
            (CommandName.PAUSE, RuntimeState.PAUSED),
            (CommandName.RESUME, RuntimeState.RECORDING),
            (CommandName.PAUSE, RuntimeState.PAUSED),
        ):
            assert _command(owner, command).ok
            assert owner._runtime.state is state
            assert owner.audio_recorder.is_paused is (state is RuntimeState.PAUSED)


async def test_flush_command_drains_buffer() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        recorder, transcriber = owner.audio_recorder, owner._transcriber
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)
        with (
            patch.object(
                recorder,
                "drain_buffer_with_spans",
                wraps=recorder.drain_buffer_with_spans,
            ) as drain,
            patch.object(
                transcriber, "transcribe_batch", wraps=transcriber.transcribe_batch
            ) as transcribe,
        ):
            assert _command(owner, CommandName.FLUSH).ok
            event = await wait_for_event(owner, is_transcript("mic"))
        drain.assert_called_once()
        transcribe.assert_called_once()
        assert event is not None and recorder.buffer_seconds == 0

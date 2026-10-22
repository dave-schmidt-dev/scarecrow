"""Native command/state/persistence counterparts of the original app tests.

InfoBar existence and transcript pane labels were Textual presentation only.
Keyboard bindings retire; their recording operations retain the original names.
"""

from __future__ import annotations

import logging
from unittest.mock import patch

import numpy as np

from scarecrow.native_runtime import EventName, RuntimeState
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import _bounded_wait, native_pipeline


def command(owner, name, **payload):
    return owner._runtime.dispatch(
        {"command": name, "request_id": name, "payload": payload}
    )


async def test_app_launches():
    async with native_pipeline(with_runtime=True, start=False) as owner:
        assert owner._runtime.accepting
        assert owner.session is None


async def test_initial_state_without_transcriber_is_idle():
    async with native_pipeline(with_runtime=True, start=False) as owner:
        assert owner._runtime.state is RuntimeState.IDLE
        assert owner._transcriber is None and owner.session is None


async def test_info_bar_shows_recording():
    async with native_pipeline(with_runtime=True) as owner:
        assert owner._runtime.state is RuntimeState.RECORDING
        assert command(owner, "status").state is RuntimeState.RECORDING


async def test_word_count_increments():
    async with native_pipeline(with_runtime=True) as owner:
        owner._on_batch_transcript("hello world test", source="mic", batch_elapsed=0)
        owner.session.force_flush()
        assert owner.word_count == 3
        assert any(
            e.get("text") == "hello world test"
            for e in _read_jsonl(owner.session.transcript_path)
        )
        owner.poll()
        assert any(
            e.name is EventName.METER and e.payload["word_count"] == 3
            for e in owner._runtime.drain_events()
        )


async def test_enter_starts_recording():
    async with native_pipeline(with_runtime=True, start=False) as owner:
        assert command(owner, "start").ok
        assert owner._runtime.state is RuntimeState.RECORDING
        assert owner.session.active_marker_path.exists()


async def test_press_p_during_recording_pauses():
    async with native_pipeline(with_runtime=True) as owner:
        assert command(owner, "pause").ok
        assert (
            owner._runtime.state is RuntimeState.PAUSED
            and owner.audio_recorder.is_paused
        )


async def test_press_p_during_paused_resumes():
    async with native_pipeline(with_runtime=True) as owner:
        assert command(owner, "pause").ok
        assert command(owner, "resume").ok
        assert (
            owner._runtime.state is RuntimeState.RECORDING
            and not owner.audio_recorder.is_paused
        )


async def test_timer_starts_on_auto_record():
    async with native_pipeline(with_runtime=True) as owner:
        owner._started_at -= 2
        owner.poll()
        assert owner.elapsed >= 1


async def test_timer_keeps_running_when_paused():
    """Former display-clock policy: native active elapsed freezes, wall anchor stays."""
    async with native_pipeline(with_runtime=True) as owner:
        owner._started_at -= 2
        owner.poll()
        anchor = command(owner, "status").payload["started_at"]
        assert command(owner, "pause").ok
        elapsed = owner.elapsed
        with patch(
            "scarecrow.capture_executor.core.time.monotonic",
            return_value=owner._started_at + 20,
        ):
            assert owner.elapsed == elapsed
            assert command(owner, "status").payload["started_at"] == anchor
        assert command(owner, "resume").ok
        assert command(owner, "status").payload["started_at"] == anchor


async def test_press_q_exits():
    async with native_pipeline(with_runtime=True) as owner:
        recorder = owner.audio_recorder
        owner._runtime.shutdown()
        assert not owner._runtime.accepting
        assert recorder.is_durably_closed and recorder._writer_thread is None


async def test_transcriber_error_surfaces_in_ui(caplog):
    """Actual neural failure logs ERROR and publishes native WARNING, with no text."""
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        owner._runtime.drain_events()
        with (
            patch(
                "scarecrow.transcriber.client.stt_pcm",
                side_effect=RuntimeError("Batch transcription failed."),
            ),
            caplog.at_level(logging.ERROR),
        ):
            owner.audio_recorder._stream.feed(np.full((48000, 1), 5000, np.int16))
            assert command(owner, "flush").ok
            _bounded_wait(
                lambda: all(f.done() for f in owner._batch.snapshot.pending_futures),
                "failed neural job",
            )
            owner.poll()
        events = owner._runtime.drain_events()
        assert any(
            e.name is EventName.WARNING
            and "missed some audio" in str(e.payload)
            and e.payload.get("code") == "transcription_gap"
            for e in events
        )
        assert any(
            r.levelno >= logging.ERROR
            and "Batch transcription failed" in r.getMessage()
            for r in caplog.records
        )
        owner.session.force_flush()
        assert not any(
            e.get("type") == "transcript"
            for e in _read_jsonl(owner.session.transcript_path)
        )


async def test_tui_runtime_capture_adapter_wires_recording_time_controls():
    async with native_pipeline(with_runtime=True, sys_audio=True) as owner:
        assert command(owner, "task", text="Send recap", source="native").ok
        assert command(owner, "flush").ok
        assert command(owner, "mute", source="mic", muted=True).ok
        assert command(owner, "gain", source="sys", preset="high").ok
        owner.session.force_flush()
        notes = [
            e
            for e in _read_jsonl(owner.session.transcript_path)
            if e.get("type") == "note"
        ]
        assert notes[-1]["tag"] == "TASK" and notes[-1]["source"] == "native"
        assert owner._mic_muted and owner._cfg.SYS_GAIN == 2.0
        assert command(owner, "input_devices").ok
        previous = owner.audio_recorder
        switched = command(owner, "switch_input", device_id=0)
        assert switched.ok and switched.payload["result"]["device_id"] == 0
        assert owner.audio_recorder is not previous and previous.is_durably_closed


async def test_tui_runtime_input_inventory_uses_live_devices():
    async with native_pipeline(with_runtime=True) as owner:
        response = command(owner, "input_devices")
        assert response.ok
        assert owner.input_devices()["devices"][0]["name"] == "Synthetic PCM"


async def test_tui_runtime_mute_while_paused_updates_policy_without_action():
    async with native_pipeline(with_runtime=True) as owner:
        assert command(owner, "mute", source="mic", muted=True).ok
        assert command(owner, "pause").ok
        stream = owner.audio_recorder._stream
        count = stream.start_count
        assert command(owner, "mute", source="mic", muted=False).ok
        assert not owner._mic_muted and owner.audio_recorder.is_paused
        assert (
            stream.start_count == count and owner._runtime.state is RuntimeState.PAUSED
        )

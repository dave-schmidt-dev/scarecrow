"""Native state/status telemetry; Textual containers and status chips retire.

Grid/palette, countdown chip/tick, glyphs and terminal widths have no native
presentation counterpart. Busy warnings retain visibility without inventing a
native daemon-busy counter. Session bytes and recording meters remain real.
"""

from __future__ import annotations

from unittest.mock import patch

import numpy as np

from scarecrow import config
from scarecrow.native_runtime import EventName, RuntimeState
from scarecrow.shutdown import _format_elapsed
from scarecrow.transcriber import client
from tests.native_pipeline_harness import (
    _bounded_wait,
    inject_sys_burst,
    native_pipeline,
)
from tests.test_app import command


def meter(owner):
    owner.poll()
    events = [e for e in owner._runtime.drain_events() if e.name is EventName.METER]
    assert events
    return events[-1]


def busy_tick(owner):
    owner.audio_recorder._stream.feed(np.full((48000, 1), 5000, np.int16))
    assert command(owner, "flush").ok
    _bounded_wait(
        lambda: all(f.done() for f in owner._batch.snapshot.pending_futures),
        "Busy tick completion",
    )
    owner.poll()
    return owner._runtime.drain_events()


async def test_mounting_app_never_writes_to_real_recordings(tmp_path):
    from pathlib import Path

    real = (Path.home() / "recordings").resolve()
    assert config.config.DEFAULT_RECORDINGS_DIR.resolve() != real
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        directory = owner.session.session_dir.resolve()
        assert real not in directory.parents
        assert tmp_path.resolve() in directory.parents
        assert owner.session.active_marker_path.exists()


async def test_info_bar_renders_idle_state():
    async with native_pipeline(with_runtime=True, start=False) as owner:
        response = command(owner, "status")
        assert response.ok and response.state is RuntimeState.IDLE
        assert owner.elapsed == owner.word_count == 0
        assert _format_elapsed(owner.elapsed) == "00:00:00"


async def test_info_bar_renders_word_count():
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        owner._on_batch_transcript(
            " ".join(["word"] * 42), source="mic", batch_elapsed=0
        )
        event = meter(owner)
        assert owner.word_count == event.payload["word_count"] == 42


async def test_info_bar_renders_elapsed_time():
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        owner._started_at -= 3661
        event = meter(owner)
        assert _format_elapsed(int(event.payload["elapsed"])) == "01:01:01"


async def test_info_bar_renders_recording_state_label():
    async with native_pipeline(with_runtime=True) as owner:
        assert owner._runtime.state is RuntimeState.RECORDING
        assert any(
            e.name is EventName.STATE and e.state is RuntimeState.RECORDING
            for e in owner._runtime.drain_events()
        )


async def test_info_bar_renders_paused_state_label():
    async with native_pipeline(with_runtime=True) as owner:
        assert command(owner, "pause").ok
        assert owner._runtime.state is RuntimeState.PAUSED
        assert any(
            e.name is EventName.STATE and e.state is RuntimeState.PAUSED
            for e in owner._runtime.drain_events()
        )


async def test_info_bar_peak_level_renders():
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        owner.audio_recorder._stream.feed(np.full((4800, 1), 16384, np.int16))
        event = meter(owner)
        assert event.payload["mic"] == 0.5
        assert owner.audio_recorder.has_received_callback


async def test_info_bar_hides_busy_indicator_by_default():
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        assert not any(
            e.name is EventName.WARNING
            and ("busy" in str(e.payload).lower() or "queued" in str(e.payload).lower())
            for e in owner._runtime.drain_events()
        )
        assert owner._transcriber.consecutive_failures == 0


async def test_info_bar_shows_busy_indicator_after_skip():
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        owner._runtime.drain_events()
        warnings = []
        with patch(
            "scarecrow.transcriber.client.stt_pcm",
            side_effect=client.Busy("synthetic busy"),
        ):
            for _ in range(3):
                warnings.extend(
                    e
                    for e in busy_tick(owner)
                    if e.name is EventName.WARNING and "queued" in str(e.payload)
                )
        assert len(warnings) == 3
        assert owner._transcriber.consecutive_failures == 0


async def test_daemon_busy_tick_is_visible_in_info_bar():
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        owner._runtime.drain_events()
        with patch(
            "scarecrow.transcriber.client.stt_pcm",
            side_effect=client.Busy("synthetic busy"),
        ):
            events = busy_tick(owner)
        assert any(
            e.name is EventName.WARNING and "mic transcription queued" in str(e.payload)
            for e in events
        )
        assert owner._transcriber.consecutive_failures == 0


async def test_sync_info_bar_wires_app_state_through_method():
    async with native_pipeline(with_runtime=True, sys_audio=True) as owner:
        owner._started_at -= 321
        owner._on_batch_transcript(
            " ".join(["word"] * 55), source="mic", batch_elapsed=0
        )
        owner.audio_recorder._stream.feed(np.full((4800, 1), 13763, np.int16))
        inject_sys_burst(owner, amplitude=7864, loud_chunks=1, silent_chunks=0)
        event = meter(owner)
        assert event.state is RuntimeState.RECORDING
        assert (
            int(event.payload["elapsed"]) == 321 and event.payload["word_count"] == 55
        )
        assert (
            0.41 < event.payload["mic"] < 0.43 and 0.23 < event.payload["system"] < 0.25
        )
        assert command(owner, "mute", source="mic", muted=True).ok
        assert command(owner, "mute", source="sys", muted=True).ok
        snapshot = owner.capture_controls_snapshot()
        assert snapshot["mute"]["mic"]["applied"] is True
        assert snapshot["mute"]["sys"]["applied"] is True
        owner._runtime_status("wired", error=True)
        assert any(
            e.name is EventName.ERROR and e.payload["message"] == "wired"
            for e in owner._runtime.drain_events()
        )

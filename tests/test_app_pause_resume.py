"""Mid-utterance conservation through actual native PAUSE/RESUME commands."""

from __future__ import annotations

import asyncio
import time

from scarecrow.native_runtime import CommandName, RuntimeCommand, RuntimeState
from tests._native_runtime_support import (
    _MIC_AMPLITUDE,
    _MIC_TEXT,
    _SYS_AMPLITUDE,
    _SYS_TEXT,
)
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import (
    inject_mic_burst,
    inject_sys_burst,
    is_transcript,
    native_pipeline,
    wait_for_event,
)


async def _wait_for_transcript_count(owner, source, *, count, timeout):
    """Count persisted completions; an earlier event cannot satisfy resume."""
    deadline = time.monotonic() + timeout
    while True:
        owner.poll()
        owner.session.force_flush()
        matches = [
            event
            for event in _read_jsonl(owner.session.transcript_path)
            if is_transcript(source)(event)
        ]
        if len(matches) >= count or time.monotonic() >= deadline:
            return matches
        await asyncio.sleep(0.01)


async def test_pause_mid_utterance_then_resume_both_panes() -> None:
    """Native state and source-tagged persisted events replace TUI pane state."""
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        runtime = owner._runtime
        assert runtime.state is RuntimeState.RECORDING
        inject_mic_burst(
            owner, amplitude=_MIC_AMPLITUDE, loud_chunks=5, silent_chunks=0
        )
        inject_sys_burst(
            owner, amplitude=_SYS_AMPLITUDE, loud_chunks=10, silent_chunks=0
        )
        owner._started_at -= 5.0
        assert owner.elapsed >= 5
        owner.poll()
        assert runtime.dispatch(RuntimeCommand(CommandName.PAUSE, "pause", {})).ok
        assert runtime.state is RuntimeState.PAUSED
        pre_pause_mic = await wait_for_event(owner, is_transcript("mic"))
        pre_pause_sys = await wait_for_event(owner, is_transcript("sys"))
        assert pre_pause_mic is not None, "In-flight mic audio was not force-flushed"
        assert pre_pause_sys is not None, "In-flight sys audio was not force-flushed"
        assert pre_pause_mic["text"] == _MIC_TEXT
        assert pre_pause_sys["text"] == _SYS_TEXT
        assert runtime.dispatch(RuntimeCommand(CommandName.RESUME, "resume", {})).ok
        assert runtime.state is RuntimeState.RECORDING
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
        inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE)
        owner.poll()
        mic_events = await _wait_for_transcript_count(owner, "mic", count=2, timeout=2)
        sys_events = await _wait_for_transcript_count(owner, "sys", count=2, timeout=2)
        assert len(mic_events) == 2, mic_events
        assert len(sys_events) == 2, sys_events
        assert mic_events[-1]["text"] == _MIC_TEXT
        assert sys_events[-1]["text"] == _SYS_TEXT

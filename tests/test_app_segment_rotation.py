"""Actual admitted native rotation conserves source-tagged persisted PCM text."""

from __future__ import annotations

from scarecrow.native_runtime import RuntimeState
from tests._native_runtime_support import (
    _MIC_AMPLITUDE,
    _MIC_TEXT,
    _SYS_AMPLITUDE,
    _SYS_TEXT,
)
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import (
    SyntheticInputStream,
    inject_mic_burst,
    is_transcript,
    native_pipeline,
    wait_for_event,
)

_SEG_DURATION = 2


async def test_segment_rotation_transcript_spans_boundary_no_loss(monkeypatch) -> None:
    async with native_pipeline(with_runtime=True) as owner:
        assert owner._runtime.state is RuntimeState.RECORDING
        monkeypatch.setattr(owner._cfg, "SEGMENT_DURATION_SECONDS", _SEG_DURATION)
        old, stream = owner.audio_recorder, owner.audio_recorder._stream
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
        pre_event = await wait_for_event(owner, is_transcript("mic"))
        assert pre_event is not None and pre_event["text"] == _MIC_TEXT
        start_segment = owner._segment
        assert owner._runtime.lifecycle.active is None
        owner.poll(elapsed=_SEG_DURATION)
        assert owner._runtime.lifecycle.active is None
        assert owner._segment == start_segment + 1
        fresh = owner.audio_recorder
        assert fresh is not None and fresh is not old
        # Synthetic hardware only; the production recorder start/stop/writer
        # lifecycle runs on both original and replacement resources.
        assert isinstance(stream, SyntheticInputStream)
        assert isinstance(fresh._stream, SyntheticInputStream)
        assert stream.closed and stream.stop_count == stream.close_count == 1
        assert old.is_durably_closed and old._writer_thread is None
        assert fresh._stream.active and fresh._stream.start_count == 1
        inject_mic_burst(owner, amplitude=_SYS_AMPLITUDE)
        owner.poll(elapsed=_SEG_DURATION + 1)
        post_event = await wait_for_event(
            owner,
            lambda event: (
                is_transcript("mic")(event) and event.get("text") == _SYS_TEXT
            ),
        )
        assert post_event is not None and post_event["source"] == "mic"
        owner.session.force_flush()
        events = _read_jsonl(owner.session.transcript_path)
        transcripts = [event for event in events if event["type"] == "transcript"]
        boundaries = [event for event in events if event["type"] == "segment_boundary"]
        assert len(transcripts) == 2
        assert len(boundaries) == 1
        assert boundaries[0]["segment"] == start_segment
        assert (
            events.index(transcripts[0])
            < events.index(boundaries[0])
            < events.index(transcripts[1])
        )
        assert transcripts[0]["text"] == _MIC_TEXT
        assert transcripts[1]["text"] == _SYS_TEXT

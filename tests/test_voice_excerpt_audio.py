"""Cooperative synthetic decode cancellation closes source handles."""

import threading

import numpy as np
import pytest
import soundfile as sf

from scarecrow.voice_excerpt_audio import decode_source_span


@pytest.mark.parametrize("stage", ["before", "after"])
def test_cooperative_decode_cancellation_closes_handle(tmp_path, monkeypatch, stage):
    path = tmp_path / "synthetic.flac"
    sf.write(path, np.linspace(-0.2, 0.2, 200, dtype=np.float32), 16000, format="FLAC")
    original = sf.SoundFile.read
    handles, cancelled = [], threading.Event()

    def read(source, *args, **kwargs):
        handles.append(source)
        value = original(source, *args, **kwargs)
        cancelled.set()
        return value

    def check():
        if stage == "before" or cancelled.is_set():
            raise InterruptedError("synthetic cancel")

    monkeypatch.setattr(sf.SoundFile, "read", read)
    with pytest.raises(InterruptedError, match="synthetic cancel"):
        decode_source_span(path, start_frame=17, frame_count=100, check=check)
    assert len(handles) == (stage == "after")
    assert all(handle.closed for handle in handles)


def test_runtime_cancel_during_bounded_read_discards_pcm_and_closes_source(
    tmp_path, monkeypatch
):
    from scarecrow.runtime_protocol import CommandName, RuntimeErrorCode
    from tests.test_voice_clip_transport import fixture_runtime, response, send

    runtime, payload, _, _ = fixture_runtime(tmp_path)
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    original_read, original_close = sf.SoundFile.read, sf.SoundFile.close
    handles = []

    def read(source, *args, **kwargs):
        handles.append(source)
        entered.set()
        assert release.wait(2)
        return original_read(source, *args, **kwargs)

    def close(source):
        result = original_close(source)
        if source in handles:
            closed.set()
        return result

    monkeypatch.setattr(sf.SoundFile, "read", read)
    monkeypatch.setattr(sf.SoundFile, "close", close)
    try:
        handle = send(runtime, CommandName.VOICE_CLIP_OPEN, payload)
        assert entered.wait(1)
        cancel = send(
            runtime,
            CommandName.VOICE_CLIP_CANCEL,
            {"clip_request_id": "open"},
            "cancel",
        )
        assert cancel.done and response(cancel).ok
        assert response(handle).error_code == RuntimeErrorCode.STALE
        release.set()
        assert closed.wait(1) and all(source.closed for source in handles)
        assert runtime._default_voice_clip_owner._producer is None
    finally:
        release.set()
        runtime.shutdown()

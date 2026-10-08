"""Actual native drain boundaries preserve system-before-microphone FIFO."""

from __future__ import annotations

import asyncio
import threading
import time
from unittest.mock import patch

import numpy as np

from scarecrow.capture_lifecycle import OperationKind
from tests._native_runtime_support import _fake_stt
from tests.native_pipeline_harness import _settle_aec, native_pipeline


def _seed(owner, *, silence=True):
    levels = [1] * 10 + ([0] * 13 if silence else [])
    for level in levels:
        owner.audio_recorder._stream.feed(np.full((4800, 1), level * 8000, np.int16))
        pcm = np.zeros((4800, 2), np.float32)
        pcm[:, 0], pcm[:, 1] = level * 8000 / 32768, level * 16000 / 32768
        owner.aec_capture._stream.feed(pcm)
        _settle_aec(owner)


def _observe(owner):
    submitted = []
    owner._batch._impl._bindings.on_submit = lambda source, _audio, _elapsed: (
        submitted.append(source)
    )
    return submitted


async def _until(predicate):
    deadline = time.monotonic() + 2
    while not predicate():
        assert time.monotonic() < deadline
        await asyncio.sleep(0.005)


def _rotate(owner):
    return owner._runtime.dispatch_capture_operation(
        OperationKind.ROTATION,
        lambda token: owner._rotate_segment_transaction(65, token=token),
    )


async def test_rotate_segment_submits_sys_before_mic():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        order = _observe(owner)
        _seed(owner, silence=False)
        old_raw, old_sys = owner.audio_recorder, owner.sys_capture
        assert _rotate(owner).wait(2).ok
        assert order == ["sys", "mic"]
        assert old_raw.is_durably_closed and old_sys.is_durably_closed
        assert owner._segment == 2


async def test_pause_submits_sys_before_mic():
    async with native_pipeline(sys_audio=True) as owner:
        order = _observe(owner)
        _seed(owner, silence=False)
        owner.pause()
        owner._join_pause_drain_locked()
        assert owner._paused
        assert order == ["sys", "mic"]


async def test_pause_still_submits_sys_when_mic_slot_busy():
    async with native_pipeline(sys_audio=True) as owner:
        order = _observe(owner)
        entered, release = threading.Event(), threading.Event()

        def rpc(audio, **kwargs):
            entered.set()
            assert release.wait(2)
            return _fake_stt(audio, **kwargs)

        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=rpc):
            try:
                assert owner._batch.submit("mic", np.full(16000, 0.244, np.float32), 0)
                assert entered.wait(1)
                original = owner._batch._impl._jobs.source_future("mic")
                order.clear()
                _seed(owner, silence=False)
                with patch.object(
                    owner.sys_capture,
                    "drain_buffer_with_spans",
                    wraps=owner.sys_capture.drain_buffer_with_spans,
                ) as drain:
                    owner.pause()
                    owner._join_pause_drain_locked()
                    assert "sys" in order
                    drain.assert_called()
                assert owner._batch.snapshot.sys_busy and owner._batch.snapshot.mic_busy
                assert owner._batch._impl._jobs.source_future("mic") is original
            finally:
                release.set()
                await _until(lambda: owner._batch.snapshot.active_count == 0)


async def test_vad_poll_submits_sys_before_mic():
    async with native_pipeline(sys_audio=True) as owner:
        order = _observe(owner)
        _seed(owner)
        owner.poll(2)
        assert order == ["sys", "mic"]


async def test_handle_flush_submits_sys_before_mic():
    async with native_pipeline(sys_audio=True) as owner:
        order = _observe(owner)
        _seed(owner, silence=False)
        owner.force_flush()
        assert order == ["sys", "mic"]


async def test_rotate_segment_reap_busy_mic_slot_during_rotation():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        order = _observe(owner)
        entered, release = threading.Event(), threading.Event()

        def rpc(audio, **kwargs):
            entered.set()
            assert release.wait(2)
            return _fake_stt(audio, **kwargs)

        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=rpc):
            try:
                assert owner._batch.submit("mic", np.full(16000, 0.244, np.float32), 0)
                assert entered.wait(1)
                order.clear()
                _seed(owner, silence=False)
                mic = owner._stt_source()
                with patch.object(
                    mic,
                    "drain_buffer_with_spans",
                    wraps=mic.drain_buffer_with_spans,
                ) as drain:
                    handle = _rotate(owner)
                    await _until(lambda: bool(order))
                    assert (
                        owner._runtime.lifecycle.active.token.kind
                        is OperationKind.ROTATION
                    )
                    assert order == ["sys"]
                    drain.assert_called_once()
                    assert owner._batch.snapshot.mic_busy
                    release.set()
                    assert handle.wait(2).ok
            finally:
                release.set()

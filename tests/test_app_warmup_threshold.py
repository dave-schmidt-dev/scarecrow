"""Actual recorder/AEC instances receive grace independently of session age."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import patch

import numpy as np

from scarecrow.aec_recovery import DEVICE_LOSS_THRESHOLD, WARMUP_GRACE
from tests.native_pipeline_harness import _settle_aec, native_pipeline

NOW = 1000.0
MID_SESSION = 60
DISCRIMINATING_AGE = 5.0


async def test_warmup_threshold_uses_capture_age_not_session_age():
    async with native_pipeline() as owner:
        threshold = owner._aec_policy.warmup_threshold
        assert threshold(NOW - DISCRIMINATING_AGE, NOW) == 10.0
        assert threshold(NOW - 11, NOW) == DEVICE_LOSS_THRESHOLD
        assert threshold(0, NOW) == DEVICE_LOSS_THRESHOLD


async def test_warmup_threshold_is_independent_of_session_elapsed():
    async with native_pipeline() as owner:
        owner._elapsed = MID_SESSION
        assert (
            owner._aec_policy.warmup_threshold(NOW - DISCRIMINATING_AGE, NOW)
            == WARMUP_GRACE
        )
        assert DEVICE_LOSS_THRESHOLD < WARMUP_GRACE


async def _raw_observation(*, active, start_age):
    async with native_pipeline(with_runtime=True) as owner:
        recorder = owner.audio_recorder
        stream, writer, archive = (
            recorder._stream,
            recorder._writer_thread,
            recorder._sound_file,
        )
        stream.feed(np.zeros((480, 1), np.int16))
        recorder._start_monotonic = time.monotonic() - start_age
        recorder._last_callback_time = time.monotonic() - DISCRIMINATING_AGE
        stream.active = active
        with patch.object(
            recorder, "restart_stream", wraps=recorder.restart_stream
        ) as restart:
            owner.poll(MID_SESSION)
            handle = getattr(owner, "_raw_restart_pending", None)
            if handle is not None:
                deadline = time.monotonic() + 2
                while (
                    not handle.done
                    or owner.operation_token(handle.operation_id) is not None
                ):
                    assert time.monotonic() < deadline
                    await asyncio.sleep(0.005)
                assert handle.wait(0).ok
                assert recorder._stream is not stream and stream.closed
            else:
                assert recorder._stream is stream and not stream.closed
            assert recorder._writer_thread is writer and writer.is_alive()
            assert recorder._sound_file is archive and not archive.closed
        return restart


async def test_mid_session_recorder_rebuild_gets_its_own_grace():
    (
        await _raw_observation(active=False, start_age=DISCRIMINATING_AGE)
    ).assert_not_called()


async def test_active_stall_waits_for_capture_warmup():
    (
        await _raw_observation(active=True, start_age=DISCRIMINATING_AGE)
    ).assert_not_called()


async def test_active_stall_restarts_after_capture_warmup():
    (await _raw_observation(active=True, start_age=11)).assert_called_once()


async def _aec_observation(age):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner.audio_recorder._stream.feed(np.zeros((480, 1), np.int16))
        aec = owner.aec_capture
        aec._stream.feed(np.zeros((480, 2), np.float32))
        _settle_aec(owner)
        old_stream, handle = aec._stream, aec._handle
        old_stream.active = False
        aec._last_callback_time = time.monotonic() - DISCRIMINATING_AGE
        owner._aec_liveness_started_at = time.monotonic() - age
        with patch.object(aec, "restart_stream", wraps=aec.restart_stream) as restart:
            owner.poll(MID_SESSION)
            if restart.call_count:
                assert aec._stream is not old_stream and old_stream.closed
                assert aec._handle is handle and aec._stream.active
            else:
                assert aec._stream is old_stream and not old_stream.closed
        return restart


async def test_mid_session_aec_rebuild_gets_its_own_grace():
    (await _aec_observation(DISCRIMINATING_AGE)).assert_not_called()


async def test_aec_recovers_after_its_own_grace_expires():
    (await _aec_observation(11)).assert_called_once()

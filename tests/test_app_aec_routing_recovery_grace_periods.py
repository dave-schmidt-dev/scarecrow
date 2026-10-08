"""Actual native AEC grace, settling, warn-once and poll recovery effects."""

import time

import numpy as np

from scarecrow.aec_recovery import EPISODE_WARNING, RECOVERY_STABLE_SECONDS
from tests._app_aec_routing_support import _native_aec_observation
from tests.native_pipeline_harness import native_pipeline


async def test_recover_aec_if_dead_tier2_deferred_when_raw_recorder_unsettled():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old = owner._aec_capture
        old.stop()
        owner._aec_capture = None
        owner._raw_mic_healthy = False
        raw_stream = owner._audio_recorder._stream
        assert not owner.recover_aec_if_dead()
        assert owner._aec_capture is None
        assert owner._audio_recorder._stream is raw_stream
        assert owner._aec_policy.full_rebuild_failures == 0


async def test_recover_aec_if_dead_tier1_still_runs_when_raw_recorder_unsettled():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner)
        owner._raw_mic_healthy = False
        stream = aec._stream
        handle = aec._handle
        assert owner.recover_aec_if_dead()
        assert owner._aec_capture is aec and aec._handle is handle
        assert stream.closed and aec._stream is not stream
        assert owner._aec_policy.full_rebuild_failures == 0


async def test_recover_aec_if_dead_warns_once_across_persistent_failure():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        warnings = []

        def collect():
            warnings.extend(
                e.payload.get("message") for e in owner._runtime.drain_events()
            )

        for _ in range(2):
            aec = _native_aec_observation(owner)
            stream = aec._stream
            assert owner.recover_aec_if_dead()
            assert stream.closed
            collect()
        assert warnings.count(EPISODE_WARNING) == 1
        assert owner._aec_policy.recovery_failing
        _native_aec_observation(owner, stale=False)
        owner._aec_policy.alive_since = time.monotonic() - RECOVERY_STABLE_SECONDS - 1
        assert not owner.recover_aec_if_dead()
        assert not owner._aec_policy.recovery_failing
        _native_aec_observation(owner)
        assert owner.recover_aec_if_dead()
        collect()
        assert warnings.count(EPISODE_WARNING) == 2


async def test_recover_aec_if_dead_no_recovery_within_cold_start_grace():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner, callback=False, age=0)
        stream = aec._stream
        assert aec.is_alive and not aec.has_received_callback
        assert not owner.recover_aec_if_dead()
        assert owner._aec_capture is aec and aec._stream is stream


async def test_recover_aec_if_dead_treats_silent_start_as_idle_with_live_raw_mic():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner, callback=False)
        stream = aec._stream
        owner._audio_recorder._stream.feed(np.zeros((160, 1), dtype=np.int16))
        assert owner._audio_recorder.has_received_callback
        assert not owner.recover_aec_if_dead()
        assert aec._stream is stream
        assert not owner._aec_policy.recovery_failing


async def test_recover_aec_if_dead_recovers_masked_stuck_capture_past_grace():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner, callback=False)
        owner._raw_mic_healthy = None
        stream = aec._stream
        assert aec.is_alive and not aec.has_received_callback
        assert owner.recover_aec_if_dead()
        assert owner._aec_capture is aec and stream.closed
        assert aec._stream is not stream


async def test_recover_aec_if_dead_no_recovery_when_stale_within_warm_up_grace():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner, age=0)
        stream = aec._stream
        assert not aec.is_alive and aec.has_received_callback
        assert not owner.recover_aec_if_dead()
        assert aec._stream is stream


async def test_recover_aec_if_dead_recovers_stale_capture_past_warm_up_grace():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner)
        stream = aec._stream
        assert not aec.is_alive and aec.has_received_callback
        assert owner.recover_aec_if_dead()
        assert aec._stream is not stream and stream.closed
        assert owner._aec_capture is aec


async def test_tick_drives_aec_recovery_via_tier1_for_dead_capture():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner)
        stream = aec._stream
        raw = owner._audio_recorder
        raw_stream = raw._stream
        raw_stream.feed(np.zeros((160, 1), dtype=np.int16))
        assert owner._stt_source() is raw
        owner.poll()
        assert raw._stream is raw_stream and not raw_stream.closed
        assert owner._aec_capture is aec
        assert aec._stream is not stream and stream.closed
        assert owner._aec_policy.full_rebuild_failures == 0

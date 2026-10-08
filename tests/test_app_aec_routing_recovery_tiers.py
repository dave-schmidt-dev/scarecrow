"""
_recover_aec_if_dead's tier-1 in-place restart and tier-2 full-replacement mechanics:
no-ops, backoff, fallback-on-raise, closed-lifecycle admission, tee-gap accounting,
replacement backoff, and give-up thresholds.
"""

from __future__ import annotations

import math
import threading
from unittest.mock import patch

from scarecrow.aec_recovery import MAX_REBUILD_ATTEMPTS, MAX_RECOVERY_ATTEMPTS
from scarecrow.capture_lifecycle import OperationKind
from tests._app_aec_routing_support import (
    _native_aec_observation,
    _native_aec_open_failures,
)
from tests.native_pipeline_harness import native_pipeline


async def test_recover_aec_if_dead_tier1_restarts_in_place_not_full_rebuild():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner)
        stream, handle, worker = aec._stream, aec._handle, aec._processing_thread
        assert owner.recover_aec_if_dead()
        assert owner._aec_capture is aec and aec._handle is handle
        assert aec._processing_thread is worker and worker.is_alive()
        assert stream.closed and aec._stream is not stream
        assert owner._aec_policy.full_rebuild_failures == 0


async def test_recover_aec_if_dead_noop_when_alive_and_warmed_up():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner, stale=False)
        stream, handle = aec._stream, aec._handle
        assert not owner.recover_aec_if_dead()
        assert owner._aec_capture is aec and aec._stream is stream
        assert aec._handle is handle and not stream.closed


async def test_recover_aec_if_dead_noop_when_muted():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner)
        owner.set_muted("mic", True)
        stream = aec._stream
        assert not owner.recover_aec_if_dead()
        assert owner._aec_capture is aec and aec._stream is stream


async def test_recover_aec_if_dead_noop_when_rotation_pending():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner)
        stream = aec._stream
        entered, release = threading.Event(), threading.Event()
        raw_stream = owner._audio_recorder._stream
        close = raw_stream.close

        def blocked_close():
            entered.set()
            assert release.wait(2)
            close()

        with patch.object(raw_stream, "close", side_effect=blocked_close):
            operation = owner._runtime.dispatch_capture_operation(
                OperationKind.ROTATION,
                lambda token: owner._rotate_segment_transaction(60, token=token),
                operation_id="original-aec-rotation-pending",
            )
            try:
                assert entered.wait(1)
                assert (
                    owner._runtime.lifecycle.active.token.kind is OperationKind.ROTATION
                )
                assert not owner.recover_aec_if_dead()
                assert owner._aec_capture is aec and aec._stream is stream
            finally:
                release.set()
                outcome = operation.wait(3)
        assert outcome.ok
        assert owner._segment == 2
        assert owner._aec_policy.recovery_failures == 0


async def test_recover_aec_if_dead_backoff_blocks_immediate_second_attempt():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner)
        assert owner.recover_aec_if_dead()
        stream = aec._stream
        assert not owner.recover_aec_if_dead()
        assert owner._aec_capture is aec and aec._stream is stream
        assert owner._aec_policy.recovery_failures == 1
        assert owner._aec_policy.full_rebuild_failures == 0


async def test_recover_aec_if_dead_falls_back_to_tier2_when_tier1_raises():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old = _native_aec_observation(owner)
        handle = old._handle
        failure, calls = _native_aec_open_failures()
        with failure:
            assert owner.recover_aec_if_dead()
        fresh = owner._aec_capture
        assert len(calls) == 2
        assert fresh is not old and fresh._handle is handle
        assert old._handle is None and old._stream is None
        _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is fresh


async def test_aec_replacement_respects_closed_lifecycle_admission():
    # Native fail-closed ownership retains the old source on admission rejection;
    # the legacy TUI's clear-to-None assertion is superseded by source integrity.
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old = _native_aec_observation(owner)
        stream, handle = old._stream, old._handle
        owner._runtime.lifecycle.stop_admission(expire_active=False)
        assert not owner.recover_aec_if_dead()
        assert owner._aec_capture is old and old._stream is stream
        assert old._handle is handle and not stream.closed
        assert owner._aec_policy.recovery_failures == 0
        assert owner._aec_policy.full_rebuild_failures == 0


async def test_recover_aec_if_dead_tier2_used_when_aec_is_none():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner._aec_capture.stop()
        owner._aec_capture = None
        assert not owner.recover_aec_if_dead()
        assert owner._aec_capture is None and owner._aec_policy.abandoned
        assert owner._stt_source() is owner._audio_recorder
        messages = [e.payload.get("message", "") for e in owner._runtime.drain_events()]
        assert any("system audio remains unavailable" in m for m in messages)


async def test_recover_aec_if_dead_tier2_accounts_for_tee_gap():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _native_aec_observation(owner)
        system = owner._sys_capture
        failure, calls = _native_aec_open_failures()
        with failure:
            assert owner.recover_aec_if_dead()
        assert len(calls) == 2
        events = system.aec_gap_events
        assert [event["phase"] for event in events] == ["start", "end"]
        end = events[-1]
        assert end["outcome"] == "completed" and end["sample_rate"] == 48000
        for field in ("expected_frames", "missed_frames", "start_sample", "end_sample"):
            assert end[field] is None
        assert system.aec_gap_expected_frames == system.aec_gap_missed_frames == 0
        assert math.isfinite(end["gap_duration_seconds"])
        assert end["gap_duration_seconds"] >= 0 and not system.aec_gap_active
        assert owner._far_sink_holder.target is not None


async def test_recover_aec_if_dead_tier2_replacement_backoff_blocks_second_attempt():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old = _native_aec_observation(owner)
        failure, calls = _native_aec_open_failures()
        with failure:
            assert owner.recover_aec_if_dead()
            first = _native_aec_observation(owner)
            assert first is not old
            assert not owner.recover_aec_if_dead()
        assert len(calls) == 3
        assert owner._aec_capture is first
        assert owner._aec_policy.full_rebuild_failures == 1


async def test_recover_aec_if_dead_gives_up_after_max_replacement_attempts():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        failure, calls = _native_aec_open_failures()
        with failure:
            for _ in range(MAX_REBUILD_ATTEMPTS):
                old = _native_aec_observation(owner)
                owner._aec_policy.last_full_rebuild_time = 0.0
                assert owner.recover_aec_if_dead()
                assert owner._aec_capture is not old
            assert len(calls) == MAX_REBUILD_ATTEMPTS * 2
            assert owner._aec_policy.full_rebuild_failures == MAX_REBUILD_ATTEMPTS
            assert not owner._aec_policy.abandoned
            _native_aec_observation(owner)
            owner._aec_policy.last_full_rebuild_time = 0.0
            assert not owner.recover_aec_if_dead()
            assert owner._aec_policy.abandoned
            assert not owner.recover_aec_if_dead()
        assert len(calls) == MAX_REBUILD_ATTEMPTS * 2 + 1
        messages = [e.payload.get("message", "") for e in owner._runtime.drain_events()]
        assert (
            sum("failed to recover after multiple attempts" in m for m in messages) == 1
        )


async def test_recover_aec_if_dead_gives_up_when_tier1_flaps():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = owner._aec_capture
        for _ in range(MAX_RECOVERY_ATTEMPTS + 2):
            if owner._aec_policy.abandoned:
                break
            _native_aec_observation(owner)
            owner.recover_aec_if_dead()
            _native_aec_observation(owner, stale=False)
            owner.recover_aec_if_dead()
        assert owner._aec_policy.abandoned
        assert owner._aec_capture is aec
        assert owner._aec_policy.full_rebuild_failures == 0
        messages = [e.payload.get("message", "") for e in owner._runtime.drain_events()]
        assert sum("kept dropping" in m for m in messages) == 1

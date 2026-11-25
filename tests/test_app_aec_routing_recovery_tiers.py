"""
_recover_aec_if_dead's tier-1 in-place restart and tier-2 full-replacement mechanics:
no-ops, backoff, fallback-on-raise, closed-lifecycle admission, tee-gap accounting,
replacement backoff, and give-up thresholds.
"""

from __future__ import annotations

import logging
import math
import threading
from unittest.mock import patch

from scarecrow.aec_recovery import (
    MAX_REBUILD_ATTEMPTS,
    MAX_RECOVERY_ATTEMPTS,
    AECObservation,
    AECRecoveryDecision,
)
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


async def test_recover_aec_if_dead_replaces_resume_failed_capture_when_mic_muted():
    # The capture also carries system audio, so a stream that did not restart
    # after Pause is recovered even though the mic is muted.
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner.set_muted("mic", True)
        old = _native_aec_observation(owner)
        old._resume_failed = True
        assert owner.recover_aec_if_dead()
        assert owner._aec_capture is not old
        assert owner._aec_capture._mic_paused


async def test_recover_aec_if_dead_noop_when_resume_failed_and_both_muted():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner.set_muted("mic", True)
        owner.set_muted("sys", True)
        old = _native_aec_observation(owner)
        old._resume_failed = True
        assert not owner.recover_aec_if_dead()
        assert owner._aec_capture is old


def _dead_observation(owner) -> AECObservation:
    return AECObservation(
        now=owner._monotonic(),
        aec_present=True,
        aec_alive=False,
        aec_has_callback=True,
        aec_started_at=owner._aec_liveness_started_at,
        raw_healthy=True,
        raw_unsettled=False,
    )


async def test_admitted_recovery_skips_when_pause_landed_first():
    # Pause can land between the watchdog's observation and admission; a
    # paused owner must not reopen the stream it just suspended.
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner)
        stream = aec._stream
        obs = _dead_observation(owner)
        owner._paused = True
        try:
            assert not owner._recover_aec_admitted(
                None, aec, obs, AECRecoveryDecision.TIER1_RESTART
            )
        finally:
            owner._paused = False
        assert aec._stream is stream and not stream.closed


async def test_admitted_recovery_skips_decision_about_an_earlier_stream_start():
    # Pause then Resume can both land before admission. The stream Resume just
    # restarted has a new start stamp, so the older decision is dropped.
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner)
        stream = aec._stream
        obs = _dead_observation(owner)
        owner._aec_liveness_started_at = obs.aec_started_at + 1.0
        assert not owner._recover_aec_admitted(
            None, aec, obs, AECRecoveryDecision.TIER1_RESTART
        )
        assert aec._stream is stream and not stream.closed


async def test_recover_aec_if_dead_noop_when_resume_failed_muted_and_no_system_audio():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner.set_muted("mic", True)
        old = _native_aec_observation(owner)
        old._resume_failed = True
        system, owner._sys_capture = owner._sys_capture, None
        try:
            assert not owner.recover_aec_if_dead()
        finally:
            owner._sys_capture = system
        assert owner._aec_capture is old


async def test_resume_into_silence_reads_raw_mic_until_first_callback(caplog):
    # Hardware 2026-11-19: a restarted stream delivers no callbacks until
    # system audio plays. That is an idle tap: the raw mic carries speech, no
    # recovery operation runs, and the first callback hands back with a flush.
    import numpy as np

    from scarecrow.runtime_protocol import CommandName, RuntimeCommand
    from tests.native_pipeline_harness import _settle_aec

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner, stale=False)
        stream = aec._stream
        assert owner._stt_source() is aec
        for name in (CommandName.PAUSE, CommandName.RESUME):
            assert owner._runtime.dispatch(RuntimeCommand(name, name.value, {})).ok
        assert aec._stream is stream and stream.active
        assert aec.is_alive and not aec.has_received_callback
        assert owner._stt_source() is owner.audio_recorder
        owner._aec_liveness_started_at = owner._monotonic() - 20.0
        owner._aec_policy.last_recovery_time = 0.0
        owner._raw_mic_healthy = True
        with patch.object(owner._runtime, "dispatch_capture_operation") as dispatch:
            assert not owner.recover_aec_if_dead()
        dispatch.assert_not_called()
        assert owner._aec_capture is aec and aec._stream is stream
        assert not stream.closed
        stream.feed(np.zeros((480, 2), dtype=np.float32))
        _settle_aec(owner)
        assert aec.has_received_callback
        source = owner._stt_source()
        if source is owner._audio_recorder:
            assert owner._pending_raw_flush
            owner._discard_raw_if_aec_alive()
            assert owner._stt_source() is aec
        else:
            # No raw mic block arrived during the silent restart interval, so
            # no raw-only prefix needs submission before AEC becomes eligible.
            assert source is aec
            assert not owner._pending_raw_flush
        assert not owner._pending_raw_flush
        diagnostic = aec.callback_silence_diagnostic
        assert diagnostic == {
            "active": True,
            "callbacks": 1,
            "mic_samples": 480,
            "mic_exact_zero_samples": 480,
            "system_samples": 480,
            "system_exact_zero_samples": 480,
        }

        mixed = np.zeros((480, 2), dtype=np.float32)
        mixed[:20, 0] = 0.25
        mixed[:30, 1] = 0.5
        with caplog.at_level(
            logging.WARNING, logger="scarecrow.aec_capture.processing"
        ):
            stream.feed(mixed)
            _settle_aec(owner)
        diagnostic = aec.callback_silence_diagnostic
        assert diagnostic["callbacks"] == 2
        assert diagnostic["mic_samples"] == diagnostic["system_samples"] == 960
        assert diagnostic["mic_exact_zero_samples"] == 940
        assert diagnostic["system_exact_zero_samples"] == 930
        assert not any("silence" in row.getMessage().lower() for row in caplog.records)

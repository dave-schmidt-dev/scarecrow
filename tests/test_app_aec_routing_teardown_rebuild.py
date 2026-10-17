"""
_cleanup_clear_recorder's final AEC teardown, _build_fresh_aec's
rebuild/fallback/identity-transfer behavior, and _start_recording's INV-4 AEC-
construction fallback.
"""

from __future__ import annotations

import threading
import time
from unittest.mock import patch

import pytest

from scarecrow.aec_capture.components import AECTerminalError
from scarecrow.audio_tap import MicTapHandle
from scarecrow.capture_lifecycle import OperationKind
from tests._app_aec_routing_support import (
    _native_aec_handoff_failure,
    _native_aec_observation,
    _native_aec_open_failures,
)
from tests.native_pipeline_harness import (
    SyntheticInputStream,
    _bounded_wait,
    inject_mic_burst,
    inject_sys_burst,
    native_pipeline,
)


def _preset_handle():
    return MicTapHandle(
        tap_id=71,
        tap_uuid="preset-tap",
        aggregate_id=72,
        aggregate_uid="preset-aggregate",
        aggregate_name="Synthetic PCM",
        device_index=3,
        mic_uid="synthetic-mic",
        mic_channels=1,
        tap_channels=1,
        sample_rate=48000,
    )


# ---------------------------------------------------------------------------
# _cleanup_clear_recorder — final AEC teardown (CR-4)
# ---------------------------------------------------------------------------


async def test_cleanup_clear_recorder_stops_and_clears_aec() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec, raw, system = owner._aec_capture, owner._audio_recorder, owner._sys_capture
        stream = aec._stream
        owner.stop()
        assert stream.closed and aec._handle is None
        assert stream.stop_count == stream.close_count == 1
        assert aec._terminal_outcome.ok and system.terminal_outcome.ok
        assert raw.is_durably_closed
        assert owner._aec_capture is owner._audio_recorder is owner._sys_capture is None


async def test_native_aec_dsp_drains_before_owner_stop() -> None:
    """Exercise native CPU DSP with synthetic devices, PCM and transcription."""
    from livekit import rtc

    from scarecrow.native_runtime import CommandName, RuntimeCommand

    native_apm = rtc.AudioProcessingModule
    async with native_pipeline(sys_audio=True, with_runtime=True, start=False) as owner:
        with patch.object(rtc, "AudioProcessingModule", native_apm):
            response = owner._runtime.dispatch(
                RuntimeCommand(
                    CommandName.START,
                    "native-dsp-start",
                    {
                        "recordings_dir": str(owner._cfg.DEFAULT_RECORDINGS_DIR),
                        "name": "synthetic-native-dsp",
                    },
                )
            )
        assert response.ok, response.error
        aec, raw, system = owner._aec_capture, owner._audio_recorder, owner._sys_capture
        assert isinstance(aec._apm, native_apm)
        inject_mic_burst(owner, amplitude=3000)
        inject_sys_burst(owner, amplitude=6000)
        assert aec.has_received_callback and aec._processing_thread.is_alive()
        stream = aec._stream
        response = owner._runtime.dispatch(
            RuntimeCommand(CommandName.STOP, "native-dsp-stop", {})
        )
        assert response.ok, response.error
        assert aec._terminal_outcome.ok and system.terminal_outcome.ok
        assert stream.closed and stream.stop_count == stream.close_count == 1
        assert raw.is_durably_closed
        assert owner._aec_capture is owner._audio_recorder is owner._sys_capture is None


@pytest.mark.parametrize(
    "overlap,close_fails", [(False, False), (True, False), (True, True)]
)
async def test_stop_retires_aec_after_prompt_recovery_reopen(
    overlap: bool, close_fails: bool
) -> None:
    """Late recovery preserves Stop's closure proof, including failed closure."""
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner)
        system, raw, batch = owner._sys_capture, owner._audio_recorder, owner._batch
        runtime = owner._runtime
        entered, release = threading.Event(), threading.Event()
        checking, finish_check = threading.Event(), threading.Event()
        original_start = SyntheticInputStream.start
        original_check = owner._assert_hardware_open_admitted

        def gated_start(stream):
            entered.set()
            assert release.wait(2), "test did not release synthetic stream start"
            original_start(stream)
            if close_fails:
                close = stream.close

                def fail_close():
                    close()
                    raise OSError("synthetic concurrent close failure")

                stream.close = fail_close

        def gated_check(token=None, *, resource=None):
            if entered.is_set() and token is not None and overlap:
                checking.set()
                assert finish_check.wait(2), "test did not release recovery check"
            return original_check(token, resource=resource)

        recovery = stop = None
        with (
            patch.object(SyntheticInputStream, "start", gated_start),
            patch.object(owner, "_assert_hardware_open_admitted", gated_check),
        ):
            try:
                recovery = runtime.dispatch_capture_operation(
                    OperationKind.AEC_REPLACEMENT,
                    lambda _token: owner.recover_aec_if_dead(),
                    operation_id=f"prompt-reopen-{overlap}",
                )
                assert entered.wait(1)
                if not overlap:
                    release.set()
                    assert recovery.wait(2).ok
                stop = runtime.dispatch_operation(
                    {"command": "stop", "request_id": f"stop-reopen-{overlap}"}
                )
                if overlap:
                    _bounded_wait(lambda: aec._terminal_requested, "Stop source fence")
                    release.set()
                    assert checking.wait(1)
                outcome = stop.wait(2)
                assert time.monotonic() < stop.token.deadline
                assert outcome.ok is not close_fails, outcome
                assert aec._terminal_outcome.ok is not close_fails
                if not close_fails:
                    assert aec._stream is aec._handle is None
            finally:
                release.set()
                finish_check.set()
                if recovery is not None:
                    _bounded_wait(
                        lambda: (
                            owner.operation_token(recovery.token.operation_id) is None
                        ),
                        "recovery continuation exit",
                    )
                if stop is not None:
                    stop.wait(2)
        if close_fails:
            try:
                assert owner._aec_capture is aec and aec._handle is not None
                assert any(
                    item.resource is aec
                    for item in owner._resource_graph.quarantined().values()
                )
                error = owner._terminal_error
                with pytest.raises(AECTerminalError) as replay:
                    owner.stop()
                assert replay.value is error
                assert aec._stream.stop_count == aec._stream.close_count == 1
                assert owner.session.active_marker_path.exists()
            finally:
                system.stop()
                raw.stop()
                batch.shutdown(grace_seconds=2)
        else:
            assert (
                owner._aec_capture
                is owner._audio_recorder
                is owner._sys_capture
                is None
            )
            assert not any(
                item.resource is aec
                for item in owner._resource_graph.quarantined().values()
            )


async def test_cleanup_clear_recorder_tolerates_missing_aec() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        owner._aec_capture.stop()
        owner._aec_capture = None
        raw = owner._audio_recorder
        owner.stop()
        assert owner._aec_capture is owner._audio_recorder is None
        assert raw.is_durably_closed


async def test_cleanup_clear_recorder_swallows_stop_exception() -> None:
    # Superseded by accepted source integrity: a failed stop retains the graph
    # and replays the exact owner failure rather than falsely clearing it.
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec, raw, system = owner._aec_capture, owner._audio_recorder, owner._sys_capture
        session, batch, holder = owner.session, owner._batch, owner._far_sink_holder
        stream, handle = aec._stream, aec._handle
        close = stream.close
        failure = OSError("synthetic aggregate teardown failure")

        def fail_close():
            close()
            raise failure

        try:
            with (
                patch.object(stream, "close", side_effect=fail_close),
                patch.object(batch, "flush_final", wraps=batch.flush_final) as flush,
            ):
                with pytest.raises(AECTerminalError) as first:
                    owner.stop()
                with pytest.raises(AECTerminalError) as replay:
                    owner.stop()
                assert replay.value is first.value
                assert stream.stop_count == stream.close_count == 1
                assert "synthetic aggregate teardown failure" in str(first.value)
                assert flush.call_count == 0
            assert owner._aec_capture is aec and aec._handle is handle
            assert owner._sys_capture is system and owner._far_sink_holder is holder
            assert owner._audio_recorder is raw and raw.is_durably_closed
            assert owner.session is session and owner._batch is batch
            assert owner._resource_graph.quarantined()
            assert session.active_marker_path.exists()
            with pytest.raises(RuntimeError):
                owner.switch_input(0)
            assert owner._aec_capture is aec
        finally:
            system.stop()
            raw.stop()
            batch.shutdown(grace_seconds=2)


# ---------------------------------------------------------------------------
# _build_fresh_aec — rebuild/fallback identity (Step 3.4)
# ---------------------------------------------------------------------------


async def test_build_fresh_aec_no_old_builds_and_starts() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = owner._aec_capture
        assert aec.is_alive and aec._stream.active
        assert not aec._mic_paused and not aec._far_paused


async def test_build_fresh_aec_with_old_and_muted_stops_builds_pauses() -> None:
    async with native_pipeline(
        sys_audio=True, with_runtime=True, mic_muted=True
    ) as owner:
        old = owner._aec_capture
        stream = old._stream
        owner.switch_input(0)
        fresh = owner._aec_capture
        assert fresh is not old and stream.closed and old._handle is None
        assert owner._mic_muted
        assert fresh._mic_paused


async def test_build_fresh_aec_supplied_handle_passed_to_aec() -> None:
    handle = _preset_handle()
    async with native_pipeline(
        sys_audio=True, with_runtime=True, preset_handle=handle
    ) as owner:
        assert owner._aec_capture._handle is handle
        assert owner._aec_capture.is_alive


async def test_build_fresh_aec_recovery_transfers_old_handle() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old = _native_aec_observation(owner)
        stream, handle = old._stream, old._handle
        failure, calls = _native_aec_open_failures()
        with failure:
            assert owner.recover_aec_if_dead()
        assert len(calls) == 2
        assert stream.closed and old._handle is None
        assert owner._aec_capture is not old
        assert owner._aec_capture._handle is handle


async def test_build_fresh_aec_recovery_failed_start_stays_degraded() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old = _native_aec_observation(owner)
        failure, calls = _native_aec_open_failures(all_opens=True)
        with failure:
            assert not owner.recover_aec_if_dead()
        assert len(calls) == 2
        # A failed replacement now retains exact evidence rather than clearing
        # it; raw fallback is the preserved original behavioral requirement.
        assert owner._aec_capture is old
        assert old._handle is None and old._stream is None
        assert owner._stt_source() is owner._audio_recorder
        retained = owner._resource_graph.quarantined().values()
        assert any(item.resource is old for item in retained)
        retained = owner._resource_graph.quarantined().values()
        assert any(
            item.name.endswith("fresh-aec") and item.resource is not old
            for item in retained
        )
        assert owner.session.active_marker_path.exists()
        with pytest.raises(RuntimeError):
            owner.switch_input(0)


async def test_build_fresh_aec_recovery_failed_handoff_cleans_old_capture() -> None:
    # The original injected handoff failure is retained, but cleanup now means
    # fail-closed retention, not a retry that pretends the old source is gone.
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old = _native_aec_observation(owner)
        handle = old._handle
        system, holder, batch = owner._sys_capture, owner._far_sink_holder, owner._batch
        raw = owner._audio_recorder
        injection, streams, failure = _native_aec_handoff_failure()
        try:
            with injection:
                assert not owner.recover_aec_if_dead()
            assert len(streams) == 1, "no fresh AEC stream after failed detach"
            assert owner._aec_capture is old and old._handle is handle
            assert old._stream is streams[0]
            assert str(failure) in str(old._terminal_outcome.errors)
            assert owner._sys_capture is system and owner._far_sink_holder is holder
            with pytest.raises(AECTerminalError) as first:
                owner.stop()
            with pytest.raises(AECTerminalError) as replay:
                owner.stop()
            assert first.value is replay.value
            assert owner._resource_graph.quarantined()
            assert owner.session.active_marker_path.exists()
        finally:
            system.stop()
            raw.stop()
            batch.shutdown(grace_seconds=2)


async def test_build_fresh_aec_recovery_without_old_handle_stays_degraded() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old = owner._aec_capture
        old.stop()
        owner._aec_liveness_started_at = 0.0
        owner._raw_mic_healthy = True
        assert not owner.recover_aec_if_dead()
        assert owner._aec_capture is None
        assert owner._stt_source() is owner._audio_recorder


async def test_build_fresh_aec_default_handle_is_none_constructs_without_kwarg() -> (
    None
):
    # Native construction supplies None explicitly; the default-handle causality
    # is the actual AEC allocating its own synthetic HAL handle during start.
    async with native_pipeline(
        sys_audio=True, with_runtime=True, prepare_aggregate=False
    ) as owner:
        aec = owner._aec_capture
        assert aec._preset_handle is None
        assert aec._handle is not None and aec.is_alive
        assert aec._stream.active


# ---------------------------------------------------------------------------
# INV-4 fallback — _start_recording's AEC construction (Step 3.4)
# ---------------------------------------------------------------------------


async def test_start_recording_aec_dead_falls_back_to_raw() -> None:
    async with native_pipeline(
        sys_audio=True,
        with_runtime=True,
        aec_open_error=OSError("aggregate unavailable"),
    ) as owner:
        assert owner._recording
        assert owner._aec_capture is not None and not owner._aec_capture.is_alive
        assert owner._stt_source() is owner._audio_recorder
        assert owner._audio_recorder._stream.active


async def test_start_recording_aec_alive_becomes_stt_source() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert owner._recording
        aec = _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is aec


async def test_start_recording_passes_preset_mic_tap_handle_to_aec() -> None:
    handle = _preset_handle()
    async with native_pipeline(
        sys_audio=True, with_runtime=True, preset_handle=handle
    ) as owner:
        assert owner._aec_capture._handle is handle
        assert owner._mic_tap_handle is None

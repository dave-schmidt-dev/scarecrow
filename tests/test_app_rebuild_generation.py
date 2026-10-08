"""Actual native lifecycle generation and stale AEC resource installation.

Textual quit/quick-quit timer epoch assertions retire with that presentation.
Native shutdown admission remains synchronously fenced below.
"""

from __future__ import annotations

from unittest.mock import patch

from scarecrow.capture_lifecycle import OperationKind
from tests.native_pipeline_harness import SyntheticInputStream, native_pipeline


async def test_rebuild_generation_field_initialized_to_zero() -> None:
    async with native_pipeline(with_runtime=True, start=False) as owner:
        assert owner._runtime.lifecycle.generation == 0


async def _replacement(*, expire=False, shutdown=False):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        runtime, old = owner._runtime, owner.aec_capture
        original_stream = old._stream
        started = SyntheticInputStream.start
        fresh_streams = []
        operation_id = "actual-generation-rebuild"

        def start(stream):
            started(stream)
            if stream.dtype == "float32" and stream is not original_stream:
                fresh_streams.append(stream)
                if shutdown:
                    runtime.lifecycle.stop_admission(expire_active=True)
                    assert not runtime.lifecycle.accepting
                elif expire:
                    runtime.lifecycle.expire(operation_id, reason="superseded rebuild")

        with patch.object(SyntheticInputStream, "start", start):
            before = runtime.lifecycle.generation
            handle = runtime.dispatch_capture_operation(
                OperationKind.AEC_REPLACEMENT,
                lambda token: owner._aec_tier2_replace(token=token),
                operation_id=operation_id,
            )
            outcome = handle.wait(2.0)
            from tests.native_pipeline_harness import _bounded_wait

            _bounded_wait(
                lambda: owner.operation_token(operation_id) is None,
                "actual AEC replacement worker retirement",
            )
        assert len(fresh_streams) == 1 and original_stream.closed
        if expire or shutdown:
            assert not outcome.ok and runtime.lifecycle.generation > before
            assert owner.aec_capture is old
            assert fresh_streams[0].closed
            assert owner.resource_snapshot.state.value == "quarantined"
        else:
            assert outcome.ok and outcome.result is True
            assert owner.aec_capture is not old
            assert owner.aec_capture._stream is fresh_streams[0]
            assert fresh_streams[0].active and not fresh_streams[0].closed
            assert owner.resource_snapshot.state.value == "live"


async def test_stale_generation_skips_aec_recovery_install() -> None:
    await _replacement(expire=True)


async def test_matching_generation_installs_normally() -> None:
    await _replacement()


async def test_quit_intent_neutralizes_inflight_worker_during_window() -> None:
    await _replacement(shutdown=True)

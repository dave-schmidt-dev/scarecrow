"""Actual native hardware effects require current, resolved owner admission."""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
from unittest.mock import patch

import pytest
import sounddevice as sd

from scarecrow.capture_lifecycle import OperationKind
from tests.native_pipeline_harness import native_pipeline


async def exited(owner, operation_id):
    deadline = time.monotonic() + 2.0
    while owner.operation_token(operation_id) is not None:
        assert time.monotonic() < deadline, "Synthetic hardware worker did not exit"
        await asyncio.sleep(0.005)


def attempt(owner, effect, token):
    """Exercise actual effect entry points, each with its actual owned source."""
    if effect == "start":
        return owner.start(
            {"recordings_dir": str(owner._default_cfg().DEFAULT_RECORDINGS_DIR)}
        )
    if effect == "switch":
        return owner._switch_input_admitted(0, token)
    if effect == "aec_restart":
        return owner._aec_tier1_restart(owner.aec_capture, None, token=token)
    if effect == "aec_replace":
        return owner._aec_tier2_replace(token=token)
    if effect == "raw":
        return owner._restart_raw_admitted(
            token, owner.audio_recorder, owner.session, owner._capture_generation
        )
    if effect == "rotation":
        return owner._rotate_segment_transaction(65, token=token)
    if effect == "resume":
        return owner.resume()
    if effect == "unmute":
        return owner.set_muted("mic", False)
    return owner._start_controlled_source(owner.audio_recorder, "mic")


@pytest.mark.parametrize(
    "effect",
    [
        "start",
        "switch",
        "aec_restart",
        "aec_replace",
        "raw",
        "rotation",
        "source_start",
        "resume",
        "unmute",
    ],
)
async def test_expired_actual_open_worker_blocks_competing_hardware_effects(effect):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        recorder, session, generation = (
            owner.audio_recorder,
            owner.session,
            owner._capture_generation,
        )
        entered, release = threading.Event(), threading.Event()
        factory = sd.InputStream.side_effect
        opened = []

        def blocked_factory(**kwargs):
            entered.set()
            assert release.wait(2.0)
            stream = factory(**kwargs)
            opened.append(stream)
            return stream

        with (
            patch.object(sd.InputStream, "side_effect", blocked_factory),
            patch.object(
                owner, "_aggregate_factory", wraps=owner._aggregate_factory
            ) as aggregate,
            patch.object(
                owner, "_recorder_factory", wraps=owner._recorder_factory
            ) as writer,
            patch.object(recorder, "start", wraps=recorder.start) as start,
            patch.object(
                owner.aec_capture,
                "restart_stream",
                wraps=owner.aec_capture.restart_stream,
            ) as aec_restart,
        ):
            first = owner._runtime.dispatch_capture_operation(
                OperationKind.RAW_DEVICE_RESTART,
                lambda token: owner._restart_raw_admitted(
                    token, recorder, session, generation
                ),
                operation_id="blocked-open",
            )
            assert entered.wait(1.0)
            assert owner._runtime.lifecycle.expire(first.operation_id)
            assert (
                not first.wait(0).ok
                and owner.operation_token(first.operation_id) is not None
            )
            assert owner._runtime.lifecycle.active is None
            try:
                competing = owner._runtime.dispatch_capture_operation(
                    OperationKind.COMMAND,
                    lambda token: attempt(owner, effect, token),
                    operation_id=f"competing-{effect}",
                )
                result = competing.wait(1.0)
                assert (
                    not result.ok
                    and "another capture worker remains in flight" in result.error
                )
                aggregate.assert_not_called()
                writer.assert_not_called()
                start.assert_not_called()
                aec_restart.assert_not_called()
                assert not opened
            finally:
                release.set()
                await exited(owner, first.operation_id)
        assert len(opened) == 1 and opened[0].closed and recorder._stream is None
        assert not owner._resource_graph.quarantined()
        assert recorder._writer_thread.is_alive() and not recorder.is_paused
        retry = owner._runtime.dispatch_capture_operation(
            OperationKind.RAW_DEVICE_RESTART,
            lambda token: owner._restart_raw_admitted(
                token, recorder, session, generation
            ),
            operation_id="proven-late-close-retry",
        )
        assert retry.wait(1.0).ok and recorder._stream.active


async def test_failed_actual_source_stop_blocks_opens_after_token_release():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        source, system, raw = owner.aec_capture, owner.sys_capture, owner.audio_recorder
        batch, session = owner._batch, owner.session
        close = source._stream.close

        def failed_close():
            close()
            raise OSError("synthetic retained source close")

        with patch.object(source._stream, "close", side_effect=failed_close):
            stopped = owner._runtime.dispatch_operation(
                {"command": "stop", "request_id": "failed-stop"}
            )
            assert not stopped.wait(1.0).ok
            await exited(owner, stopped.operation_id)
        try:
            with (
                patch.object(
                    owner, "_aggregate_factory", wraps=owner._aggregate_factory
                ) as aggregate,
                patch.object(
                    owner, "_recorder_factory", wraps=owner._recorder_factory
                ) as writer,
            ):
                with pytest.raises(
                    RuntimeError, match="terminal capture failure remains unresolved"
                ):
                    owner.start({})
                for effect in ("switch", "aec_replace", "rotation", "raw"):
                    result = owner._runtime.dispatch_capture_operation(
                        OperationKind.COMMAND,
                        lambda token, effect=effect: attempt(owner, effect, token),
                        operation_id=f"retained-{effect}",
                    ).wait(1.0)
                    assert (
                        not result.ok
                        and "terminal capture failure remains unresolved"
                        in result.error
                    )
                aggregate.assert_not_called()
                writer.assert_not_called()
            assert owner.session is session and session.active_marker_path.exists()
            assert source._terminal_outcome is owner._terminal_error.outcome
            assert owner.aec_capture is source and owner.sys_capture is system
        finally:
            system.stop()
            raw.stop()
            batch.shutdown(wait=True)
            owner._transcriber.shutdown()


async def test_actual_failed_source_outcome_blocks_without_owner_quarantine():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        source, system, raw = owner.aec_capture, owner.sys_capture, owner.audio_recorder
        batch = owner._batch
        close = source._stream.close

        def failed_close():
            close()
            raise OSError("synthetic source-only failed close")

        with (
            patch.object(source._stream, "close", side_effect=failed_close),
            pytest.raises(RuntimeError, match="source-only"),
        ):
            source.stop()
        assert not source._terminal_outcome.ok
        assert not owner._resource_graph.quarantined()
        with patch.object(
            source, "restart_stream", wraps=source.restart_stream
        ) as restart:
            result = owner._runtime.dispatch_capture_operation(
                OperationKind.AEC_REPLACEMENT,
                lambda token: owner._aec_tier1_restart(source, None, token=token),
                operation_id="failed-source-outcome",
            ).wait(1.0)
            assert (
                not result.ok
                and "AEC source termination remains unproven" in result.error
            )
            restart.assert_not_called()
        with pytest.raises(RuntimeError, match="source-only"):
            owner.stop()
        system.stop()
        raw.stop()
        batch.shutdown(wait=True)
        owner._transcriber.shutdown()


async def test_actual_system_failed_proof_blocks_hardware_after_worker_release():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        system, raw, batch = owner.sys_capture, owner.audio_recorder, owner._batch
        writer, file_close = system._writer_thread, system._sound_file.close

        def failed_close():
            file_close()
            raise OSError("synthetic retained system writer")

        with patch.object(system._sound_file, "close", side_effect=failed_close):
            stopped = owner._runtime.dispatch_capture_operation(
                OperationKind.COMMAND,
                lambda token: system.stop(deadline=token.deadline),
                operation_id="direct-system-stop",
            )
            assert not stopped.wait(1.0).ok
            await exited(owner, stopped.operation_id)
        assert system._terminal_outcome is not None and not system._terminal_outcome.ok
        assert system._writer_thread is writer and not writer.is_alive()
        assert not owner._resource_graph.quarantined()
        with (
            patch.object(raw, "restart_stream", wraps=raw.restart_stream) as restart,
            patch.object(
                owner, "_aggregate_factory", wraps=owner._aggregate_factory
            ) as aggregate,
        ):
            result = owner._runtime.dispatch_capture_operation(
                OperationKind.RAW_DEVICE_RESTART,
                lambda token: owner._restart_raw_admitted(
                    token, raw, owner.session, owner._capture_generation
                ),
                operation_id="failed-system-denied-raw",
            ).wait(1.0)
            assert (
                not result.ok
                and "system source termination remains unproven" in result.error
            )
            initial = owner._runtime.dispatch_capture_operation(
                OperationKind.START,
                lambda token: owner.start({}),
                operation_id="failed-system-denied-start",
            ).wait(1.0)
            assert (
                not initial.ok
                and "system source termination remains unproven" in initial.error
            )
            restart.assert_not_called()
            aggregate.assert_not_called()
        with pytest.raises(RuntimeError, match="system archive close is unproven"):
            owner.stop()
        assert owner.sys_capture is system and system._writer_thread is writer
        assert owner.session.active_marker_path.exists()
        batch.shutdown(wait=True)
        owner._transcriber.shutdown()


async def test_initial_aggregate_late_return_cannot_start_or_publish_recording():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner.stop()
        owner.reset_terminal_latch_for_new_session()
        entered, release = threading.Event(), threading.Event()
        aggregate = owner._aggregate_factory
        handles = []

        def blocked_aggregate():
            entered.set()
            assert release.wait(2.0)
            handle = aggregate()
            handles.append(handle)
            return handle

        with (
            patch.object(
                owner, "_aggregate_factory", side_effect=blocked_aggregate
            ) as constructor,
            patch.object(sd, "InputStream", wraps=sd.InputStream) as streams,
            patch.object(
                owner, "_runtime_status", wraps=owner._runtime_status
            ) as status,
        ):
            opened = owner._runtime.dispatch_capture_operation(
                OperationKind.START,
                lambda token: owner.start(
                    {"recordings_dir": str(owner._default_cfg().DEFAULT_RECORDINGS_DIR)}
                ),
                operation_id="late-initial-aggregate",
            )
            assert entered.wait(1.0)
            assert owner._runtime.lifecycle.expire(opened.operation_id)
            release.set()
            await exited(owner, opened.operation_id)
            assert not opened.wait(0).ok and len(handles) == 1
            assert not owner._recording and owner._poll_thread is None
            assert owner.aec_capture is None and owner.audio_recorder._stream is None
            streams.assert_not_called()
            assert not any(
                call.args == ("Recording",) for call in status.call_args_list
            )
            assert any(
                item.resource is handles[0]
                for item in owner._resource_graph.quarantined().values()
            )
            with pytest.raises(
                RuntimeError, match="terminal capture failure remains unresolved"
            ):
                owner.start({})
            assert constructor.call_count == 1
        assert owner.session.active_marker_path.exists()


async def test_actual_last_aec_start_cannot_publish_recording_after_expiry():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner.stop()
        owner.reset_terminal_latch_for_new_session()
        entered, release = threading.Event(), threading.Event()
        factory = sd.InputStream.side_effect
        opening_sources = []

        def source_factory(**kwargs):
            stream = factory(**kwargs)
            if kwargs["channels"] == 2:
                opening_sources.append(inspect.unwrap(kwargs["callback"]).__self__)
                start = stream.start

                def blocked_start():
                    entered.set()
                    assert release.wait(2.0)
                    start()

                stream.start = blocked_start
            return stream

        with (
            patch.object(sd.InputStream, "side_effect", source_factory),
            patch.object(
                owner, "_runtime_status", wraps=owner._runtime_status
            ) as status,
            patch.object(owner, "_build_batch", wraps=owner._build_batch) as batch,
        ):
            operation = owner._runtime.dispatch_capture_operation(
                OperationKind.START,
                lambda token: owner.start(
                    {"recordings_dir": str(owner._default_cfg().DEFAULT_RECORDINGS_DIR)}
                ),
                operation_id="late-last-source-start",
            )
            assert entered.wait(1.0)
            assert opening_sources == [owner.aec_capture]
            source, system, raw = (
                owner.aec_capture,
                owner.sys_capture,
                owner.audio_recorder,
            )
            stream = source._stream
            assert owner._runtime.lifecycle.expire(operation.operation_id)
            release.set()
            await exited(owner, operation.operation_id)
            assert not operation.wait(0).ok and not owner._recording
            assert owner._poll_thread is None
            assert not any(
                call.args == ("Recording",) for call in status.call_args_list
            )
            batch.assert_not_called()
        # Explicit expiry occurs before its absolute deadline, permitting real
        # source teardown to prove safe rollback instead of retaining uncertainty.
        assert source._terminal_outcome.ok and stream.closed
        assert system.is_durably_closed and raw.is_durably_closed
        assert owner.aec_capture is None and owner.sys_capture is None
        assert owner.audio_recorder is None and not owner._resource_graph.quarantined()

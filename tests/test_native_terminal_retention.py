"""Actual native owner terminal ordering and retained failure evidence."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from scarecrow.aec_capture.components import AECTerminalError
from scarecrow.capture_lifecycle import OperationKind, OperationToken
from scarecrow.system_audio_terminal import SystemAudioTerminalError
from scarecrow.system_routing_boundary import SystemRoutingBoundary
from tests.native_pipeline_harness import inject_mic_burst, native_pipeline


def bind_deadline(owner, seconds=0.08):
    now = time.monotonic()
    token = OperationToken(
        "terminal-retention",
        owner._capture_generation + 1,
        OperationKind.STOP,
        now,
        now + seconds,
    )
    owner.bind_operation(token)
    return token


def cleanup_synthetic(owner, source, system, raw, batch):
    """Release test-owned fakes after assertions, without retrying owner Stop."""
    source._processing_stop.set()
    source._corpus_stop.set()
    for thread in (source._processing_thread, source._corpus_thread):
        if thread is not None:
            thread.join(timeout=2.0)
            assert not thread.is_alive()
    if source._stream is not None:
        source._stream.stop()
        source._stream.close()
    try:
        system.stop()
    except SystemAudioTerminalError as error:
        # The synthetic close-failure cases already established this exact
        # terminal failure. Cleanup may release only its proven-dead writer;
        # it must not turn that failure into a successful close.
        writer = system._writer_thread
        assert system._terminal_error is error
        assert system.terminal_outcome is error.outcome
        assert not error.outcome.ok and error.outcome.writer_terminated
        assert writer is not None and not writer.is_alive()
        assert system._incomplete_marker_path is not None
        assert system._incomplete_marker_path.exists()
    raw.stop()
    batch.shutdown(wait=True)
    owner._transcriber.shutdown()


@pytest.mark.parametrize("action", ["stop", "discard"])
async def test_actual_owner_source_close_failure_retains_graph_and_replays(action):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        source, system, raw = owner.aec_capture, owner.sys_capture, owner.audio_recorder
        holder, session, batch = owner._far_sink_holder, owner.session, owner._batch
        stream, close = source._stream, source._stream.close
        closes = []

        def fail_after_actual_close():
            closes.append(threading.current_thread())
            close()
            raise OSError("synthetic AEC close failure")

        with (
            patch.object(stream, "close", side_effect=fail_after_actual_close),
            patch.object(system, "stop", wraps=system.stop) as system_stop,
            patch.object(batch, "terminate", wraps=batch.terminate) as flush,
            patch.object(session, "finalize", wraps=session.finalize) as finalize,
            patch.object(
                session, "write_end_header", wraps=session.write_end_header
            ) as header,
            patch.object(
                owner, "_finalize_session_rename", wraps=owner._finalize_session_rename
            ) as rename,
            patch.object(
                owner, "_runtime_status", wraps=owner._runtime_status
            ) as status,
        ):
            first = owner._runtime.dispatch_operation(
                {"command": action, "request_id": "terminal-first"}
            )
            assert not first.wait(2.0).ok
            repeated = owner._runtime.dispatch_operation(
                {"command": action, "request_id": "terminal-repeat"}
            )
            assert repeated is first and not repeated.wait(1.0).ok
            mismatch_command = "discard" if action == "stop" else "stop"
            mismatch = owner._runtime.dispatch_operation(
                {"command": mismatch_command, "request_id": "terminal-mismatch"}
            )
            assert not mismatch.wait(1.0).ok
            assert mismatch.future.result().response.request_id == "terminal-mismatch"
            assert isinstance(owner._terminal_error, AECTerminalError)
            assert len(closes) == 1
            system_stop.assert_not_called()
            flush.assert_not_called()
            finalize.assert_not_called()
            header.assert_not_called()
            rename.assert_not_called()
            assert not any(call.args == ("Stopped",) for call in status.call_args_list)
            assert not any(
                call.args == ("Discarded",) for call in status.call_args_list
            )
        assert owner.aec_capture is source and owner.sys_capture is system
        assert (
            owner._far_sink_holder is holder and holder.target == system.ingest_frames
        )
        assert raw.is_durably_closed and not system.is_durably_closed
        assert session.active_marker_path.exists() and session.session_dir.exists()
        assert not owner._post_processing_pending
        assert not (
            session.session_dir.parent / ".discarded" / session.session_dir.name
        ).exists()
        retained = owner._resource_graph.quarantined()
        assert {id(item.resource) for item in retained.values()} >= {
            id(source),
            id(system),
            id(holder),
            id(session),
            id(batch),
            id(raw),
        }
        assert all(
            item.operation_id == first.operation_id for item in retained.values()
        )
        assert owner.resource_snapshot.state.value == "quarantined"
        cleanup_synthetic(owner, source, system, raw, batch)


async def test_primary_aec_failure_retains_actual_raw_writer_failure_evidence():
    async with native_pipeline(sys_audio=True) as owner:
        source, system, raw = owner.aec_capture, owner.sys_capture, owner.audio_recorder
        batch = owner._batch
        stream_close, file_close = source._stream.close, raw._sound_file.close

        def source_failure():
            stream_close()
            raise OSError("primary AEC close failure")

        def archive_failure():
            file_close()
            raise OSError("secondary raw archive close failure")

        with (
            patch.object(source._stream, "close", side_effect=source_failure),
            patch.object(raw._sound_file, "close", side_effect=archive_failure),
            pytest.raises(
                AECTerminalError, match="primary AEC close failure"
            ) as failure,
        ):
            owner.stop()
        assert "Independent raw archive remains incomplete" in failure.value.__notes__
        assert raw.disk_write_failed and not raw.is_durably_closed
        assert raw._output_path.with_name(
            raw._output_path.name + ".incomplete"
        ).exists()
        assert owner.audio_recorder is raw and owner.sys_capture is system
        assert owner.session.active_marker_path.exists()
        cleanup_synthetic(owner, source, system, raw, batch)


@pytest.mark.parametrize("archive", ["raw", "system"])
async def test_actual_archive_close_false_blocks_owner_finalization(archive):
    async with native_pipeline(sys_audio=True) as owner:
        source, system, raw = owner.aec_capture, owner.sys_capture, owner.audio_recorder
        session, batch = owner.session, owner._batch
        resource = raw if archive == "raw" else system
        sound_file, writer = resource._sound_file, resource._writer_thread
        close, closers = sound_file.close, []

        def failed_close():
            closers.append(threading.current_thread())
            close()
            raise OSError("synthetic archive failure")

        with (
            patch.object(sound_file, "close", side_effect=failed_close),
            patch.object(batch, "terminate", wraps=batch.terminate) as flush,
            patch.object(session, "finalize", wraps=session.finalize) as finalize,
            pytest.raises(
                RuntimeError, match=f"{archive} archive close is unproven"
            ) as first,
        ):
            owner.stop()
        assert closers == [writer] and resource.disk_write_failed
        assert not resource.is_durably_closed and source._terminal_outcome.ok
        if archive == "system":
            assert isinstance(first.value, SystemAudioTerminalError)
            assert system._terminal_error is first.value
            assert system.terminal_outcome is first.value.outcome
            assert first.value.outcome.writer_terminated
            assert system._writer_thread is writer and writer is not None
            assert not writer.is_alive()
            with pytest.raises(SystemAudioTerminalError) as replayed:
                system.stop()
            assert replayed.value is first.value
            assert closers == [writer]
        assert owner.audio_recorder is raw and owner.sys_capture is system
        assert session.active_marker_path.exists()
        assert resource._output_path.with_name(
            resource._output_path.name + ".incomplete"
        ).exists()
        flush.assert_not_called()
        finalize.assert_not_called()
        with pytest.raises(RuntimeError) as repeated:
            owner.discard()
        assert repeated.value is first.value and closers == [writer]
        cleanup_synthetic(owner, source, system, raw, batch)


async def test_dependent_boundary_failure_retains_owner_graph_after_source_proof():
    async with native_pipeline(sys_audio=True) as owner:
        source, system, raw = owner.aec_capture, owner.sys_capture, owner.audio_recorder
        holder, batch, session = owner._far_sink_holder, owner._batch, owner.session
        system_writer = system._writer_thread
        boundary = SystemRoutingBoundary()
        owner._system_boundary = holder.boundary = boundary
        quiesce = boundary.quiesce
        error = OSError("synthetic boundary retirement failure")

        def failed_retirement(*args, **kwargs):
            quiesce(*args, **kwargs)
            raise error

        with (
            patch.object(boundary, "quiesce", side_effect=failed_retirement),
            patch.object(source, "stop", wraps=source.stop) as stop_source,
            patch.object(system, "stop", wraps=system.stop) as stop_system,
            patch.object(raw, "stop", wraps=raw.stop) as stop_raw,
            patch.object(batch, "terminate", wraps=batch.terminate) as flush,
            patch.object(session, "finalize", wraps=session.finalize) as finalize,
            patch.object(
                session, "write_end_header", wraps=session.write_end_header
            ) as header,
            patch.object(
                owner, "_runtime_status", wraps=owner._runtime_status
            ) as status,
        ):
            with pytest.raises(OSError) as caught:
                owner.stop()
            assert caught.value is error and owner._terminal_error is error
            assert source._terminal_outcome.ok
            outcome = system.terminal_outcome
            assert outcome is not None and outcome.ok
            assert outcome.file_closed and outcome.archive_complete
            assert outcome.writer_terminated and system.is_durably_closed
            assert system._writer_thread is None and not system_writer.is_alive()
            assert raw.is_durably_closed
            assert owner.aec_capture is source and owner._far_sink_holder is holder
            assert holder.target == system.ingest_frames and owner.sys_capture is system
            assert owner.audio_recorder is raw and owner._batch is batch
            assert owner.session is session and session.active_marker_path.exists()
            assert not owner._post_processing_pending
            retained = owner._resource_graph.quarantined()
            assert {id(item.resource) for item in retained.values()} >= {
                id(source),
                id(system),
                id(raw),
                id(holder),
                id(batch),
                id(session),
            }
            assert owner.resource_snapshot.state.value == "quarantined"
            flush.assert_not_called()
            finalize.assert_not_called()
            header.assert_not_called()
            assert not any(call.args == ("Stopped",) for call in status.call_args_list)
            assert (
                stop_source.call_count
                == stop_system.call_count
                == stop_raw.call_count
                == 1
            )

            for operation in (owner.stop, owner.discard):
                with pytest.raises(OSError) as replayed:
                    operation()
                assert replayed.value is error
            assert (
                stop_source.call_count
                == stop_system.call_count
                == stop_raw.call_count
                == 1
            )
            flush.assert_not_called()
            finalize.assert_not_called()
            header.assert_not_called()
            assert not any(call.args == ("Stopped",) for call in status.call_args_list)
        cleanup_synthetic(owner, source, system, raw, batch)


async def test_blocked_actual_dsp_retains_strict_boundary_and_shared_deadline():
    async with native_pipeline(sys_audio=True) as owner:
        source, system, raw = owner.aec_capture, owner.sys_capture, owner.audio_recorder
        holder, batch = owner._far_sink_holder, owner._batch
        boundary = SystemRoutingBoundary()
        owner._system_boundary = holder.boundary = boundary
        entered, release = threading.Event(), threading.Event()
        process = source._apm.process_stream

        def blocked(frame):
            entered.set()
            assert release.wait(2.0)
            process(frame)

        source._apm.process_stream = blocked
        source._stream.feed(np.full((480, 2), 0.1, np.float32))
        assert entered.wait(1.0)
        token = bind_deadline(owner)
        started = time.monotonic()
        try:
            with (
                patch.object(boundary, "quiesce", wraps=boundary.quiesce) as quiesce,
                patch.object(batch, "terminate", wraps=batch.terminate) as flush,
                pytest.raises(AECTerminalError) as failure,
            ):
                owner.stop()
            assert time.monotonic() - started < 0.5
            assert failure.value.outcome.callbacks_terminated
            assert not failure.value.outcome.dsp_terminated
            quiesce.assert_not_called()
            flush.assert_not_called()
            assert boundary.epoch == 0 and holder._target == system.ingest_frames
            assert owner.aec_capture is source and owner.sys_capture is system
            assert source._processing_thread.is_alive() and not system.is_durably_closed
            assert owner.session.active_marker_path.exists()
            assert all(
                item.operation_id == token.operation_id
                and item.generation == token.generation
                for item in owner._resource_graph.quarantined().values()
            )
        finally:
            release.set()
            cleanup_synthetic(owner, source, system, raw, batch)
            owner.release_operation(token.operation_id)


async def test_healthy_source_quiesces_before_actual_final_tail_flush():
    async with native_pipeline(sys_audio=True) as owner:
        source, system = owner.aec_capture, owner.sys_capture
        batch = owner._batch
        inject_mic_burst(owner, amplitude=2400, loud_chunks=5, silent_chunks=0)
        assert source.buffer_seconds > 0
        flush = batch.terminate
        observations = []

        def observed(mic, sys_cap, **kwargs):
            observations.append((mic, sys_cap, source._terminal_outcome))
            assert source._terminal_outcome.ok and source._processing_thread is None
            assert source.buffer_seconds > 0
            return flush(mic, sys_cap, **kwargs)

        with patch.object(batch, "terminate", side_effect=observed):
            owner.stop()
        assert len(observations) == 1 and observations[0][:2] == (source, system)
        assert source.buffer_seconds == 0 and system.is_durably_closed


@pytest.mark.parametrize("worker", ["poll", "pause"])
async def test_actual_owner_worker_join_is_bounded_and_retains_live_thread(worker):
    async with native_pipeline(sys_audio=True) as owner:
        source, system, raw = owner.aec_capture, owner.sys_capture, owner.audio_recorder
        batch = owner._batch
        entered, release = threading.Event(), threading.Event()
        method = batch.poll_drain if worker == "poll" else batch.pause_drain

        def blocked(*args, **kwargs):
            entered.set()
            assert release.wait(2.0)
            return method(*args, **kwargs)

        if worker == "poll":
            owner._stop_event.set()
            owner._poll_thread.join(timeout=1.0)
            assert not owner._poll_thread.is_alive()
            owner._stop_event.clear()
            owner._default_cfg().VAD_POLL_INTERVAL_MS = 1
        attribute = "poll_drain" if worker == "poll" else "pause_drain"
        with patch.object(batch, attribute, side_effect=blocked):
            if worker == "poll":
                owner._poll_thread = threading.Thread(target=owner._poll_loop)
                owner._poll_thread.start()
            else:
                owner.pause()
            assert entered.wait(1.0)
            thread = (
                owner._poll_thread if worker == "poll" else owner._pause_drain_thread
            )
            token = bind_deadline(owner)
            started = time.monotonic()
            try:
                with pytest.raises(RuntimeError, match="remains in flight") as first:
                    owner.stop()
                assert time.monotonic() - started < 0.5 and thread.is_alive()
                assert (
                    owner._poll_thread
                    if worker == "poll"
                    else owner._pause_drain_thread
                ) is thread
                assert owner.aec_capture is source and source._terminal_outcome is None
                assert owner.session.active_marker_path.exists()
                assert any(
                    item.resource is thread
                    for item in owner._resource_graph.quarantined().values()
                )
                with pytest.raises(RuntimeError) as repeated:
                    owner.discard()
                assert repeated.value is first.value
            finally:
                release.set()
                thread.join(timeout=2.0)
                assert not thread.is_alive()
                source.stop()
                cleanup_synthetic(owner, source, system, raw, batch)
                owner.release_operation(token.operation_id)


async def test_poll_and_pause_join_share_one_absolute_budget():
    async with native_pipeline(sys_audio=True) as owner:
        source, system, raw = owner.aec_capture, owner.sys_capture, owner.audio_recorder
        batch = owner._batch
        owner._stop_event.set()
        owner._poll_thread.join(timeout=1.0)
        assert not owner._poll_thread.is_alive()
        owner._stop_event.clear()
        owner._default_cfg().VAD_POLL_INTERVAL_MS = 1
        poll_entered, pause_entered = threading.Event(), threading.Event()
        poll_release, pause_release = threading.Event(), threading.Event()
        poll, pause = batch.poll_drain, batch.pause_drain

        def blocked_poll(*args, **kwargs):
            poll_entered.set()
            assert poll_release.wait(2.0)
            return poll(*args, **kwargs)

        def blocked_pause(*args, **kwargs):
            pause_entered.set()
            assert pause_release.wait(2.0)
            return pause(*args, **kwargs)

        with (
            patch.object(batch, "poll_drain", side_effect=blocked_poll),
            patch.object(batch, "pause_drain", side_effect=blocked_pause),
        ):
            owner._poll_thread = threading.Thread(target=owner._poll_loop)
            owner._poll_thread.start()
            assert poll_entered.wait(1.0)
            owner.pause()
            assert pause_entered.wait(1.0)
            token = bind_deadline(owner, seconds=0.2)
            timer = threading.Timer(0.12, poll_release.set)
            timer.start()
            started = time.monotonic()
            try:
                with pytest.raises(RuntimeError, match="pause transcript drain"):
                    owner.stop()
                assert time.monotonic() - started < 0.28
                assert not owner._poll_thread.is_alive()
                assert owner._pause_drain_thread.is_alive()
                assert source._terminal_outcome is None
                assert owner.session.active_marker_path.exists()
            finally:
                poll_release.set()
                pause_release.set()
                timer.cancel()
                timer.join(timeout=1.0)
                for thread in (owner._poll_thread, owner._pause_drain_thread):
                    thread.join(timeout=2.0)
                    assert not thread.is_alive()
                source.stop()
                cleanup_synthetic(owner, source, system, raw, batch)
                owner.release_operation(token.operation_id)


@pytest.mark.parametrize("failure_kind", ["blocked", "future-error"])
async def test_actual_batch_terminal_failure_retains_executor_and_fences_late_text(
    failure_kind,
):
    from scarecrow.batching import BatchTerminalError
    from scarecrow.transcriber import client

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        batch, session = owner._batch, owner.session
        source, system, raw = owner.aec_capture, owner.sys_capture, owner.audio_recorder
        entered, release = threading.Event(), threading.Event()
        rpc = client.stt_pcm
        primary = KeyboardInterrupt("synthetic neural future failure")
        owner._on_batch_transcript("prior committed words", 3, session=session)
        session.force_flush()

        def neural(*args, **kwargs):
            entered.set()
            if failure_kind == "future-error":
                raise primary
            assert release.wait(2.0)
            return rpc(*args, **kwargs)

        terminate = batch.terminate

        def fail_batch_after_source_close(mic, system, *, deadline, **kwargs):
            # Exercise the batch failure after real source closure, without
            # racing source fsync against an unrelated 150 ms Stop deadline.
            assert source._terminal_outcome.ok and system.terminal_outcome.ok
            assert raw.is_durably_closed and time.monotonic() < deadline
            if failure_kind == "blocked":
                deadline = time.monotonic()
            return terminate(mic, system, deadline=deadline, **kwargs)

        with (
            patch.object(client, "stt_pcm", side_effect=neural),
            patch.object(batch, "terminate", side_effect=fail_batch_after_source_close),
        ):
            assert batch.submit("mic", np.full(16000, 0.2, np.float32), 7)
            assert entered.wait(1.0)
            future = batch.snapshot.pending_futures[0]
            executor = batch._impl._jobs.executor
            if failure_kind == "future-error":
                with pytest.raises(KeyboardInterrupt) as failed:
                    future.result(timeout=1.0)
                assert failed.value is primary
            first = owner._runtime.dispatch_capture_operation(
                OperationKind.STOP,
                lambda _token: owner.stop(),
                operation_id=f"batch-{failure_kind}",
            )
            try:
                from tests.native_pipeline_harness import _bounded_wait

                _bounded_wait(first.future.done, "batch failure response")
                assert not first.wait(0).ok
                _bounded_wait(
                    lambda: (
                        owner._terminal_done
                        and owner.resource_snapshot.state.value == "quarantined"
                    ),
                    "terminal worker retention before observing its proof",
                )
                error = owner._terminal_error
                assert isinstance(error, BatchTerminalError)
                assert error.outcome.resources.executor is executor
                assert future in error.outcome.resources.futures
                assert owner._batch is batch and owner.session is session
                assert owner.aec_capture is source and owner.sys_capture is system
                assert owner.audio_recorder is raw and raw.is_durably_closed
                assert session.active_marker_path.exists()
                assert not owner.post_processing_pending
                assert owner.resource_snapshot.state.value == "quarantined"
                if failure_kind == "blocked":
                    assert not future.done() and not error.outcome.executor_terminated
                    assert error.outcome.deadline_exceeded
                else:
                    assert primary in error.outcome.errors and future.done()
                for operation in (owner.stop, owner.discard):
                    with pytest.raises(BatchTerminalError) as replayed:
                        operation()
                    assert replayed.value is error
                release.set()
                try:
                    future.result(timeout=1.0)
                except KeyboardInterrupt as caught:
                    assert caught is primary
                executor.shutdown(wait=True)
                owner._on_batch_transcript("late forbidden words", 9, session=session)
                session.force_flush()
                persisted = session.transcript_path.read_text()
                assert "late forbidden words" not in persisted
                assert "prior committed words" in persisted and owner.word_count == 3
                assert batch._impl._jobs.executor is executor
                with pytest.raises(BatchTerminalError) as guarded:
                    batch.submit("mic", np.ones(16000, np.float32), 9)
                assert guarded.value is error
            finally:
                release.set()
                executor.shutdown(wait=True)


@pytest.mark.parametrize("effect", ["write_end_header", "finalize", "finalize_rename"])
async def test_actual_session_finalization_error_is_cached_and_retains_marker(effect):
    async with native_pipeline(sys_audio=True) as owner:
        batch, session = owner._batch, owner.session
        source, raw = owner.aec_capture, owner.audio_recorder
        primary = OSError(f"synthetic {effect} failure")
        if effect == "finalize_rename":
            session.set_pending_name("Pending Name")
            with (
                patch.object(session, effect, side_effect=primary) as failed,
                patch.object(
                    owner, "_runtime_status", wraps=owner._runtime_status
                ) as status,
            ):
                result = owner.stop()
                assert result == str(session.session_dir)
                assert failed.call_count == 1
                assert owner.post_processing_pending
                assert session.active_marker_path.exists()
                assert session.pending_rename_target() == (
                    f"{session.session_dir.name[:19]}_pending-name"
                )
                assert any(
                    call.kwargs.get("warning")
                    and f"synthetic {effect} failure" in call.args[0]
                    for call in status.call_args_list
                )
            owner.complete_postprocessing()
            assert not session.active_marker_path.exists()
            return

        with patch.object(session, effect, side_effect=primary) as failed:
            with pytest.raises(OSError) as caught:
                owner.stop()
            assert caught.value is primary
            assert owner._batch is batch and owner.aec_capture is source
            assert owner.audio_recorder is raw and raw.is_durably_closed
            assert (
                session.active_marker_path.exists()
                and not owner.post_processing_pending
            )
            assert owner.resource_snapshot.state.value == "quarantined"
            with pytest.raises(OSError) as replayed:
                owner.discard()
            assert replayed.value is primary and failed.call_count == 1


async def test_healthy_typed_stop_is_exactly_once_and_does_not_expire_on_replay():
    async with native_pipeline(sys_audio=True) as owner:
        batch, session = owner._batch, owner.session
        with patch.object(batch, "terminate", wraps=batch.terminate) as terminal:
            result = owner.stop()
            assert owner.stop() == owner.discard() == result
            assert terminal.call_count == 1
            assert terminal.call_args.kwargs["flush"] is True
            assert batch._impl._terminal_outcome.ok
            assert owner.post_processing_pending and session.active_marker_path.exists()
            owner.complete_postprocessing()
            assert not session.active_marker_path.exists()


async def test_actual_discard_closes_session_before_relocation_and_replays_once():
    async with native_pipeline(sys_audio=True) as owner:
        session, batch = owner.session, owner._batch
        source, handle = session.session_dir, session._transcript_file
        target = source.parent / ".discarded" / source.name
        rename = Path.rename
        observations = []

        def relocate(path, destination):
            if path == source:
                observations.append(handle.closed)
                assert handle.closed and session._transcript_file is None
                assert session.active_marker_path.exists()
                assert owner.resource_snapshot.state.value != "closed"
            return rename(path, destination)

        with (
            patch.object(handle, "close", wraps=handle.close) as close,
            patch.object(Path, "rename", autospec=True, side_effect=relocate),
            patch.object(batch, "terminate", wraps=batch.terminate) as terminate,
        ):
            assert owner.discard() == str(target)
            assert owner.stop() == owner.discard() == str(target)
            assert close.call_count == terminate.call_count == 1
            assert terminate.call_args.kwargs["flush"] is False
        assert observations == [True] and not source.exists()
        assert target.exists() and not (target / ".active").exists()
        assert owner.resource_snapshot.state.value == "closed"


@pytest.mark.parametrize("failure", ["close", "relocation", "rollback"])
async def test_actual_discard_failure_retains_session_and_primary_once(failure):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        session, batch = owner.session, owner._batch
        aec, raw = owner.aec_capture, owner.audio_recorder
        source, handle = session.session_dir, session._transcript_file
        target = source.parent / ".discarded" / source.name
        primary = OSError(f"synthetic discard {failure} failure")
        rename, unlink = Path.rename, Path.unlink
        close_count = []

        def close():
            close_count.append(True)
            if failure == "close":
                raise primary
            original_close()

        def relocate(path, destination):
            if path == source and failure == "relocation":
                assert handle.closed
                raise primary
            if path == target and failure == "rollback":
                raise OSError("synthetic rollback failure")
            return rename(path, destination)

        def remove(path, *args, **kwargs):
            if path == target / ".active" and failure == "rollback":
                assert handle.closed
                raise primary
            return unlink(path, *args, **kwargs)

        original_close = handle.close
        with (
            patch.object(handle, "close", side_effect=close),
            patch.object(Path, "rename", autospec=True, side_effect=relocate),
            patch.object(Path, "unlink", autospec=True, side_effect=remove),
        ):
            with pytest.raises(OSError) as caught:
                owner.discard()
            assert caught.value is primary and owner._terminal_error is primary
            for operation in (owner.discard, owner.stop):
                with pytest.raises(OSError) as replayed:
                    operation()
                assert replayed.value is primary
            assert close_count == [True]
            assert owner.session is session and owner._batch is batch
            assert owner.aec_capture is aec and owner.audio_recorder is raw
            assert raw.is_durably_closed and not owner.post_processing_pending
            assert owner.resource_snapshot.state.value == "quarantined"
            preserved = target if failure == "rollback" else source
            assert preserved.exists() and (preserved / ".active").exists()
            assert target.exists() == (failure == "rollback")
            before = session.transcript_path.read_text() if source.exists() else None
            words = owner.word_count
            owner._on_batch_transcript(
                "forbidden late discard text", 8, session=session
            )
            assert owner.word_count == words
            if before is not None:
                assert session.transcript_path.read_text() == before
            events = owner._runtime.drain_events()
            messages = [event.payload.get("message", "") for event in events]
            assert "Discarded" not in messages
            if failure != "close":
                assert any(str(preserved) in message for message in messages)
            if failure == "rollback":
                assert any("rollback failed" in note for note in primary.__notes__)
        if not handle.closed:
            handle.close()


@pytest.mark.parametrize("action", ["stop", "discard"])
async def test_concurrent_timeout_freezes_failure_before_opaque_close_returns(action):
    from tests.native_pipeline_harness import _bounded_wait

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        session, batch = owner.session, owner._batch
        source, raw = owner.aec_capture, owner.audio_recorder
        entered, release = threading.Event(), threading.Event()
        close = session._transcript_file.close

        def opaque_close():
            entered.set()
            assert release.wait(5.0)
            close()

        # The deadline must outlast teardown up to the close under suite load,
        # then expire while the close is blocked.
        with patch.object(session._transcript_file, "close", side_effect=opaque_close):
            first = owner._runtime.dispatch_capture_operation(
                OperationKind.STOP if action == "stop" else OperationKind.DISCARD,
                lambda _token: getattr(owner, action)(),
                operation_id="opaque-session-finalize",
                deadline=1.0,
            )
            assert entered.wait(2.0)
            try:
                with pytest.raises(TimeoutError) as waiter:
                    owner.stop()
                assert not first.wait(2.0).ok
                primary = waiter.value
                assert owner._terminal_error is primary
                release.set()
                _bounded_wait(
                    lambda: owner._terminal_done, "opaque terminal worker exit"
                )
                assert owner._terminal_error is primary
                assert owner._batch is batch and owner.aec_capture is source
                assert owner.audio_recorder is raw and raw.is_durably_closed
                assert session.active_marker_path.exists()
                assert not owner.post_processing_pending
                assert owner.resource_snapshot.state.value == "quarantined"
                with pytest.raises(TimeoutError) as replayed:
                    owner.discard()
                assert replayed.value is primary
                assert not any(
                    event.payload.get("message") == "Stopped"
                    for event in owner._runtime.drain_events()
                )
            finally:
                release.set()

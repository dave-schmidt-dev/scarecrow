"""Actual native owner consumes system proof before independent boundary locks."""

from __future__ import annotations

import contextlib
import queue
import threading
import time
from unittest.mock import patch

import numpy as np
import pytest

from scarecrow.capture_lifecycle import OperationKind, OperationToken
from scarecrow.system_audio_terminal import SystemAudioTerminalError
from scarecrow.system_routing_boundary import SourceSpan, SystemRoutingBoundary
from tests.native_pipeline_harness import native_pipeline


def deadline(owner, seconds=0.08):
    now = time.monotonic()
    token = OperationToken(
        "system-terminal",
        owner._capture_generation + 1,
        OperationKind.STOP,
        now,
        now + seconds,
    )
    owner.bind_operation(token)
    return token.deadline


def bind_boundary(owner):
    capture = owner.sys_capture
    events = []

    class Provenance:
        position = 0

        def callback_span(self, count, epoch):
            span = SourceSpan(
                "fixture-system",
                1,
                self.position,
                count,
                capture._sample_rate,
                1,
                0,
                epoch,
            )
            self.position += count
            return span

    boundary = SystemRoutingBoundary(provenance=Provenance(), publish=events.append)
    boundary.bind(capture, generation=1, segment=1)
    boundary.known = True
    owner._system_boundary = boundary
    return boundary, events


def handles(owner):
    return owner.sys_capture, owner._far_sink_holder, owner.session, owner._batch


def independent(owner):
    aec = owner.aec_capture
    assert aec.stop(deadline=time.monotonic() + 1.0).ok
    owner._aec_capture = None
    return aec


def run_thread(callback):
    errors = []

    def run():
        try:
            callback()
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


def hold(lock):
    entered, release = threading.Event(), threading.Event()

    def run():
        with lock:
            entered.set()
            assert release.wait(2.0)

    thread, errors = run_thread(run)
    assert entered.wait(1.0)
    return thread, errors, release


def wait_for(predicate):
    until = time.monotonic() + 1.0
    while not predicate():
        assert time.monotonic() < until
        time.sleep(0.001)


def retained(owner, system, holder, session, batch, boundary, prior_epoch):
    assert owner.sys_capture is system and owner._far_sink_holder is holder
    assert holder.target == system.ingest_frames
    assert owner.session is session and owner._batch is batch
    assert owner._system_boundary is boundary and boundary.capture is system
    assert boundary.epoch == prior_epoch and boundary._closed_segment == 0
    assert session.active_marker_path.exists() and not owner.post_processing_pending
    assert owner.resource_snapshot.state.value == "quarantined"
    resources = {
        id(item.resource) for item in owner._resource_graph.quarantined().values()
    }
    assert resources >= {id(system), id(holder), id(session), id(batch), id(boundary)}


def replay(owner, error):
    for operation in (owner.stop, owner.discard):
        with pytest.raises(type(error)) as repeated:
            operation()
        assert repeated.value is error


def cleanup(owner, system, batch):
    """Replay the typed failure, then release only proven synthetic workers."""
    if system.terminal_outcome is not None and not system.terminal_outcome.ok:
        with pytest.raises(SystemAudioTerminalError) as repeated:
            system.stop()
        assert repeated.value is system._terminal_error
        writer = system._writer_thread
        if writer is not None and writer.is_alive():
            system._shutdown_requested.set()
            with contextlib.suppress(queue.Full):
                system._write_queue.put_nowait(None)
            writer.join(1.0)
            assert not writer.is_alive()
        assert system._incomplete_marker_path.exists()
    else:
        system.stop(deadline=time.monotonic() + 1.0)
    owner.audio_recorder.stop()
    batch.shutdown(wait=True)
    owner._transcriber.shutdown()


@pytest.mark.parametrize("lock_name", ["processing_lock", "_lock"])
async def test_independent_system_boundary_lock_timeout_retains_owner_and_one_budget(
    lock_name,
):
    async with native_pipeline(sys_audio=True) as owner:
        independent(owner)
        system, holder, session, batch = handles(owner)
        boundary, events = bind_boundary(owner)
        lock_thread, lock_errors, release = hold(getattr(boundary, lock_name))
        absolute = deadline(owner)
        try:
            with (
                patch.object(system, "stop", wraps=system.stop) as source_stop,
                patch.object(boundary, "quiesce", wraps=boundary.quiesce) as quiesce,
                patch.object(batch, "flush_final", wraps=batch.flush_final) as flush,
                patch.object(session, "finalize", wraps=session.finalize) as finalize,
                patch.object(
                    owner, "_runtime_status", wraps=owner._runtime_status
                ) as status,
                pytest.raises(TimeoutError, match="system boundary") as first,
            ):
                owner.stop()
            assert time.monotonic() <= absolute + 0.2
            assert source_stop.call_args.kwargs == {"deadline": absolute}
            assert quiesce.call_args.kwargs == {"deadline": absolute}
            assert system.terminal_outcome.ok and system.is_durably_closed
            assert owner.audio_recorder.is_durably_closed
            retained(owner, system, holder, session, batch, boundary, 0)
            assert boundary.known and not events and not boundary._events
            flush.assert_not_called()
            finalize.assert_not_called()
            assert not any(call.args == ("Stopped",) for call in status.call_args_list)
            replay(owner, first.value)
            # A failed second lock acquisition must release the first lock.
            if lock_name == "_lock":
                assert boundary.processing_lock.acquire(timeout=0.01)
                boundary.processing_lock.release()
        finally:
            release.set()
            lock_thread.join(1.0)
        assert not lock_thread.is_alive() and not lock_errors
        cleanup(owner, system, batch)


@pytest.mark.parametrize("blocked", ["policy", "tail"])
async def test_independent_admitted_system_callback_fails_before_boundary_mutation(
    blocked,
):
    async with native_pipeline(sys_audio=True) as owner:
        independent(owner)
        system, holder, session, batch = handles(owner)
        boundary, events = bind_boundary(owner)
        entered, release = threading.Event(), threading.Event()
        original_tail = system._ingest_tail
        lock_thread = None

        def tail(pcm):
            entered.set()
            assert release.wait(2.0)
            original_tail(pcm)

        with patch.object(
            system,
            "_ingest_tail",
            side_effect=tail if blocked == "tail" else original_tail,
        ):
            if blocked == "policy":
                lock_thread, lock_errors, lock_release = hold(boundary._lock)
                ingest, ingest_errors = run_thread(
                    lambda: system.ingest_frames(np.ones(480, np.float32))
                )
                wait_for(lambda: system._ingest_inflight == 1)
            else:
                ingest, ingest_errors = run_thread(
                    lambda: boundary.callback(
                        np.ones(480, np.float32), system.ingest_frames
                    )
                )
                assert entered.wait(1.0)
            absolute = deadline(owner)
            writer, buffer = system._writer_thread, system._transcription_buffer
            try:
                with (
                    patch.object(
                        boundary, "quiesce", wraps=boundary.quiesce
                    ) as quiesce,
                    patch.object(
                        batch, "flush_final", wraps=batch.flush_final
                    ) as flush,
                    patch.object(
                        session, "finalize", wraps=session.finalize
                    ) as finalize,
                    pytest.raises(SystemAudioTerminalError) as first,
                ):
                    owner.stop()
                assert time.monotonic() <= absolute + 0.2
                assert not first.value.outcome.ingestion_terminated
                assert system._writer_thread is writer and writer.is_alive()
                assert system._transcription_buffer is buffer
                assert not system._shutdown_requested.is_set()
                assert system._incomplete_marker_path.exists()
                retained(owner, system, holder, session, batch, boundary, 0)
                assert not events and boundary.known
                quiesce.assert_not_called()
                flush.assert_not_called()
                finalize.assert_not_called()
                replay(owner, first.value)
            finally:
                release.set()
                if lock_thread is not None:
                    lock_release.set()
                    lock_thread.join(1.0)
                    assert not lock_thread.is_alive() and not lock_errors
                ingest.join(1.0)
            assert not ingest.is_alive() and not ingest_errors
        cleanup(owner, system, batch)


@pytest.mark.parametrize("failure", ["write", "close"])
async def test_actual_system_archive_failure_keeps_boundary_holder_graph_and_session(
    failure,
):
    async with native_pipeline(sys_audio=True) as owner:
        system, holder, session, batch = handles(owner)
        boundary, events = bind_boundary(owner)
        file = system._sound_file
        close, closers = file.close, []

        def close_effect():
            closers.append(threading.current_thread())
            close()
            if failure == "close":
                raise OSError("synthetic system close failure")

        def write_effect(_pcm):
            raise OSError("synthetic system write failure")

        with (
            patch.object(file, "close", side_effect=close_effect),
            patch.object(file, "write", side_effect=write_effect)
            if failure == "write"
            else contextlib.nullcontext(),
            patch.object(batch, "flush_final", wraps=batch.flush_final) as flush,
            patch.object(session, "finalize", wraps=session.finalize) as finalize,
            patch.object(
                owner, "_runtime_status", wraps=owner._runtime_status
            ) as status,
        ):
            boundary.callback(np.ones(480, np.float32), system.ingest_frames)
            writer = system._writer_thread
            deadline(owner, 1.0)
            with pytest.raises(SystemAudioTerminalError) as first:
                owner.stop()
            assert first.value is system._terminal_error
            assert first.value.outcome.file_closed is (failure == "write")
            assert not first.value.outcome.archive_complete
            assert system._sound_file is file and system._writer_thread is writer
            assert not writer.is_alive() and closers == [writer]
            assert system._incomplete_marker_path.exists()
            assert owner.aec_capture._terminal_outcome.ok
            assert owner.audio_recorder.is_durably_closed
            retained(owner, system, holder, session, batch, boundary, 0)
            assert not events and boundary.known
            flush.assert_not_called()
            finalize.assert_not_called()
            assert not any(call.args == ("Stopped",) for call in status.call_args_list)
            replay(owner, first.value)
            assert closers == [writer]
        cleanup(owner, system, batch)


async def test_healthy_owner_stops_aec_system_raw_then_boundary_before_tail_drain():
    async with native_pipeline(sys_audio=True) as owner:
        aec, system, raw, batch = (
            owner.aec_capture,
            owner.sys_capture,
            owner.audio_recorder,
            owner._batch,
        )
        boundary, _events = bind_boundary(owner)
        order, observed = [], []
        boundary.callback(np.full(24000, 0.25, np.float32), system.ingest_frames)
        buffered = system.buffer_seconds
        assert buffered == pytest.approx(0.5)
        absolute = deadline(owner, 1.0)

        def effect(name, actual):
            def call(*args, **kwargs):
                order.append(name)
                result = actual(*args, **kwargs)
                if name == "system":
                    observed.append(system.buffer_seconds)
                return result

            return call

        with (
            patch.object(aec, "stop", side_effect=effect("aec", aec.stop)) as aec_stop,
            patch.object(
                system, "stop", side_effect=effect("system", system.stop)
            ) as system_stop,
            patch.object(raw, "stop", side_effect=effect("raw", raw.stop)),
            patch.object(
                boundary, "quiesce", side_effect=effect("boundary", boundary.quiesce)
            ) as quiesce,
            patch.object(
                batch, "flush_final", side_effect=effect("flush", batch.flush_final)
            ),
        ):
            owner.stop()
        assert order == ["aec", "system", "raw", "boundary", "flush"]
        assert (
            aec_stop.call_args.kwargs
            == system_stop.call_args.kwargs
            == quiesce.call_args.kwargs
            == {"deadline": absolute}
        )
        assert observed == [buffered] and system.terminal_outcome.ok
        assert system.is_durably_closed and raw.is_durably_closed
        assert owner.sys_capture is None and owner._far_sink_holder is None
        assert owner.post_processing_pending


@pytest.mark.parametrize("lock_name", ["processing_lock", "_lock"])
async def test_standalone_lock_timeout_retains_boundary_capture_and_offsets(
    lock_name,
):
    async with native_pipeline(sys_audio=True) as owner:
        independent(owner)
        system = owner.sys_capture
        boundary, events = bind_boundary(owner)
        boundary.close_requested = True
        boundary._event("prior")
        pending = boundary._events
        prior = (
            boundary.epoch,
            boundary._closed_segment,
            boundary._source,
            boundary._end_sample,
        )
        thread, errors, release = hold(getattr(boundary, lock_name))
        try:
            with pytest.raises(TimeoutError, match="system boundary"):
                boundary.close_system(deadline=time.monotonic() + 0.04)
            assert system.terminal_outcome.ok and system.is_durably_closed
            assert boundary.capture is system and boundary.close_requested
            assert prior == (
                boundary.epoch,
                boundary._closed_segment,
                boundary._source,
                boundary._end_sample,
            )
            assert boundary._events is pending and len(pending) == 1 and not events
        finally:
            release.set()
            thread.join(1.0)
        assert not thread.is_alive() and not errors
        owner.stop()


async def test_standalone_failed_system_close_replays_without_false_closed_segment():
    async with native_pipeline(sys_audio=True) as owner:
        system, batch = owner.sys_capture, owner._batch
        boundary, events = bind_boundary(owner)
        boundary.close_requested = True
        file, actual_close, closes = system._sound_file, system._sound_file.close, []

        def close():
            closes.append(True)
            actual_close()
            raise OSError("synthetic boundary file close failure")

        with patch.object(file, "close", side_effect=close):
            with pytest.raises(SystemAudioTerminalError) as first:
                boundary.close_system(deadline=time.monotonic() + 1.0)
            with pytest.raises(SystemAudioTerminalError) as repeated:
                boundary.close_system(deadline=time.monotonic() + 1.0)
            assert repeated.value is first.value and closes == [True]
            assert boundary.capture is system and boundary.close_requested
            assert boundary.epoch == boundary._closed_segment == 0 and not events
            assert system._incomplete_marker_path.exists()
            with pytest.raises(SystemAudioTerminalError) as owner_failure:
                owner.stop()
            assert owner_failure.value is first.value and closes == [True]
        cleanup(owner, system, batch)


async def test_non_cancelled_raw_close_cannot_advance_boundary_after_owner_deadline():
    async with native_pipeline(sys_audio=True) as owner:
        system, holder, session, batch = handles(owner)
        boundary, events = bind_boundary(owner)
        entered, release = threading.Event(), threading.Event()
        actual = owner.audio_recorder._sound_file.close

        def close():
            entered.set()
            assert release.wait(1.0)
            actual()

        absolute = deadline(owner, 0.08)
        token = owner.current_operation_token
        with patch.object(owner.audio_recorder._sound_file, "close", side_effect=close):
            stop, errors = run_thread(
                lambda: (owner.bind_operation(token), owner.stop())
            )
            assert entered.wait(1.0)
            wait_for(lambda: time.monotonic() > absolute)
            assert stop.is_alive()  # Raw file closure is explicitly noncancellable.
            release.set()
            stop.join(1.0)
        assert not stop.is_alive()
        assert len(errors) == 1 and isinstance(errors[0], TimeoutError)
        assert system.terminal_outcome.ok and owner.audio_recorder.is_durably_closed
        retained(owner, system, holder, session, batch, boundary, 0)
        assert boundary.known and not events
        replay(owner, errors[0])
        cleanup(owner, system, batch)


async def test_standalone_publication_failure_retains_prior_boundary_state():
    async with native_pipeline(sys_audio=True) as owner:
        boundary, _events = bind_boundary(owner)
        system = owner.sys_capture
        boundary.close_requested = True
        boundary._event("prior")
        pending = boundary._events
        with (
            patch.object(
                boundary, "publish", side_effect=OSError("publication failed")
            ),
            pytest.raises(OSError, match="publication failed"),
        ):
            boundary.close_system(deadline=time.monotonic() + 1.0)
        assert system.terminal_outcome.ok and boundary.capture is system
        assert (
            boundary.close_requested and boundary.epoch == boundary._closed_segment == 0
        )
        assert boundary._events is pending and len(pending) == 1
        owner.stop()

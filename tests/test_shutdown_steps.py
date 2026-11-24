"""Original shutdown oracles through actual native sources, batch and Session."""

from __future__ import annotations

import ast
import json
import threading
import time
from unittest.mock import patch

import numpy as np
import pytest

from scarecrow.batching import BatchTerminalError
from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime import RuntimeState
from scarecrow.session_layout import STT_GAPS
from scarecrow.transcriber import client
from tests.helpers import _read_jsonl, timeout_scale
from tests.native_pipeline_harness import (
    _bounded_wait,
    inject_mic_burst,
    native_pipeline,
)
from tests.python_source import function_sources

# Success-path waits return as soon as their event fires, so they only need to
# be finite on a loaded host.
_WAIT = 10.0 * timeout_scale()
# The stop deadline must still be open when stop reaches batch fencing, or a
# loaded host expires it first and the fence is never set. The blocked worker
# then keeps the deadline from being met, so the failure is still the deadline.
_STOP_DEADLINE = 3.0 * timeout_scale()


def _visible_failure(owner, error):
    events = owner._runtime.drain_events()
    messages = [str(event.payload) for event in events]
    assert any(str(error) in message for message in messages)
    assert not any(event.payload.get("message") == "Stopped" for event in events)
    assert owner._terminal_error is error
    assert owner.resource_snapshot.state.value == "quarantined"
    assert owner.session.active_marker_path.exists()
    assert not owner.post_processing_pending
    for action in (owner.stop, owner.discard):
        with pytest.raises(type(error)) as replay:
            action()
        assert replay.value is error


async def _archive_failure(archive, *, runtime_shutdown=False):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw, system, aec = owner.audio_recorder, owner.sys_capture, owner.aec_capture
        session, batch = owner.session, owner._batch
        source = raw if archive == "raw" else system
        writer, sound_file = source._writer_thread, source._sound_file
        close, closes = sound_file.close, []

        def failed_close():
            closes.append(threading.current_thread())
            close()
            raise OSError(f"synthetic {archive} disk close failure")

        with (
            patch.object(sound_file, "close", side_effect=failed_close),
            patch.object(batch, "terminate", wraps=batch.terminate) as terminal,
            patch.object(session, "finalize", wraps=session.finalize) as finalize,
        ):
            with pytest.raises(RuntimeError) as caught:
                owner.stop()
            error = caught.value
            _visible_failure(owner, error)
            terminal.assert_not_called()
            finalize.assert_not_called()
            assert closes == [writer] and not writer.is_alive()
            assert source.disk_write_failed and not source.is_durably_closed
            assert source._output_path.with_name(
                source._output_path.name + ".incomplete"
            ).exists()
            assert owner.audio_recorder is raw and owner.sys_capture is system
            assert owner.aec_capture is aec and owner.session is session
            assert aec._terminal_outcome.ok and raw._stream is None
            if runtime_shutdown:
                owner._runtime.shutdown()
                assert owner._runtime.state is RuntimeState.STOPPED
                assert owner._terminal_error is error
                assert owner.session is session and session.active_marker_path.exists()
                assert owner.resource_snapshot.state.value == "quarantined"
                assert closes == [writer]
                assert not owner.post_processing_pending
        batch.shutdown(wait=True)


async def _batch_failure(*, interrupt=False):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw = owner.audio_recorder
        aec, system_capture = owner.aec_capture, owner.sys_capture
        batch, session = owner._batch, owner.session
        entered, release = threading.Event(), threading.Event()
        rpc = client.stt_pcm
        primary = KeyboardInterrupt("synthetic neural future failure")

        def neural(*args, **kwargs):
            entered.set()
            if interrupt:
                raise primary
            assert release.wait(_WAIT)
            return rpc(*args, **kwargs)

        inject_mic_burst(owner, amplitude=8000, loud_chunks=5, silent_chunks=0)
        drain = owner.aec_capture.drain_buffer_with_spans()
        assert drain is not None and len(drain.audio) > 0
        owner._on_batch_transcript("prior committed text", 3, session=session)
        with patch.object(client, "stt_pcm", side_effect=neural):
            assert batch.submit("mic", drain.audio, 7, drain.span_map)
            assert entered.wait(_WAIT)
            future = batch.snapshot.pending_futures[0]
            assert batch._impl._jobs.spans[future].spans
            executor = batch._impl._jobs.executor
            handle = owner._runtime.dispatch_capture_operation(
                OperationKind.STOP,
                lambda _token: owner.stop(),
                operation_id="shutdown-batch-fault",
                deadline=_STOP_DEADLINE,
            )
            try:
                _bounded_wait(
                    lambda: batch._impl._ignore_batch_results,
                    "batch fencing before waiting",
                )
                if not interrupt:
                    assert not future.done()
                result = handle.wait(_WAIT)
                _bounded_wait(lambda: owner._terminal_done, "terminal completion")
                assert raw.is_durably_closed
                assert aec._terminal_outcome.ok
                assert system_capture.is_durably_closed
                assert batch._impl._ignore_batch_results
                if not interrupt:
                    assert result.ok
                    assert owner._terminal_error is None
                    assert owner._batch is None
                    assert owner.post_processing_pending
                    assert batch.snapshot.dropped[0]
                    gap_doc = json.loads(STT_GAPS.at(session.session_dir).read_text())
                    pending = [
                        interval
                        for interval in gap_doc["intervals"]
                        if interval["bucket"] == "pending_stt"
                    ]
                    assert pending and pending[0]["ranges"]
                    assert not future.done()
                    assert owner.resource_snapshot.state.value == "closed"
                else:
                    error = owner._terminal_error
                    assert isinstance(error, BatchTerminalError)
                    _visible_failure(owner, error)
                    assert error.outcome.resources.executor is executor
                    assert future in error.outcome.resources.futures
                    assert owner._batch is batch and owner.session is session
                    assert error.outcome.final_jobs == ()
                    assert primary in error.outcome.errors and future.done()
                if not interrupt:
                    assert not batch._impl._terminal_outcome.executor_terminated
                release.set()
                try:
                    future.result(timeout=_WAIT)
                except KeyboardInterrupt as caught:
                    assert caught is primary
                executor.shutdown(wait=True)
                owner._on_batch_transcript("late forbidden text", 9, session=session)
                session.force_flush()
                text = session.transcript_path.read_text()
                assert (
                    "prior committed text" in text and "late forbidden text" not in text
                )
                session_end = any(
                    e.get("type") == "session_end"
                    for e in _read_jsonl(session.transcript_path)
                )
                assert session_end is (not interrupt)
                with pytest.raises(BatchTerminalError) as guarded:
                    batch.submit("mic", np.ones(16000, np.float32), 9)
                if interrupt:
                    assert guarded.value is error
            finally:
                release.set()
                executor.shutdown(wait=True)


async def _session_failure():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        session, batch = owner.session, owner._batch
        close, closes = session._transcript_file.close, []
        primary = OSError("synthetic session disk full")

        def failed_close():
            closes.append(threading.current_thread())
            close()
            raise primary

        with patch.object(session._transcript_file, "close", side_effect=failed_close):
            with pytest.raises(OSError) as caught:
                owner.stop()
            assert caught.value is primary and len(closes) == 1
            _visible_failure(owner, primary)
            assert owner._batch is batch and batch._impl._terminal_outcome.ok
            assert owner.audio_recorder.is_durably_closed
            assert owner.sys_capture.is_durably_closed
            assert owner.aec_capture._terminal_outcome.ok
            assert owner.session is session and len(closes) == 1


async def _idle_terminal():
    async with native_pipeline(with_runtime=True, start=False) as owner:
        assert owner.session is owner.audio_recorder is owner._transcriber is None
        assert owner._poll_thread is None
        assert owner.stop() is None
        owner._runtime.shutdown()
        assert owner._runtime.state is RuntimeState.STOPPED
        assert owner.session is owner._batch is owner.audio_recorder is None
        assert owner._terminal_error is None


async def test_shutdown_context_missing_field_raises_loudly() -> None:
    """A bound native batch rejects invalid deadlines before resource mutation."""
    async with native_pipeline(sys_audio=True) as owner:
        batch, mic, system = owner._batch, owner.aec_capture, owner.sys_capture
        snapshot = batch.snapshot
        resources = batch._impl._freeze_terminal_resources()
        streams = (mic._stream, owner.audio_recorder._stream)
        for deadline in (None, float("nan"), float("inf"), True, False):
            with pytest.raises(ValueError, match="finite absolute deadline"):
                batch.terminate(mic, system, deadline=deadline)
            assert batch.snapshot == snapshot
            assert batch._impl._freeze_terminal_resources() == resources
            assert batch._impl._terminal_outcome is None
            assert batch._impl._terminal_resources is None
            assert not batch._impl._ignore_batch_results
            assert owner._batch is batch and owner.aec_capture is mic
            assert owner.sys_capture is system and owner._recording
            assert all(
                not stream.closed and stream.close_count == 0 for stream in streams
            )


async def test_pause_timers_pauses_both_present_timers() -> None:
    async with native_pipeline(sys_audio=True) as owner:
        poll = owner._poll_thread
        raw, aec = owner.audio_recorder, owner.aec_capture
        owner.stop()
        assert not poll.is_alive() and owner._stop_event.is_set()
        assert raw.is_durably_closed and aec._terminal_outcome.ok
        assert owner._poll_thread is None


async def test_pause_timers_tolerates_absent_timers() -> None:
    await _idle_terminal()


async def test_stop_recorder_stops_mic_and_aggregate_writer() -> None:
    async with native_pipeline(sys_audio=True) as owner:
        raw, system, aec = owner.audio_recorder, owner.sys_capture, owner.aec_capture
        threads = [raw._writer_thread, system._writer_thread, aec._processing_thread]
        streams = [raw._stream, aec._stream]
        owner.stop()
        assert raw.is_durably_closed and system.is_durably_closed
        assert aec._terminal_outcome.ok
        assert all(not thread.is_alive() for thread in threads)
        assert all(stream.closed and stream.close_count == 1 for stream in streams)
        assert owner.audio_recorder is owner.sys_capture is owner.aec_capture is None


async def test_stop_recorder_surfaces_mic_stop_failure_when_include_ui() -> None:
    await _archive_failure("raw")
    async with native_pipeline(with_runtime=True) as owner:
        stream = owner.audio_recorder._stream
        stop, close = stream.stop, stream.close
        primary = RuntimeError("synthetic PortAudio closed")
        try:
            with patch.object(stream, "stop", side_effect=primary) as failed_stop:
                with pytest.raises(RuntimeError) as caught:
                    owner.stop()
                assert caught.value is primary
                _visible_failure(owner, primary)
                failed_stop.assert_called_once_with()
                assert owner.audio_recorder._stream is stream
                assert stream.closed and stream.close_count == 1
        finally:
            if not stream.closed:
                stop()
                close()
            if owner._batch is not None:
                owner._batch.shutdown(wait=True)


async def test_stop_recorder_mic_stop_failure_not_surfaced_without_include_ui() -> None:
    """Native disposition: no include_ui suppression of durable-close errors."""
    await _archive_failure("raw", runtime_shutdown=True)


async def test_stop_recorder_sys_stop_failure_is_swallowed_not_surfaced() -> None:
    """Native disposition: system archive failure is visible and retained."""
    await _archive_failure("system")


async def test_flush_audio_sets_ignore_results_before_waiting() -> None:
    await _batch_failure()


async def test_flush_audio_replays_captured_transcripts_and_flushes_final() -> None:
    async with native_pipeline(sys_audio=True) as owner:
        session, batch = owner.session, owner._batch
        source, system = owner.aec_capture, owner.sys_capture
        inject_mic_burst(owner, amplitude=8000, loud_chunks=5, silent_chunks=0)
        assert source.buffer_seconds > 0
        terminal, observations = batch.terminate, []

        def observed(mic, sys_cap, **kwargs):
            assert source._terminal_outcome.ok and system.is_durably_closed
            observations.append((mic, sys_cap, kwargs))
            return terminal(mic, sys_cap, **kwargs)

        with patch.object(batch, "terminate", side_effect=observed):
            owner.stop()
        events = _read_jsonl(session.transcript_path)
        assert len(observations) == 1 and observations[0][:2] == (source, system)
        assert observations[0][2]["flush"] is True and source.buffer_seconds == 0
        assert any(
            e.get("type") == "transcript" and e.get("source") == "mic" for e in events
        )
        assert batch._impl._terminal_outcome.ok


async def test_flush_audio_worker_timeout_skips_final_flush_and_shows_error() -> None:
    await _batch_failure()


async def test_flush_audio_worker_timeout_without_include_ui_stays_silent() -> None:
    """Native disposition: deadline error remains visible without a TUI."""
    await _batch_failure()


async def test_stop_waits_for_pause_drain_before_closing_sources() -> None:
    """Pause's final buffer drain must finish before Stop closes its sources."""
    async with native_pipeline() as owner:
        batch = owner._batch
        recorder = owner.audio_recorder
        original_drain = batch.pause_drain
        drain_entered, release_drain = threading.Event(), threading.Event()
        source_closed_during_drain = []

        def held_pause_drain(mic, system, elapsed):
            drain_entered.set()
            assert release_drain.wait(_WAIT)
            source_closed_during_drain.append(recorder._stream.closed)
            original_drain(mic, system, elapsed)

        with patch.object(batch, "pause_drain", side_effect=held_pause_drain):
            owner.pause()
            assert drain_entered.wait(_WAIT)
            result, errors = [], []
            stop_finished = threading.Event()

            def stop_capture():
                try:
                    result.append(owner.stop())
                except BaseException as error:
                    errors.append(error)
                finally:
                    stop_finished.set()

            stop_thread = threading.Thread(target=stop_capture, daemon=True)
            stop_thread.start()
            try:
                _bounded_wait(owner._stop_event.is_set, "Stop admission")
                assert not recorder._stream.closed
                assert not recorder.is_durably_closed
                assert not stop_finished.is_set()
            finally:
                release_drain.set()
            stop_thread.join(_WAIT)

        assert not stop_thread.is_alive()
        assert errors == [] and result
        assert source_closed_during_drain == [False]
        assert recorder.is_durably_closed


async def test_flush_audio_keyboard_interrupt_does_not_propagate_or_surface_error() -> (
    None
):
    """Native disposition: BaseException future becomes cached typed failure."""
    await _batch_failure(interrupt=True)


async def test_flush_audio_generic_exception_surfaces_via_show_error() -> None:
    async with native_pipeline(with_runtime=True) as owner:
        session, batch = owner.session, owner._batch
        raw, transcriber = owner.audio_recorder, owner._transcriber
        with patch.object(
            client, "stt_pcm", side_effect=RuntimeError("GPU OOM")
        ) as rpc:
            assert batch.submit("mic", np.full(16000, 0.2, np.float32), 7)
            future = batch.snapshot.pending_futures[0]
            assert future.result(timeout=3.0) is None
            assert rpc.call_count >= 1 and transcriber.consecutive_failures == 1
            assert batch.snapshot.loss.failed_drops == 1
            assert any(
                "missed some audio" in str(event.payload)
                and event.payload.get("code") == "transcription_gap"
                for event in owner._runtime.drain_events()
            )
            owner.stop()
        assert raw.is_durably_closed and batch._impl._terminal_outcome.ok
        assert not any(
            e.get("type") == "transcript" for e in _read_jsonl(session.transcript_path)
        )
        assert owner.post_processing_pending and session.active_marker_path.exists()
    await _session_failure()


async def test_shutdown_executor_calls_batch_shutdown_with_grace_period() -> None:
    async with native_pipeline() as owner:
        batch = owner._batch
        assert batch.submit("mic", np.full(16000, 0.2, np.float32), 1)
        executor = batch._impl._jobs.executor
        terminal = batch.terminate
        deadlines = []

        def observed(*args, **kwargs):
            deadlines.append(kwargs["deadline"])
            return terminal(*args, **kwargs)

        before = time.monotonic()
        with patch.object(batch, "terminate", side_effect=observed):
            owner.stop()
        assert len(deadlines) == 1 and before < deadlines[0] <= before + 30.1
        assert batch._impl._terminal_outcome.executor_terminated
        assert all(not thread.is_alive() for thread in executor._threads)


async def test_shutdown_transcriber_none_is_a_noop() -> None:
    await _idle_terminal()


async def test_shutdown_transcriber_not_ready_is_a_noop() -> None:
    async with native_pipeline() as owner:
        transcriber = owner._transcriber
        transcriber.shutdown()
        assert not transcriber.is_ready
        owner.stop()
        assert not transcriber.is_ready and owner._terminal_error is None
        assert owner.post_processing_pending


async def test_shutdown_transcriber_ready_calls_shutdown_with_timeout() -> None:
    """Native Transcriber owns no worker; actual batch carries the deadline."""
    async with native_pipeline() as owner:
        transcriber, batch = owner._transcriber, owner._batch
        assert transcriber.is_ready
        with patch.object(transcriber, "shutdown", wraps=transcriber.shutdown) as close:
            owner.stop()
        close.assert_called_once_with()
        assert not transcriber.is_ready and batch._impl._terminal_outcome.ok


async def test_shutdown_transcriber_failure_surfaces_when_include_ui() -> None:
    await _batch_failure()


async def test_session_metrics_none_session_is_a_noop() -> None:
    await _idle_terminal()


async def test_session_metrics_appends_expected_event() -> None:
    async with native_pipeline() as owner:
        session = owner.session
        owner._started_at -= 125
        owner._on_batch_transcript(" ".join(["word"] * 42), 42, session=session)
        owner.stop()
        metrics = [
            e
            for e in _read_jsonl(session.transcript_path)
            if e.get("type") == "session_metrics"
        ]
        assert len(metrics) == 1
        assert metrics[0]["elapsed"] == 125 and metrics[0]["word_count"] == 42
        assert metrics[0]["timestamp"]


async def test_session_end_header_none_session_is_a_noop() -> None:
    await _idle_terminal()


async def test_session_end_header_writes_header() -> None:
    async with native_pipeline() as owner:
        session = owner.session
        result = owner.stop()
        assert owner.stop() == result
        headers = [
            e
            for e in _read_jsonl(session.transcript_path)
            if e.get("type") == "session_end"
        ]
        assert len(headers) == 1 and headers[0]["timestamp"]


async def test_finalize_session_none_session_is_a_noop() -> None:
    await _idle_terminal()


async def test_finalize_session_calls_finalize() -> None:
    async with native_pipeline() as owner:
        session = owner.session
        with patch.object(session, "finalize", wraps=session.finalize) as finalize:
            result = owner.stop()
            assert owner.stop() == owner.discard() == result
        finalize.assert_called_once_with()
        assert session._finalized and session._transcript_file is None
        assert session.active_marker_path.exists() and owner.post_processing_pending
        owner.complete_postprocessing()
        assert (
            not session.active_marker_path.exists()
            and not owner.post_processing_pending
        )


async def test_finalize_session_failure_surfaces_when_include_ui() -> None:
    await _session_failure()


async def test_finalize_session_failure_silent_without_include_ui() -> None:
    """Native disposition: persistence failure cannot become silent success."""
    await _session_failure()


def test_cleanup_step_names_matches_pinned_ten_step_order() -> None:
    """Inspect executable native ordering; reject a reordered negative control."""
    source = function_sources("scarecrow/capture_executor", "_stop_locked")[0]

    def ordered(text):
        tree = ast.parse(text)
        calls = [
            node.func.attr
            for node in sorted(
                (
                    n
                    for n in ast.walk(tree)
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                ),
                key=lambda n: (n.lineno, n.col_offset),
            )
        ]
        return (
            calls.index("_teardown_sources")
            < calls.index("_terminate_batch")
            < calls.index("append_event")
            < calls.index("_retire_terminal_sources")
            < calls.index("commit_resources")
            < calls.index("_runtime_status")
        )

    assert ordered(source)
    terminal_call = """self._terminate_batch(
                batch,
                mic,
                system,
                max(time.monotonic() + 0.01, deadline - handoff_reserve),
                flush=True,
            )"""
    negative = (
        source.replace(
            "self._teardown_sources(deadline, retire=False)", "PLACEHOLDER", 1
        )
        .replace(terminal_call, "self._teardown_sources(deadline, retire=False)", 1)
        .replace("PLACEHOLDER", terminal_call, 1)
    )
    assert not ordered(negative)
    for effect in (
        "session.write_end_header",
        "session.finalize",
        "_finalize_session_rename(session)",
    ):
        assert effect in source
    worker = function_sources("scarecrow/capture_executor", "_stop_impl")[0]
    assert worker.index("_join_terminal_workers(deadline)") < worker.index(
        "_stop_locked("
    )

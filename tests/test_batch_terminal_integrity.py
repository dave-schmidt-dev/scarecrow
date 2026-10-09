"""Actual batch terminal ownership, deadline and publication regressions."""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from dataclasses import replace
from unittest.mock import patch

import pytest

from scarecrow.batching import BatchCoordinator, BatchTerminalError
from tests.test_batching import AUDIO, FakeRecorder, FakeTranscriber, _bindings


def coordinator(transcriber=None, **overrides):
    transcripts, turns = [], []
    bindings, *_ = _bindings(transcriber=transcriber or FakeTranscriber())
    bindings = replace(
        bindings,
        on_transcript=lambda *args, **kwargs: transcripts.append((args, kwargs)),
        on_turn=turns.append,
        **overrides,
    )
    return BatchCoordinator(bindings), transcripts, turns


def terminate(cap, mic=None, system=None, *, seconds=0.5, flush=True):
    return cap.terminate(mic, system, deadline=time.monotonic() + seconds, flush=flush)


def clean_owned(core, release=None):
    if release is not None:
        release.set()
    thread = core._jobs.shutdown_thread
    if thread is not None:
        thread.join(timeout=2)
        assert not thread.is_alive()
    executor = core._jobs.executor
    if executor is not None:
        executor.shutdown(wait=True)


def test_original_future_exception_is_failure_with_exact_retained_graph():
    cap, transcripts, turns = coordinator()
    core = cap._impl
    future = Future()
    error = OSError("synthetic original future failure")
    future.set_exception(error)
    core._jobs.track(future, "sys", 17)
    core._sys_future = future
    meta, futures = core._jobs.meta, core._jobs.futures
    with pytest.raises(BatchTerminalError) as caught:
        terminate(cap, flush=False)
    outcome = caught.value.outcome
    assert outcome.jobs_completed and outcome.executor_terminated
    assert error in outcome.errors and not outcome.ok
    assert core._jobs.meta is meta and core._jobs.futures is futures
    assert core._jobs.meta[future] == ("sys", 17)
    assert outcome.resources.futures == (future,)
    assert core._sys_future is future and not transcripts and not turns
    with pytest.raises(BatchTerminalError) as replay:
        terminate(cap, flush=False)
    assert replay.value.outcome is outcome
    assert replay.value is caught.value


def test_real_blocked_worker_retains_executor_future_meta_queue_and_late_fence():
    cap, transcripts, turns = coordinator()
    core = cap._impl
    entered, release = threading.Event(), threading.Event()

    def blocked(audio, elapsed, *, source="mic", **kwargs):
        entered.set()
        assert release.wait(timeout=2)
        cap.on_result("synthetic late result", elapsed, source=source)
        return "synthetic late result"

    core._bindings.transcriber.transcribe_batch = blocked
    assert cap.submit("mic", AUDIO, 3)
    assert entered.wait(timeout=1)
    assert core._submit_drain("mic", AUDIO, 4, allow_busy=True)
    executor, current = core._executor, core._mic_future
    queue, meta, spans = core._mic_queue, core._batch_meta, core._jobs.spans
    try:
        with pytest.raises(BatchTerminalError) as caught:
            terminate(cap, seconds=0.03, flush=False)
        outcome = caught.value.outcome
        assert not outcome.jobs_completed and not outcome.executor_terminated
        assert outcome.deadline_exceeded
        helper = core._jobs.shutdown_thread
        assert helper.is_alive() and not current.done()
        assert core._executor is executor and core._mic_future is current
        assert core._mic_queue is queue and len(queue) == 1
        assert core._batch_meta is meta and core._jobs.spans is spans
        assert len(meta) == 2 and len(outcome.resources.futures) == 2
        for action in (
            lambda: cap.submit("sys", AUDIO, 5),
            core._ensure_executor,
            cap.reap,
            lambda: cap.set_ignore_results(False),
            core._advance_generation,
            core._drop_pending,
            lambda: cap.shutdown(wait=False),
            lambda: cap.flush_final(None, None),
        ):
            with pytest.raises(BatchTerminalError) as denied:
                action()
            assert denied.value.outcome is outcome
        release.set()
        helper.join(timeout=1)
        assert not helper.is_alive()
        with pytest.raises(BatchTerminalError) as replay:
            terminate(cap, flush=False)
        assert replay.value.outcome is outcome
        assert core._executor is executor and core._jobs.shutdown_thread is helper
        assert len(meta) == 2 and not transcripts and not turns
    finally:
        clean_owned(core, release)


def test_completed_plus_pending_actual_fifo_jobs_stage_text_until_proof():
    cap, transcripts, turns = coordinator()
    core = cap._impl
    entered, release = threading.Event(), threading.Event()
    calls = []

    def infer(audio, elapsed, *, source="mic", **kwargs):
        calls.append(source)
        if source == "sys":
            entered.set()
            assert release.wait(timeout=2)
        return source + " text"

    core._bindings.transcriber.transcribe_batch = infer
    cap.submit("mic", AUDIO, 1)
    cap.submit("sys", AUDIO, 2)
    assert entered.wait(timeout=1)
    mic_future = core._mic_future
    assert mic_future.done()
    try:
        with pytest.raises(BatchTerminalError) as failure:
            terminate(cap, seconds=0.03, flush=False)
        assert not failure.value.outcome.ok
        assert calls == ["mic", "sys"]
        assert not transcripts and not turns
        assert mic_future in core._jobs.meta and core._sys_future in core._jobs.meta
    finally:
        clean_owned(core, release)


def test_mic_success_sys_failure_stages_both_tails_and_keeps_original_error():
    cap, transcripts, turns = coordinator()
    core = cap._impl
    error = OSError("synthetic sys tail failure")

    def infer(audio, elapsed, *, source="mic", **kwargs):
        if source == "sys":
            raise error
        return "mic tail"

    core._bindings.transcriber.transcribe_batch = infer
    with pytest.raises(BatchTerminalError) as caught:
        terminate(
            cap,
            FakeRecorder(drain_buffer_result=AUDIO),
            FakeRecorder(drain_buffer_result=AUDIO),
        )
    outcome = caught.value.outcome
    assert error in outcome.errors and outcome.final_tails_drained
    assert outcome.executor_terminated and not transcripts and not turns
    assert len(core._terminal_final_jobs) == len(core._jobs.meta) == 2
    assert [core._jobs.meta[job[0]][0] for job in core._terminal_final_jobs] == [
        "mic",
        "sys",
    ]
    assert all(job[0].done() for job in core._terminal_final_jobs)
    clean_owned(core)


def test_shared_deadline_exhausts_across_both_tail_jobs_without_reset():
    cap, transcripts, turns = coordinator()
    core = cap._impl
    release = threading.Event()
    calls = []

    def infer(audio, elapsed, *, source="mic", **kwargs):
        calls.append(source)
        if source == "mic":
            time.sleep(0.025)
        else:
            assert release.wait(timeout=2)
        return source + " tail"

    core._bindings.transcriber.transcribe_batch = infer
    started = time.monotonic()
    try:
        with pytest.raises(BatchTerminalError) as caught:
            terminate(
                cap,
                FakeRecorder(drain_buffer_result=AUDIO),
                FakeRecorder(drain_buffer_result=AUDIO),
                seconds=0.06,
            )
        assert time.monotonic() - started < 0.18
        assert caught.value.outcome.deadline_exceeded
        assert calls == ["mic", "sys"] and not transcripts and not turns
        assert len(core._terminal_final_jobs) == 2
    finally:
        clean_owned(core, release)


def test_concurrent_and_repeated_terminate_join_one_actual_effect():
    cap, transcripts, turns = coordinator()
    core = cap._impl
    entered, release = threading.Event(), threading.Event()
    results, errors = [], []

    def infer(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=2)
        return "one staged result"

    core._bindings.transcriber.transcribe_batch = infer
    cap.submit("mic", AUDIO, 1)
    assert entered.wait(timeout=1)
    executor = core._executor

    def close():
        try:
            results.append(terminate(cap, seconds=1, flush=False))
        except Exception as error:
            errors.append(error)

    workers = [threading.Thread(target=close) for _ in range(2)]
    try:
        with patch.object(executor, "shutdown", wraps=executor.shutdown) as shutdown:
            for worker in workers:
                worker.start()
            deadline = time.monotonic() + 0.5
            while not core._terminal_requested:
                assert time.monotonic() < deadline
                time.sleep(0.001)
            release.set()
            for worker in workers:
                worker.join(timeout=1)
                assert not worker.is_alive()
            assert not errors and len(results) == 2
            assert results[0] is results[1] and results[0].ok
            assert terminate(cap, flush=False) is results[0]
            shutdown.assert_called_once()
        assert len(transcripts) == len(turns) == 1
        assert core._executor is None and not core._jobs.meta
    finally:
        release.set()
        for worker in workers:
            if worker.ident is not None:
                worker.join(timeout=2)
                assert not worker.is_alive()
        executor.shutdown(wait=True)


def test_done_future_does_not_prove_actual_executor_helper_terminated():
    cap, transcripts, turns = coordinator()
    core = cap._impl
    cap.submit("mic", AUDIO, 1)
    core._mic_future.result(timeout=1)
    executor = core._executor
    release = threading.Event()
    shutdown = executor.shutdown

    def blocked_shutdown(**kwargs):
        assert release.wait(timeout=2)
        shutdown(**kwargs)

    try:
        with patch.object(executor, "shutdown", side_effect=blocked_shutdown):
            with pytest.raises(BatchTerminalError) as caught:
                terminate(cap, seconds=0.03, flush=False)
            assert caught.value.outcome.jobs_completed
            assert not caught.value.outcome.executor_terminated
            assert core._jobs.shutdown_thread.is_alive()
            assert core._executor is executor and not transcripts and not turns
    finally:
        clean_owned(core, release)


@pytest.mark.parametrize("failed", [False, True])
def test_queued_ui_closure_rechecks_generation_at_actual_delivery(failed):
    queued = []
    cap, transcripts, turns = coordinator(
        post_to_ui=lambda callback, *args: queued.append((callback, args))
    )
    cap.on_result("queued before fence", 1)
    assert len(queued) == 1 and not transcripts and not turns
    if failed:
        future = Future()
        future.set_exception(OSError("synthetic terminal failure"))
        cap._impl._jobs.track(future, "mic", 2)
        with pytest.raises(BatchTerminalError) as failure:
            terminate(cap, flush=False)
        outcome = failure.value.outcome
    else:
        outcome = terminate(cap, flush=False)
    callback, args = queued.pop()
    callback(*args)
    cap.on_result("late direct callback", 2)
    assert outcome.ok is (not failed)
    assert not transcripts and not turns
    assert cap.snapshot.loss.stale_drops == 2


def test_healthy_live_result_is_not_duplicated_by_terminal_future_capture():
    cap, transcripts, turns = coordinator()
    core = cap._impl

    def infer(audio, elapsed, *, source="mic", **kwargs):
        cap.on_result("already persisted", elapsed, source=source)
        return "already persisted"

    core._bindings.transcriber.transcribe_batch = infer
    cap.submit("mic", AUDIO, 1)
    core._mic_future.result(timeout=1)
    assert len(transcripts) == len(turns) == 1
    outcome = terminate(cap, flush=False)
    assert outcome.ok and len(outcome.already_published) == 1
    assert len(transcripts) == len(turns) == 1


def test_publication_failure_preserves_explicit_already_written_partial_proof():
    cap, transcripts, _ = coordinator()
    error = OSError("synthetic live publication failure")
    cap._impl._bindings.on_turn = lambda turn: (_ for _ in ()).throw(error)
    outcome = terminate(cap, FakeRecorder(drain_buffer_result=AUDIO))
    assert outcome.ok and len(outcome.already_published) == 1
    assert outcome.executor_terminated and len(transcripts) == 1
    clean_owned(cap._impl)


@pytest.mark.parametrize("deadline", [None, True, float("nan"), float("inf"), "bad"])
def test_invalid_deadline_fails_without_false_closure(deadline):
    cap, _, _ = coordinator()
    with pytest.raises(ValueError, match="finite absolute deadline"):
        cap.terminate(None, None, deadline=deadline)
    assert cap._impl._terminal_outcome is None


def test_healthy_tails_preserve_order_source_flags_and_one_publication():
    transcriber = FakeTranscriber()
    cap, transcripts, turns = coordinator(transcriber)
    outcome = terminate(
        cap,
        FakeRecorder(drain_buffer_result=AUDIO),
        FakeRecorder(drain_buffer_result=AUDIO),
    )
    assert outcome.ok and outcome.final_tails_drained and outcome.executor_terminated
    assert [call[1]["source"] for call in transcripts] == ["mic", "sys"]
    assert [turn.source for turn in turns] == ["mic", "sys"]
    assert all(
        not call["emit_callback"] and call["max_retries"] == 0
        for call in transcriber.calls
    )
    assert len(outcome.already_published) == 2


def test_concurrent_timeout_permanently_fails_the_leading_terminal_effect():
    cap, transcripts, turns = coordinator()
    core = cap._impl
    entered, release = threading.Event(), threading.Event()
    errors = []

    def infer(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=2)
        return "must remain staged"

    core._bindings.transcriber.transcribe_batch = infer
    cap.submit("mic", AUDIO, 1)
    assert entered.wait(timeout=1)
    executor = core._executor

    def leading():
        try:
            terminate(cap, seconds=1, flush=False)
        except Exception as error:
            errors.append(error)

    worker = threading.Thread(target=leading)
    worker.start()
    try:
        deadline = time.monotonic() + 0.5
        while not core._terminal_requested:
            assert time.monotonic() < deadline
            time.sleep(0.001)
        with pytest.raises(BatchTerminalError) as peer:
            terminate(cap, seconds=0.02, flush=False)
        release.set()
        worker.join(timeout=1)
        assert not worker.is_alive() and errors == [peer.value]
        assert core._jobs.terminal_error is peer.value
        assert core._executor is executor and core._mic_future in core._batch_meta
        assert not transcripts and not turns
        with pytest.raises(BatchTerminalError) as replay:
            terminate(cap, flush=False)
        assert replay.value is peer.value
    finally:
        release.set()
        worker.join(timeout=2)
        assert not worker.is_alive()
        clean_owned(core)


def test_original_drain_error_is_distinct_from_completed_future_proof():
    cap, transcripts, turns = coordinator()
    recorder = FakeRecorder()
    error = OSError("synthetic producer drain failure")
    recorder.drain_buffer = lambda: (_ for _ in ()).throw(error)
    with pytest.raises(BatchTerminalError) as caught:
        terminate(cap, recorder)
    outcome = caught.value.outcome
    assert outcome.errors == (error,) and outcome.jobs_completed
    assert not outcome.final_tails_drained and outcome.executor_terminated
    assert not transcripts and not turns and not cap._impl._jobs.meta
    clean_owned(cap._impl)


def test_executor_helper_original_exception_retains_error_and_actual_identity():
    cap, _, _ = coordinator()
    core = cap._impl
    cap.submit("mic", AUDIO, 1)
    core._mic_future.result(timeout=1)
    executor, error = core._executor, OSError("synthetic executor shutdown error")
    original = executor.shutdown

    def failed_shutdown(**kwargs):
        original(**kwargs)
        raise error

    with (
        patch.object(executor, "shutdown", side_effect=failed_shutdown),
        pytest.raises(BatchTerminalError) as caught,
    ):
        terminate(cap, flush=False)
    assert error in caught.value.outcome.errors
    assert not caught.value.outcome.executor_terminated
    assert core._executor is executor and core._jobs.shutdown_error is error
    assert core._jobs.shutdown_thread is not None
    for action in (core._jobs.clear, lambda: core._jobs.close(wait=False)):
        with pytest.raises(BatchTerminalError) as denied:
            action()
        assert denied.value is caught.value
    clean_owned(core)


def test_healthy_terminal_tail_preserves_actual_source_span_map(tmp_path):
    from tests.test_source_clock_feed import feed, recorder, write_all

    cap, transcripts, turns = coordinator()
    mic = recorder(tmp_path)
    feed(mic)
    feed(mic)
    write_all(mic)
    outcome = terminate(cap, mic)
    assert outcome.ok and len(transcripts) == len(turns) == 1
    assert [span.archive_sample_start for span in turns[0].span_map.spans] == [0, 480]
    assert all(
        span.evidence_kind == "archive_write_ack" for span in turns[0].span_map.spans
    )


def test_missing_transcriber_does_not_claim_a_tail_was_drained():
    cap, _, _ = coordinator()
    cap._impl._bindings.transcriber = None
    recorder = FakeRecorder(drain_buffer_result=AUDIO)
    with pytest.raises(BatchTerminalError) as caught:
        terminate(cap, recorder)
    assert not caught.value.outcome.final_tails_drained
    assert recorder.drain_buffer_calls == 0


def test_live_sink_failure_does_not_produce_batch_terminal_error_at_terminate(tmp_path):
    from tests.test_source_clock_feed import feed, recorder, write_all

    def exploding_sink(turn):
        raise RuntimeError("simulated live mirror projection overflow")

    cap, transcripts, _ = coordinator()
    cap._impl._bindings.on_turn = exploding_sink
    mic = recorder(tmp_path)
    feed(mic)
    feed(mic)
    write_all(mic)
    outcome = terminate(cap, mic)
    assert outcome.ok
    assert len(outcome.errors) == 0
    assert len(transcripts) == 1


def test_duplicate_terminal_errors_render_once_with_count():
    from scarecrow.batch_jobs.models import BatchTerminalOutcome

    err1 = ValueError("overflow error")
    err2 = ValueError("overflow error")
    err3 = ValueError("overflow error")
    err4 = RuntimeError("overflow error")
    err5 = RuntimeError("key error")
    outcome = BatchTerminalOutcome(
        jobs_completed=False,
        final_tails_drained=False,
        executor_terminated=False,
        deliveries_terminated=False,
        deadline_exceeded=False,
        errors=[err1, err2, err3, err4, err5],
    )
    bte = BatchTerminalError(outcome)
    msg = str(bte)
    assert "overflow error (x3)" in msg
    assert "key error" in msg
    assert msg == (
        "Batch terminal failure: overflow error (x3); overflow error; key error"
    )

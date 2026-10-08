"""Contracts for executor/future bookkeeping independent of batch policy."""

from concurrent.futures import Future, TimeoutError
from unittest.mock import MagicMock

from scarecrow.batch_jobs import (
    BatchCoordinatorBindings,
    BatchJobLedger,
    _BatchCoordinatorCore,
)
from scarecrow.config import Config


def _core() -> _BatchCoordinatorCore:
    return _BatchCoordinatorCore(
        BatchCoordinatorBindings(
            transcriber=None,
            on_transcript=lambda *_args, **_kwargs: None,
            on_warning=lambda *_args, **_kwargs: None,
            on_error=lambda *_args, **_kwargs: None,
            post_to_ui=lambda *_args, **_kwargs: None,
            cfg=Config(),
            mic_muted=lambda: False,
            sys_muted=lambda: False,
            rotation_guard=lambda: False,
        )
    )


def test_job_ledger_tracks_and_orders_futures() -> None:
    ledger = BatchJobLedger()
    first, second = Future(), Future()
    ledger.track(second, "sys", 20)
    ledger.track(first, "mic", 10)

    assert ledger.ordered_futures() == [first, second]
    assert tuple(ledger.snapshot()) == (first, second) or tuple(ledger.snapshot()) == (
        second,
        first,
    )
    ledger.discard(first)
    assert first not in ledger.futures


def test_job_ledger_keeps_one_worker_executor() -> None:
    ledger = BatchJobLedger()
    executor = ledger.ensure_executor()
    try:
        assert executor._max_workers == 1
        assert ledger.ensure_executor() is executor
    finally:
        ledger.close(wait=True)


def test_core_wait_fences_timed_out_workers_without_destroying_executor() -> None:
    """A timed-out worker is abandoned and the executor remains reusable."""
    core = _core()
    hung = Future()
    hung.result = MagicMock(side_effect=TimeoutError())  # type: ignore[method-assign]
    executor = MagicMock()
    core._jobs.executor = executor
    core._jobs.track(hung, "mic", 0)
    core._WORKER_DRAIN_TIMEOUT = 0.01

    completed, captured = core._wait_for_workers()

    assert completed is False
    assert captured == []
    assert core._jobs.futures == set()
    assert core._jobs.executor is executor
    assert core._ignore_batch_results is True


def test_admitted_delivery_timeout_retains_proof_and_rejects_late_live_turn():
    """An opaque entered writer is unproven; its late return cannot emit a turn."""
    import threading
    import time

    import pytest

    from scarecrow.batching import BatchTerminalError

    core = _core()
    entered, release = threading.Event(), threading.Event()
    turns, errors = [], []

    def writer(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=2)

    core._bindings.on_transcript = writer
    core._bindings.post_to_ui = lambda callback, *args: callback(*args)
    core._bindings.on_turn = turns.append

    def deliver():
        try:
            core._on_result("synthetic admitted delivery", 1)
        except Exception as error:
            errors.append(error)

    worker = threading.Thread(target=deliver)
    worker.start()
    try:
        assert entered.wait(timeout=1)
        with pytest.raises(BatchTerminalError) as failure:
            core._terminate(None, None, deadline=time.monotonic() + 0.02, flush=False)
        outcome = failure.value.outcome
        assert not outcome.deliveries_terminated and outcome.deadline_exceeded
        assert core._deliveries_inflight == 1 and not turns
        release.set()
        worker.join(timeout=1)
        assert not worker.is_alive() and not errors and not turns
        with pytest.raises(BatchTerminalError) as replay:
            core._terminate(None, None, deadline=time.monotonic() + 0.1, flush=False)
        assert replay.value is failure.value
    finally:
        release.set()
        worker.join(timeout=2)
        assert not worker.is_alive()

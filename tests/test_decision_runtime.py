"""Focused contracts for decision adapters independent of capture code."""

import threading

import pytest

from scarecrow.decision_runtime import DurableDecisionAdapter, QueueDecisionAdapter
from scarecrow.native_runtime.postprocessing_decisions import (
    PostprocessingDecisionsMixin,
)
from scarecrow.runtime_protocol import DecisionKind, DecisionRequest, DecisionResult


def test_queue_adapter_round_trips_a_typed_decision() -> None:
    adapter = QueueDecisionAdapter()
    request = DecisionRequest("r1", DecisionKind.SUMMARY, "Keep summary?")

    assert adapter.request(request) is None
    assert adapter.pending() == [request]
    assert adapter.resolve(DecisionResult("r1", DecisionKind.SUMMARY, "yes"))
    assert adapter.wait("r1") is None


def test_durable_rebinding_cancels_stale_requests_and_rejects_late_answers(
    tmp_path,
) -> None:
    first_session = tmp_path / "first"
    second_session = tmp_path / "second"
    adapter = DurableDecisionAdapter()
    adapter.bind_session(first_session)
    request = DecisionRequest("first-request", DecisionKind.SUMMARY, "Review A")
    assert adapter.request(request) is None
    future = adapter._futures[request.request_id]

    adapter.bind_session(second_session)

    assert future.cancelled()
    assert adapter.wait(request.request_id) is None
    assert not adapter.has_request(request.request_id)
    assert not adapter.resolve(
        DecisionResult(request.request_id, DecisionKind.SUMMARY, "accept")
    )
    assert (
        first_session / DurableDecisionAdapter.JOURNAL_DIR / "first-request.json"
    ).exists()
    assert not (
        second_session
        / DurableDecisionAdapter.JOURNAL_DIR
        / "resolved"
        / "first-request.json"
    ).exists()


def test_durable_rebinding_same_session_preserves_active_future(tmp_path) -> None:
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    request = DecisionRequest("same-request", DecisionKind.TASK, "Review again")
    assert adapter.request(request) is None
    future = adapter._futures[request.request_id]

    adapter.bind_session(tmp_path)

    assert adapter._futures[request.request_id] is future
    assert not future.cancelled()
    assert adapter.has_request(request.request_id)


@pytest.mark.parametrize("resolve_before_wait", [True, False])
def test_runtime_pins_decision_waiter_across_acknowledged_resolution(
    tmp_path, resolve_before_wait
):
    captured, release, waiting = threading.Event(), threading.Event(), threading.Event()

    class Adapter(DurableDecisionAdapter):
        def request_with_waiter(self, request):
            result = super().request_with_waiter(request)
            if not resolve_before_wait:
                original_result = result[1].result

                def observed_result(*args, **kwargs):
                    waiting.set()
                    return original_result(*args, **kwargs)

                result[1].result = observed_result
            captured.set()
            assert release.wait(2.0)
            return result

    class Runtime(PostprocessingDecisionsMixin):
        capture = object()

        def __init__(self, adapter):
            self.decision_adapter = adapter

        def _emit(self, *_args, **_kwargs):
            return None

    adapter = Adapter()
    adapter.bind_session(tmp_path)
    item = DecisionRequest("race", DecisionKind.TASK, "Synthetic review")
    # Seed recovered state without invoking the instrumented public handoff.
    with adapter._lock:
        adapter._prepare_waiter_locked(item)
    runtime = Runtime(adapter)
    result, failures = [], []

    def request():
        try:
            result.append(
                runtime.request_decision(
                    "task", "Synthetic review", request_id="race", timeout=1.0
                )
            )
        except BaseException as exc:
            failures.append(exc)

    thread = threading.Thread(target=request)
    thread.start()
    try:
        assert captured.wait(1.0)
        if not resolve_before_wait:
            release.set()
            assert waiting.wait(1.0)
        answer = DecisionResult("race", DecisionKind.TASK, "accept")
        assert adapter.resolve(answer)
        assert adapter.wait("race") is None  # Legacy lookup behavior is preserved.
        release.set()
        thread.join(2.0)
        assert not thread.is_alive() and not failures
        assert result == [answer]
    finally:
        release.set()
        thread.join(2.0)


def test_durable_receipt_check_and_waiter_registration_are_atomic(
    tmp_path, monkeypatch
):
    from pathlib import Path

    checked, release, resolver_started = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    item = DecisionRequest("register", DecisionKind.TASK, "Synthetic review")
    adapter.request(item)
    resolved_path = tmp_path / adapter.JOURNAL_DIR / "resolved/register.json"
    original_exists = Path.exists

    def gated_exists(path):
        exists = original_exists(path)
        if (
            path == resolved_path
            and threading.current_thread().name == "register-waiter"
            and not exists
        ):
            checked.set()
            assert release.wait(2.0)
        return exists

    monkeypatch.setattr(Path, "exists", gated_exists)
    handles, acks, errors = [], [], []

    def register():
        try:
            handles.append(adapter.request_with_waiter(item))
        except BaseException as exc:
            errors.append(exc)

    answer = DecisionResult("register", DecisionKind.TASK, "accept")

    def resolve():
        resolver_started.set()
        acks.append(adapter.resolve(answer))

    thread = threading.Thread(target=register, name="register-waiter")
    resolver = threading.Thread(target=resolve)
    thread.start()
    try:
        assert checked.wait(1.0)
        # The original check/register race is inside this critical section now.
        acquired = adapter._lock.acquire(blocking=False)
        if acquired:
            adapter._lock.release()
        assert not acquired
        resolver.start()
        assert resolver_started.wait(1.0)
        release.set()
        thread.join(2.0)
        resolver.join(2.0)
        assert not thread.is_alive() and not resolver.is_alive() and not errors
        assert acks == [True]
        immediate, waiter, created = handles[0]
        assert immediate is None and not created
        assert waiter.result(timeout=0) == answer
        assert not adapter.has_request(item.request_id)
        assert not (tmp_path / adapter.JOURNAL_DIR / "register.json").exists()
        assert adapter.request_with_waiter(item) == (answer, None, False)
        assert adapter.resolve(answer)  # Durable duplicate ACK remains idempotent.
    finally:
        release.set()
        thread.join(2.0)
        if resolver.ident is not None:
            resolver.join(2.0)


@pytest.mark.parametrize("durable", [False, True])
def test_waiter_handoff_calls_callback_outside_lock_and_preserves_kind(
    tmp_path, durable
):
    adapter = None

    def callback(request):
        acquired = adapter._lock.acquire(blocking=False)
        assert acquired
        adapter._lock.release()
        return "accept"

    adapter = (DurableDecisionAdapter if durable else QueueDecisionAdapter)(
        on_request=callback
    )
    if durable:
        adapter.bind_session(tmp_path)
    item = DecisionRequest("callback", DecisionKind.SUMMARY, "Synthetic review")
    immediate, waiter, created = adapter.request_with_waiter(item)
    assert created and immediate.kind is DecisionKind.SUMMARY
    assert waiter.result(timeout=0) == immediate
    assert adapter.wait(item.request_id) is None


def test_pinned_waiter_is_cancelled_by_session_rebind_and_rejection_can_retry(tmp_path):
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path / "first")
    item = DecisionRequest("retry", DecisionKind.TASK, "Synthetic review")
    _, waiter, _ = adapter.request_with_waiter(item)
    assert not adapter.resolve(
        DecisionResult("retry", DecisionKind.SUMMARY, "wrong kind")
    )
    rejected = DecisionResult("retry", DecisionKind.TASK, "reject", accepted=False)
    assert adapter.resolve(rejected)
    assert waiter.result(timeout=0) == rejected
    _, second, created = adapter.request_with_waiter(item)
    assert created and second is not waiter and not second.done()
    adapter.bind_session(tmp_path / "second")
    assert second.cancelled()
    assert not adapter.resolve(DecisionResult("retry", DecisionKind.TASK, "late"))

"""Focused contracts for decision adapters independent of capture code."""

from scarecrow.decision_runtime import DurableDecisionAdapter, QueueDecisionAdapter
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

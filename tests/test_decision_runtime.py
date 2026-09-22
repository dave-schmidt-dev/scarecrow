"""Focused contracts for decision adapters independent of capture code."""

from scarecrow.decision_runtime import QueueDecisionAdapter
from scarecrow.runtime_protocol import DecisionKind, DecisionRequest, DecisionResult


def test_queue_adapter_round_trips_a_typed_decision() -> None:
    adapter = QueueDecisionAdapter()
    request = DecisionRequest("r1", DecisionKind.SUMMARY, "Keep summary?")

    assert adapter.request(request) is None
    assert adapter.pending() == [request]
    assert adapter.resolve(DecisionResult("r1", DecisionKind.SUMMARY, "yes"))
    assert adapter.wait("r1") is None

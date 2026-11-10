"""Human speaker and summary review waits for the owner, not a wall-clock deadline."""

from concurrent.futures import TimeoutError as FutureTimeout
from types import SimpleNamespace

import pytest

from scarecrow.decision_runtime import DurableDecisionAdapter
from scarecrow.native_runtime import RuntimeCoordinator, postprocessing_decisions
from scarecrow.runtime_protocol import DecisionKind, DecisionResult


@pytest.mark.parametrize("action", ["accept", "skip", "discard"])
@pytest.mark.parametrize(
    "service",
    ["request_decision", "request_summary_decision", "request_speaker_decision"],
)
def test_human_review_accepts_owner_answer_after_an_hour(
    tmp_path, monkeypatch, action, service
):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(
        postprocessing_decisions, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )

    class DelayedAnswer(DurableDecisionAdapter):
        def request_with_waiter(self, request):
            prepared = super().request_with_waiter(request)
            waiter = prepared[1]
            original_result = waiter.result
            polls = 0

            def delayed_result(timeout=None):
                nonlocal polls
                polls += 1
                assert timeout == 5.0, "Connection heartbeat stays bounded"
                if polls == 1:
                    clock.now = 3600.0
                    raise FutureTimeout()
                self.reconnect()
                assert self.replay() == [request]
                if action == "accept":
                    assert self.resolve(
                        DecisionResult(request.request_id, request.kind, "accept")
                    )
                elif action == "skip" and request.kind is DecisionKind.SPEAKER:
                    assert self.resolve(
                        DecisionResult(
                            request.request_id, request.kind, "", accepted=False
                        )
                    )
                else:
                    assert self.resolve_processing_control(action) == 1
                return original_result(timeout=0)

            waiter.result = delayed_result
            return prepared

    adapter = DelayedAnswer()
    adapter.bind_session(tmp_path)
    owner = RuntimeCoordinator(decision_adapter=adapter)
    if service == "request_decision":
        result = owner.request_decision(
            "summary", "Synthetic review", request_id="review"
        )
    else:
        result = getattr(owner, service)("Synthetic review")
    assert result is not None, "Human review must not expire without an owner answer"
    skipped_speaker = action == "skip" and service == "request_speaker_decision"
    expected = (
        ""
        if skipped_speaker
        else "accept"
        if action == "accept"
        else {"action": action}
    )
    assert result.value == expected
    assert result.accepted is (not skipped_speaker)
    assert adapter.replay() == []
    assert not (tmp_path / adapter.JOURNAL_DIR / "expired").exists()
    assert any(
        event.payload.get("message") == "Waiting for native decision"
        for event in owner.drain_events()
    )


def test_cancelled_summary_wait_stops_and_unanswered_request_survives_restart(tmp_path):
    class Interrupted(DurableDecisionAdapter):
        def request_with_waiter(self, request):
            prepared = super().request_with_waiter(request)
            waiter = prepared[1]
            original_result = waiter.result
            polls = 0

            def interrupted_result(timeout=None):
                nonlocal polls
                polls += 1
                assert polls == 1, "Cancelled waiters must not poll forever"
                self.bind_session(tmp_path / "other")
                return original_result(timeout=0)

            waiter.result = interrupted_result
            return prepared

    adapter = Interrupted()
    adapter.bind_session(tmp_path)
    owner = RuntimeCoordinator(decision_adapter=adapter)
    assert (
        owner.request_decision(
            DecisionKind.SUMMARY, "Synthetic review", request_id="restart"
        )
        is None
    )
    journal = tmp_path / adapter.JOURNAL_DIR
    original = (journal / "restart.json").read_bytes()
    assert not (journal / "expired").exists()
    assert list((journal / "resolved").iterdir()) == []

    def answer(request):
        return DecisionResult(request.request_id, request.kind, "accept")

    restarted = DurableDecisionAdapter(on_request=answer)
    restarted.bind_session(tmp_path)
    pending = restarted.replay()
    assert [request.request_id for request in pending] == ["restart"]
    assert (journal / "restart.json").read_bytes() == original
    resumed = RuntimeCoordinator(decision_adapter=restarted)
    # Recovered requests reuse their exact waiter rather than notifying twice.
    assert restarted.resolve(answer(pending[0]))
    result = resumed.request_decision(
        DecisionKind.SUMMARY, "Synthetic review", request_id="restart"
    )
    assert result.value == "accept"
    assert not (journal / "restart.json").exists()

"""Expiry is terminal for pending requests, never a fabricated human answer."""

import threading

import pytest

from scarecrow.decision_runtime import DurableDecisionAdapter, QueueDecisionAdapter
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import DecisionKind, DecisionRequest, DecisionResult


@pytest.mark.parametrize(
    "kind", [DecisionKind.SUMMARY, DecisionKind.SPEAKER, DecisionKind.TASK]
)
def test_durable_expiry_preserves_request_but_never_replays_or_approves(tmp_path, kind):
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    request = DecisionRequest("expired", kind, "Synthetic review")
    _, waiter, _ = adapter.request_with_waiter(request)
    journal = tmp_path / adapter.JOURNAL_DIR
    original = (journal / "expired.json").read_bytes()
    assert adapter.replay() == [request]

    assert adapter.expire(request.request_id, waiter=waiter)

    assert waiter.cancelled()
    assert not adapter.has_request(request.request_id)
    assert [p.read_bytes() for p in (journal / "expired").glob("*.json")] == [original]
    assert not (journal / "expired.json").exists()
    assert list((journal / "resolved").iterdir()) == []
    adapter.reconnect()
    assert adapter.replay() == []
    restarted = DurableDecisionAdapter()
    restarted.bind_session(tmp_path)
    assert restarted.replay() == []
    answer = DecisionResult(request.request_id, kind, "accept")
    assert not adapter.resolve(answer)
    assert not restarted.resolve(answer)


def test_old_waiter_cannot_expire_reused_id_or_overwrite_archive(tmp_path):
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    request = DecisionRequest("retry", DecisionKind.SUMMARY, "Synthetic review")
    _, first, _ = adapter.request_with_waiter(request)
    assert adapter.expire(request.request_id, waiter=first)
    _, second, _ = adapter.request_with_waiter(request)
    assert not adapter.expire(request.request_id, waiter=first)
    assert adapter.has_request(request.request_id)
    assert not second.done()
    assert adapter.expire(request.request_id, waiter=second)
    assert len(list((tmp_path / adapter.JOURNAL_DIR / "expired").glob("*.json"))) == 2


def test_failed_archive_preserves_pending_request_and_waiter(tmp_path, monkeypatch):
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    request = DecisionRequest("keep", DecisionKind.SUMMARY, "Synthetic review")
    _, waiter, _ = adapter.request_with_waiter(request)
    journal = tmp_path / adapter.JOURNAL_DIR
    original = (journal / "keep.json").read_bytes()

    def fail(*_args):
        raise OSError("Synthetic archive failure")

    monkeypatch.setattr(type(journal), "rename", fail)
    with pytest.raises(OSError, match="Synthetic archive failure"):
        adapter.expire(request.request_id, waiter=waiter)
    assert adapter.has_request(request.request_id)
    assert not waiter.done()
    assert adapter.replay() == [request]
    assert (journal / "keep.json").read_bytes() == original


def test_queue_expiry_cancels_outside_adapter_lock():
    adapter = QueueDecisionAdapter()
    request = DecisionRequest("queue", DecisionKind.TASK, "Synthetic review")
    _, waiter, _ = adapter.request_with_waiter(request)
    called = []
    waiter.add_done_callback(
        lambda _: called.append(adapter.has_request(request.request_id))
    )
    thread = threading.Thread(
        target=lambda: adapter.expire(request.request_id, waiter=waiter), daemon=True
    )
    thread.start()
    thread.join(1)
    assert not thread.is_alive()
    assert called == [False]
    assert adapter.pending() == []


def test_runtime_timeout_retires_durable_request(tmp_path):
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    owner = RuntimeCoordinator(decision_adapter=adapter)
    assert (
        owner.request_decision(
            DecisionKind.SUMMARY, "Synthetic review", request_id="timeout", timeout=0
        )
        is None
    )
    assert adapter.replay() == []
    assert not adapter.resolve(
        DecisionResult("timeout", DecisionKind.SUMMARY, "accept")
    )
    assert not any(
        event.name.value == "decision_result" for event in owner.drain_events()
    )


def test_answer_winning_timeout_lock_is_delivered_even_before_future_settlement(
    tmp_path,
):
    delivering, release = threading.Event(), threading.Event()
    threads = []

    class WinningAdapter(DurableDecisionAdapter):
        def expire(self, request_id, *, waiter=None):
            result = DecisionResult(request_id, DecisionKind.SUMMARY, "accept")
            original_set = waiter.set_result
            original_result = waiter.result

            def delayed_set(value):
                delivering.set()
                assert release.wait(2)
                original_set(value)

            def settle(*args, **kwargs):
                release.set()
                return original_result(*args, **kwargs)

            waiter.set_result = delayed_set
            thread = threading.Thread(target=lambda: self.resolve(result), daemon=True)
            threads.append(thread)
            thread.start()
            assert delivering.wait(2)
            assert not waiter.done()
            expired = super().expire(request_id, waiter=waiter)
            assert not expired
            waiter.result = settle
            return expired

    adapter = WinningAdapter()
    adapter.bind_session(tmp_path)
    owner = RuntimeCoordinator(decision_adapter=adapter)
    result = owner.request_decision(
        DecisionKind.SUMMARY, "Synthetic review", request_id="winner", timeout=0
    )
    assert result.value == "accept"
    for thread in threads:
        thread.join(1)
        assert not thread.is_alive()
    assert (tmp_path / adapter.JOURNAL_DIR / "resolved" / "winner.json").exists()
    assert not (tmp_path / adapter.JOURNAL_DIR / "expired").exists()

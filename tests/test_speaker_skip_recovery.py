"""Speaker Skip is a durable human decision, never a saved name or approval."""

import json

import pytest

from scarecrow.decision_runtime import DurableDecisionAdapter
from scarecrow.runtime_protocol import DecisionKind, DecisionRequest, DecisionResult


def test_speaker_skip_stays_skipped_on_reconnect_and_pipeline_restart(tmp_path):
    names = tmp_path / "speakers.json"
    names.write_text('{"mic":"Saved name","sys":"Confirmed speaker"}')
    original_names = names.read_bytes()
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    request = DecisionRequest("speaker-1", DecisionKind.SPEAKER, "Synthetic review")
    _, waiter, _ = adapter.request_with_waiter(request)
    # The UI sends its current text even for Skip; that text must not become a name.
    skipped = DecisionResult(
        request.request_id, request.kind, "Unaccepted name", accepted=False
    )
    assert adapter.resolve(skipped)
    assert waiter.result(timeout=0) == skipped
    journal = tmp_path / adapter.JOURNAL_DIR
    assert not (journal / "speaker-1.json").exists()
    receipt = json.loads((journal / "resolved" / "speaker-1.json").read_text())
    assert receipt["accepted"] is False
    adapter.reconnect()
    assert adapter.replay() == []

    notified = []
    restarted = DurableDecisionAdapter(on_request=notified.append)
    restarted.bind_session(tmp_path)
    assert restarted.replay() == []
    immediate, future, created = restarted.request_with_waiter(request)
    assert immediate == skipped
    assert future is None
    assert not created
    assert notified == []
    assert restarted.resolve(skipped), "Retrying a lost Skip ack is idempotent"
    assert not restarted.resolve(
        DecisionResult(request.request_id, request.kind, "Later name")
    )
    assert names.read_bytes() == original_names


@pytest.mark.parametrize("kind", [DecisionKind.SUMMARY, DecisionKind.TASK])
def test_non_speaker_rejection_keeps_existing_retry_semantics(tmp_path, kind):
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    request = DecisionRequest("retry", kind, "Synthetic review")
    _, first, _ = adapter.request_with_waiter(request)
    assert adapter.resolve(
        DecisionResult(request.request_id, kind, "retry", accepted=False)
    )
    journal = tmp_path / adapter.JOURNAL_DIR
    assert (journal / "retry.json").exists()
    assert not (journal / "resolved" / "retry.json").exists()
    _, second, created = adapter.request_with_waiter(request)
    assert created
    assert second is not first
    assert adapter.resolve(DecisionResult(request.request_id, kind, "accept"))


def test_failed_skip_receipt_keeps_request_answerable(tmp_path, monkeypatch):
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    request = DecisionRequest("write-fails", DecisionKind.SPEAKER, "Synthetic review")
    _, waiter, _ = adapter.request_with_waiter(request)
    journal = tmp_path / adapter.JOURNAL_DIR
    before = (journal / "write-fails.json").read_bytes()

    def fail(*args):
        raise OSError("Synthetic receipt failure")

    with monkeypatch.context() as patch:
        patch.setattr(adapter, "_atomic_write", fail)
        with pytest.raises(OSError, match="Synthetic receipt failure"):
            adapter.resolve(
                DecisionResult(request.request_id, request.kind, "", accepted=False)
            )
    assert not waiter.done()
    assert adapter.has_request(request.request_id)
    assert (journal / "write-fails.json").read_bytes() == before
    assert adapter.resolve(
        DecisionResult(request.request_id, request.kind, "", accepted=False)
    )
    assert waiter.result(timeout=0).accepted is False

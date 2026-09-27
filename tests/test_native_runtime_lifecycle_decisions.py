"""Owner lifecycle, typed decision protocol, and durable decision replay/rejection."""

from __future__ import annotations

import json
import threading
import time

import pytest

from scarecrow.native_runtime import (
    CommandName,
    DecisionKind,
    DecisionRequest,
    DecisionResult,
    DurableDecisionAdapter,
    EventName,
    QueueDecisionAdapter,
    RuntimeCommand,
    RuntimeCoordinator,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.session import Session
from tests._native_runtime_support import FakeCapture, command


def test_owner_lifecycle_has_one_capture_writer() -> None:
    capture = FakeCapture()
    owner = RuntimeCoordinator(capture=capture, owner_id="tui")

    assert owner.dispatch(command("start", session="a")).ok
    assert owner.state is RuntimeState.RECORDING
    assert owner.dispatch(command("pause", "r2")).ok
    assert owner.dispatch(command("resume", "r3")).ok
    assert owner.dispatch(command("stop", "r4")).ok
    assert owner.state is RuntimeState.STOPPED
    assert [name for name, _ in capture.calls] == ["start", "pause", "resume", "stop"]

    second = RuntimeCoordinator(
        capture=FakeCapture(), writer_lease=owner.writer_lease, owner_id="bridge"
    )
    assert second.dispatch(command("start", "r5")).ok
    assert second.dispatch(command("stop", "r6")).ok


def test_invalid_lifecycle_command_is_typed_and_does_not_call_capture() -> None:
    capture = FakeCapture()
    owner = RuntimeCoordinator(capture=capture)
    result = owner.dispatch(command("pause"))
    assert not result.ok
    assert result.error_code.value == "invalid_state"
    assert capture.calls == []


def test_live_events_are_bounded_and_meter_is_coalesced() -> None:
    owner = RuntimeCoordinator(event_capacity=4)
    for index in range(30):
        owner.emit_meter(index / 30, elapsed=index)
    owner.emit_status("still recording")
    owner.emit_transcript("hello", elapsed=1.0, final=True)
    events = owner.drain_events()
    assert len(events) <= 4
    assert sum(event.name is EventName.METER for event in events) <= 1
    assert any(event.name is EventName.TRANSCRIPT for event in events)
    assert owner.events.dropped > 0


def test_decisions_are_bidirectional_without_terminal_access() -> None:
    owner = RuntimeCoordinator()
    result_holder: list[object] = []

    def request() -> None:
        result_holder.append(
            owner.request_decision(
                DecisionKind.SPEAKER,
                "Who is speaking?",
                options=("Dave", "Guest"),
                timeout=1.0,
            )
        )

    worker = threading.Thread(target=request)
    worker.start()
    deadline = time.monotonic() + 1.0
    pending = []
    while time.monotonic() < deadline and not pending:
        pending = owner.decision_adapter.pending()
        time.sleep(0.01)
    assert len(pending) == 1
    request_id = pending[0].request_id
    response = owner.dispatch(
        RuntimeCommand(
            CommandName.DECISION,
            "answer",
            {"request_id": request_id, "kind": "speaker", "value": "Dave"},
        )
    )
    assert response.ok
    worker.join(timeout=1.0)
    assert result_holder and result_holder[0].value == "Dave"
    assert any(
        event.name is EventName.DECISION_REQUEST for event in owner.drain_events()
    )


def test_durable_decision_replays_once_and_duplicate_resolution_is_accepted(
    tmp_path,
) -> None:
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    item = DecisionRequest("original-id", DecisionKind.SUMMARY, "Review", ("accept",))
    assert adapter.request(item) is None
    assert (tmp_path / ".native-decisions" / "original-id.json").exists()

    relaunched = DurableDecisionAdapter()
    relaunched.bind_session(tmp_path)
    assert [value.request_id for value in relaunched.replay()] == ["original-id"]
    assert relaunched.replay() == []
    result = DecisionResult("original-id", DecisionKind.SUMMARY, "accept")
    assert relaunched.resolve(result)
    assert not (tmp_path / ".native-decisions" / "original-id.json").exists()
    assert (tmp_path / ".native-decisions" / "resolved" / "original-id.json").exists()
    assert relaunched.resolve(result)


def test_durable_rejected_decision_is_retried_for_same_request_id(tmp_path) -> None:
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    item = DecisionRequest("retry-id", DecisionKind.SUMMARY, "Review", ("accept",))
    assert adapter.request(item) is None
    assert adapter.resolve(
        DecisionResult("retry-id", DecisionKind.SUMMARY, "reject", accepted=False)
    )
    assert (tmp_path / ".native-decisions" / "retry-id.json").exists()
    assert not (tmp_path / ".native-decisions" / "resolved" / "retry-id.json").exists()

    assert adapter.request(item) is None
    assert adapter.resolve(DecisionResult("retry-id", DecisionKind.SUMMARY, "accept"))
    assert not (tmp_path / ".native-decisions" / "retry-id.json").exists()
    assert (tmp_path / ".native-decisions" / "resolved" / "retry-id.json").exists()


def test_durable_false_resolved_receipt_replays_as_unresolved(tmp_path) -> None:
    resolved = tmp_path / ".native-decisions" / "resolved"
    resolved.mkdir(parents=True)
    (resolved / "legacy-id.json").write_text(
        json.dumps(
            {
                "request_id": "legacy-id",
                "kind": "summary",
                "value": "reject",
                "accepted": False,
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )

    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    item = DecisionRequest("legacy-id", DecisionKind.SUMMARY, "Review", ("accept",))
    assert adapter.request(item) is None
    assert [value.request_id for value in adapter.pending()] == ["legacy-id"]
    assert (tmp_path / ".native-decisions" / "legacy-id.json").exists()
    assert adapter.resolve(DecisionResult("legacy-id", DecisionKind.SUMMARY, "accept"))
    assert not (tmp_path / ".native-decisions" / "legacy-id.json").exists()
    resolved_data = json.loads(
        (tmp_path / ".native-decisions" / "resolved" / "legacy-id.json").read_text(
            encoding="utf-8"
        )
    )
    assert resolved_data["accepted"] is True


def test_durable_decision_rejects_wrong_kind_without_resolving(tmp_path) -> None:
    adapter = DurableDecisionAdapter()
    adapter.bind_session(tmp_path)
    item = DecisionRequest("kind-check", DecisionKind.SUMMARY, "Review")
    adapter.request(item)
    assert not adapter.resolve(
        DecisionResult("kind-check", DecisionKind.TASK, "accept")
    )
    assert (tmp_path / ".native-decisions" / "kind-check.json").exists()
    assert not (
        tmp_path / ".native-decisions" / "resolved" / "kind-check.json"
    ).exists()


def test_decision_wait_stamps_atomic_marker_with_resume_context(tmp_path) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=False)
    owner._session = session
    runtime = RuntimeCoordinator(capture=owner)

    assert (
        runtime.request_decision(
            DecisionKind.SPEAKER,
            "Name cluster",
            request_id="speaker-1-SPEAKER_00",
            context={"segment": 1, "cluster": "SPEAKER_00"},
            timeout=0.01,
        )
        is None
    )
    marker = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    assert marker["phase"] == "awaiting-decision"
    assert marker["decision"] == {
        "request_id": "speaker-1-SPEAKER_00",
        "kind": "speaker",
        "context": {"segment": 1, "cluster": "SPEAKER_00"},
    }


def test_processing_stop_is_completed_by_owned_worker_callback() -> None:
    finished = threading.Event()

    class AsyncCapture(FakeCapture):
        post_processing_pending = True

        def begin_postprocessing(self, callback) -> bool:
            def run() -> None:
                callback(True, None)
                finished.set()

            threading.Thread(target=run, daemon=True).start()
            return True

    runtime = RuntimeCoordinator(capture=AsyncCapture())
    assert runtime.dispatch(command("start")).ok
    response = runtime.dispatch(command("stop", "stop"))
    assert response.ok and response.state is RuntimeState.PROCESSING
    assert runtime.start_pending_postprocessing()
    assert finished.wait(1.0)
    assert runtime.state is RuntimeState.STOPPED
    assert any(
        event.name is EventName.PIPELINE_FINISHED for event in runtime.drain_events()
    )


@pytest.mark.parametrize(
    ("command_name", "expected_action"),
    [("skip_processing", "skip"), ("discard_processing", "discard")],
)
def test_processing_control_unblocks_pending_decision_exactly_once(
    command_name: str, expected_action: str
) -> None:
    class ProcessingCapture(FakeCapture):
        post_processing_pending = True

        def request_processing_control(self, action: str) -> dict[str, object]:
            self.calls.append(("processing-control", action))
            return {"action": action, "pending": True}

    adapter = QueueDecisionAdapter()
    capture = ProcessingCapture()
    runtime = RuntimeCoordinator(capture=capture, decision_adapter=adapter)
    runtime._state = RuntimeState.PROCESSING
    result_holder: list[DecisionResult | None] = []
    waiter = threading.Thread(
        target=lambda: result_holder.append(
            runtime.request_decision(
                DecisionKind.SUMMARY,
                "Review summary",
                request_id="processing-control-review",
                timeout=1,
            )
        )
    )
    waiter.start()
    deadline = time.monotonic() + 1
    while not adapter.has_request("processing-control-review"):
        assert time.monotonic() < deadline
        time.sleep(0.01)

    response = runtime.dispatch(command(command_name, "control-request"))

    assert response.ok
    assert response.payload == {
        "action": expected_action,
        "pending": True,
        "decisions_unblocked": 1,
    }
    waiter.join(timeout=1)
    assert not waiter.is_alive()
    assert len(result_holder) == 1
    assert result_holder[0] is not None
    assert result_holder[0].value == {"action": expected_action}
    assert adapter.resolve_processing_control(expected_action) == 0
    assert capture.calls == [("processing-control", expected_action)]
    statuses = [
        event
        for event in runtime.drain_events()
        if event.name is EventName.STATUS
        and event.payload.get("processing_control") == expected_action
    ]
    assert len(statuses) == 1
    assert statuses[0].payload["pending"] is True

"""Processing-step delivery under a blocked native bridge writer."""

from __future__ import annotations

import threading

from scarecrow.native_bridge import _SocketWriter, decode_frame
from scarecrow.runtime_protocol import (
    PROCESSING_STEP_ORDER,
    EventName,
    ProcessingStepName,
    ProcessingStepState,
)


def test_processing_step_latest_updates_survive_blocked_socket_pressure() -> None:
    class BlockedConnection:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.finished = threading.Event()
            self.frames: list[bytes] = []

        def sendall(self, frame: bytes) -> None:
            message = decode_frame(frame)
            if not self.frames:
                self.started.set()
                if not self.release.wait(2.0):
                    raise OSError("test socket was not released")
            self.frames.append(frame)
            if message.get("event") == EventName.PIPELINE_FINISHED.value:
                self.finished.set()

    connection = BlockedConnection()
    writer = _SocketWriter(connection, capacity=4)  # type: ignore[arg-type]
    latest: dict[ProcessingStepName, dict[str, object]] = {}

    def send_step(
        step: ProcessingStepName,
        state: ProcessingStepState,
        elapsed_s: float,
        detail: str,
    ) -> None:
        payload: dict[str, object] = {
            "step": step.value,
            "state": state.value,
            "index": PROCESSING_STEP_ORDER.index(step) + 1,
            "total": len(PROCESSING_STEP_ORDER),
            "detail": detail,
            "elapsed_s": elapsed_s,
            "error": None,
        }
        latest[step] = payload
        assert writer.send(
            {"event": EventName.PROCESSING_STEP.value, "payload": payload},
            event_name=EventName.PROCESSING_STEP.value,
        )

    try:
        writer.start()
        assert writer.send({"kind": "control", "sequence": 0})
        assert connection.started.wait(1.0)

        # Fill and overflow the ordinary queue while the socket writer is
        # blocked, then produce terminal results for earlier steps.
        for index, step in enumerate(PROCESSING_STEP_ORDER):
            send_step(step, ProcessingStepState.RUNNING, float(index), "working")
        send_step(ProcessingStepName.COMPRESS, ProcessingStepState.DONE, 12.0, "done")
        send_step(ProcessingStepName.DIARIZE, ProcessingStepState.DONE, 18.0, "done")
        for sequence in range(20):
            assert writer.send({"kind": "noise", "sequence": sequence})

        # Repeated progress coalesces to one latest snapshot per step.
        for elapsed in range(25):
            for step in PROCESSING_STEP_ORDER:
                if step is ProcessingStepName.COMPRESS:
                    state, elapsed_s, detail = (
                        ProcessingStepState.DONE,
                        12.0,
                        "done",
                    )
                elif step is ProcessingStepName.DIARIZE:
                    state, elapsed_s, detail = (
                        ProcessingStepState.DONE,
                        18.0,
                        "done",
                    )
                elif step is ProcessingStepName.GENERATE:
                    state, elapsed_s, detail = (
                        ProcessingStepState.RUNNING,
                        13.5 + elapsed,
                        "heartbeat",
                    )
                else:
                    state, elapsed_s, detail = (
                        ProcessingStepState.RUNNING,
                        float(elapsed),
                        "working",
                    )
                send_step(step, state, elapsed_s, detail)
        assert len(writer._pending_processing_steps) == len(PROCESSING_STEP_ORDER)

        # The latest heartbeat must survive further unrelated pressure; the
        # final event must follow the step snapshots.
        for sequence in range(20, 40):
            assert writer.send({"kind": "noise", "sequence": sequence})
        assert writer.send(
            {
                "event": EventName.PIPELINE_FINISHED.value,
                "payload": {"state": "stopped"},
            },
            event_name=EventName.PIPELINE_FINISHED.value,
        )

        assert writer.queue.qsize() <= writer.queue.maxsize == 4
        connection.release.set()
        assert connection.finished.wait(1.0)

        delivered = [decode_frame(frame) for frame in connection.frames]
        delivered_steps = {
            message["payload"]["step"]: message["payload"]
            for message in delivered
            if message.get("event") == EventName.PROCESSING_STEP.value
        }
        assert set(delivered_steps) == {step.value for step in PROCESSING_STEP_ORDER}
        for step, payload in latest.items():
            assert delivered_steps[step.value] == payload
        assert delivered_steps[ProcessingStepName.COMPRESS.value]["state"] == "done"
        assert delivered_steps[ProcessingStepName.DIARIZE.value]["state"] == "done"
        heartbeat = delivered_steps[ProcessingStepName.GENERATE.value]
        assert heartbeat["state"] == "running"
        assert heartbeat["elapsed_s"] == 37.5

        completion_index = next(
            index
            for index, message in enumerate(delivered)
            if message.get("event") == EventName.PIPELINE_FINISHED.value
        )
        assert all(
            index < completion_index
            for index, message in enumerate(delivered)
            if message.get("event") == EventName.PROCESSING_STEP.value
        )
        writer.close()
        assert not writer._thread.is_alive()
        assert not writer.send({"kind": "control", "sequence": 99})
    finally:
        connection.release.set()
        writer.close()


def test_close_clears_unflushed_processing_step_snapshots() -> None:
    class BlockedConnection:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.frames: list[bytes] = []

        def sendall(self, frame: bytes) -> None:
            if not self.frames:
                self.started.set()
                if not self.release.wait(2.0):
                    raise OSError("test socket was not released")
            self.frames.append(frame)

    connection = BlockedConnection()
    writer = _SocketWriter(connection, capacity=4)  # type: ignore[arg-type]
    close_finished = threading.Event()
    close_errors: list[Exception] = []

    def close_writer() -> None:
        try:
            writer.close()
        except Exception as exc:  # pragma: no cover - assertion reports errors
            close_errors.append(exc)
        finally:
            close_finished.set()

    try:
        writer.start()
        assert writer.send({"kind": "control", "sequence": 0})
        assert connection.started.wait(1.0)
        for index, step in enumerate(PROCESSING_STEP_ORDER):
            payload = {
                "step": step.value,
                "state": ProcessingStepState.RUNNING.value,
                "index": index + 1,
                "total": len(PROCESSING_STEP_ORDER),
                "detail": "working",
                "elapsed_s": float(index),
                "error": None,
            }
            assert writer.send(
                {"event": EventName.PROCESSING_STEP.value, "payload": payload},
                event_name=EventName.PROCESSING_STEP.value,
            )
        assert len(writer._pending_processing_steps) == len(PROCESSING_STEP_ORDER)

        closer = threading.Thread(target=close_writer)
        closer.start()
        assert writer._stop.wait(1.0)
        connection.release.set()
        assert close_finished.wait(1.0)
        closer.join(timeout=1.0)

        delivered = [decode_frame(frame) for frame in connection.frames]
        assert [message.get("kind") for message in delivered] == ["control"]
        assert writer._pending_processing_steps == {}
        assert close_errors == []
    finally:
        connection.release.set()
        writer.close()


def _blocked_order_messages(*, refresh_after_b: bool) -> list[dict[str, object]]:
    class BlockedConnection:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.delivered = threading.Event()
            self.frames: list[bytes] = []

        def sendall(self, frame: bytes) -> None:
            if not self.frames:
                self.started.set()
                if not self.release.wait(2.0):
                    raise OSError("test socket was not released")
            self.frames.append(frame)
            if len(self.frames) == 3:
                self.delivered.set()

    connection = BlockedConnection()
    writer = _SocketWriter(connection, capacity=8)  # type: ignore[arg-type]

    def send_step(detail: str) -> None:
        payload = {
            "step": ProcessingStepName.COMPRESS.value,
            "state": ProcessingStepState.RUNNING.value,
            "index": PROCESSING_STEP_ORDER.index(ProcessingStepName.COMPRESS) + 1,
            "total": len(PROCESSING_STEP_ORDER),
            "detail": detail,
            "elapsed_s": 1.0,
            "error": None,
        }
        assert writer.send(
            {"event": EventName.PROCESSING_STEP.value, "payload": payload},
            event_name=EventName.PROCESSING_STEP.value,
        )

    try:
        writer.start()
        assert writer.send({"kind": "marker", "name": "A"})
        assert connection.started.wait(1.0)

        send_step("step")
        assert writer.send({"kind": "marker", "name": "B"})
        if refresh_after_b:
            send_step("latest")

        connection.release.set()
        assert connection.delivered.wait(1.0)
        return [decode_frame(frame) for frame in connection.frames]
    finally:
        connection.release.set()
        writer.close()


def test_processing_step_preserves_a_step_b_order_while_socket_is_blocked() -> None:
    delivered = _blocked_order_messages(refresh_after_b=False)

    order = [
        message["name"]
        if message.get("kind") == "marker"
        else message["payload"]["detail"]
        for message in delivered
    ]
    assert order == ["A", "step", "B"]


def test_processing_step_refresh_moves_latest_snapshot_after_b() -> None:
    delivered = _blocked_order_messages(refresh_after_b=True)

    order = [
        message["name"]
        if message.get("kind") == "marker"
        else message["payload"]["detail"]
        for message in delivered
    ]
    assert order == ["A", "B", "latest"]

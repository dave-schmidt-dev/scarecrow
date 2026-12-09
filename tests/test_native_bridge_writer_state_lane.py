"""Latest state events survive a saturated native bridge FIFO."""

from __future__ import annotations

import threading

from scarecrow.native_bridge import _SocketWriter, decode_frame
from scarecrow.runtime_protocol import EventName


def test_full_writer_queue_delivers_latest_state_event() -> None:
    class BlockedConnection:
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()
            self.state_delivered = threading.Event()
            self.frames: list[bytes] = []

        def sendall(self, frame: bytes) -> None:
            if not self.frames:
                self.started.set()
                if not self.release.wait(2.0):
                    raise OSError("test socket was not released")
            self.frames.append(frame)
            if decode_frame(frame).get("event") == EventName.STATE.value:
                self.state_delivered.set()

    connection = BlockedConnection()
    writer = _SocketWriter(connection, capacity=2)  # type: ignore[arg-type]
    try:
        writer.start()
        assert writer.send({"kind": "control", "sequence": 0})
        assert connection.started.wait(1.0)
        for sequence in range(12):
            assert writer.send({"kind": "noise", "sequence": sequence})
        assert writer.send(
            {
                "event": EventName.STATE.value,
                "sequence": 20,
                "state": "processing",
                "payload": {"state": "processing"},
            },
            event_name=EventName.STATE.value,
        )
        assert writer.send(
            {
                "event": EventName.STATE.value,
                "sequence": 21,
                "state": "stopped",
                "payload": {"state": "stopped"},
            },
            event_name=EventName.STATE.value,
        )
        assert writer.queue.qsize() == writer.queue.maxsize
        connection.release.set()
        assert connection.state_delivered.wait(1.0)
        states = [
            decode_frame(frame)
            for frame in connection.frames
            if decode_frame(frame).get("event") == EventName.STATE.value
        ]
        assert len(states) == 1
        assert states[0]["sequence"] == 21
        assert states[0]["payload"]["state"] == "stopped"
    finally:
        connection.release.set()
        writer.close()

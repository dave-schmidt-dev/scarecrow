"""A ``live_speaker_op`` label frame crosses the real socket bridge into the journal.

Regression for the Capture popover rename that never reached the journal: the
bridge transport must route the command through ``dispatch_operation``, append
one label op, and answer with a ``live_speaker_op`` response the Mac client's
document awaiter recognises.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path

import psutil

from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    NativeBridgeServer,
    encode_frame,
)
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import RuntimeState
from tests._native_bridge_support import recv_frame, recv_until


class _LiveCapture:
    """Capture fake exposing an active live session directory."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.session_started_at = 1000.0

    def stop(self) -> str:
        return "closed"


def _live_session(root: Path) -> Path:
    session_dir = root / "live_session"
    session_dir.mkdir(parents=True)
    lines = [
        {
            "type": "transcript",
            "text": f"turn {i}",
            "elapsed": float(i),
            "source": "mic",
        }
        for i in range(2)
    ]
    (session_dir / "transcript.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )
    (session_dir / ".active").write_text(
        json.dumps({"pid": os.getpid(), "create_time": psutil.Process().create_time()}),
        encoding="utf-8",
    )
    return session_dir


def _send(client: socket.socket, request_id: str, payload: dict) -> dict:
    client.sendall(
        encode_frame(
            {
                "protocol": BRIDGE_PROTOCOL,
                "version": BRIDGE_VERSION,
                "type": "command",
                "command": "live_speaker_op",
                "request_id": request_id,
                "payload": payload,
            }
        )
    )
    return recv_until(client, lambda frame: frame.get("request_id") == request_id)


def test_label_frame_over_bridge_appends_journal_op_and_replies(tmp_path: Path) -> None:
    session_dir = _live_session(tmp_path)
    runtime = RuntimeCoordinator(
        capture=_LiveCapture(str(session_dir)), recordings_root=tmp_path
    )
    runtime._state = RuntimeState.RECORDING
    # AF_UNIX paths are length-limited; pytest's tmp_path is too long on macOS.
    path = Path("/tmp") / f"scarecrow-test-{time.time_ns()}.sock"
    server = NativeBridgeServer(
        path, runtime=runtime, handshake_timeout=1.0, idle_timeout=2.0
    )
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2.0)
    client.connect(str(path))
    try:
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "versions": [BRIDGE_VERSION],
                    "type": "hello",
                }
            )
        )
        assert recv_frame(client)["type"] == "hello_ack"

        # Same envelope the Mac client's documentCommand encoder writes. The
        # snapshot comes first, as on Capture; the label uses the per-source
        # default id that a turn without a journal id falls back to.
        snap = _send(client, "snap-1", {"op": "snapshot"})
        reply = _send(
            client, "label-1", {"op": "label", "speaker_id": "ls:mic", "name": "Alice"}
        )
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)

    assert snap["command"] == "live_speaker_op"
    assert snap["ok"] is True, snap
    assert snap["payload"]["assignments"]

    assert reply["type"] == "response"
    assert reply["command"] == "live_speaker_op"
    assert reply["ok"] is True, reply
    assert reply["protocol"] == BRIDGE_PROTOCOL
    assert reply["version"] == BRIDGE_VERSION
    assert reply["payload"]["op_id"]
    speakers = {s["id"]: s["name"] for s in reply["payload"]["speakers"]}
    assert speakers.get("ls:mic") == "Alice"

    journal = [
        json.loads(line)
        for line in (session_dir / "speaker_ops.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert [(op["op"], op["speaker_id"], op["name"]) for op in journal] == [
        ("label", "ls:mic", "Alice")
    ]
    assert journal[0]["op_id"] == reply["payload"]["op_id"]

"""A ``live_speaker_op`` label frame crosses the real socket bridge into the journal.

Regression for the Capture popover rename that never reached the journal: the
bridge transport must route the command through ``dispatch_operation``, append
one label op, and answer with a ``live_speaker_op`` response the Mac client's
document awaiter recognises.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import threading
import time
from pathlib import Path

import psutil

from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    NativeBridgeServer,
    encode_frame,
)
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import RuntimeState
from scarecrow.session.rename_handoff import RecordingFence
from tests._native_bridge_support import bridge_socket_path, recv_frame, recv_until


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


def _send(
    client: socket.socket,
    request_id: str,
    payload: dict,
    command: str = "live_speaker_op",
) -> dict:
    client.sendall(
        encode_frame(
            {
                "protocol": BRIDGE_PROTOCOL,
                "version": BRIDGE_VERSION,
                "type": "command",
                "command": command,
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
    path = bridge_socket_path(f"scarecrow-test-{time.time_ns()}.sock")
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


@contextlib.contextmanager
def _bridge_client(tmp_path: Path):
    """Serve a live-session runtime over a real bridge socket; yield the pieces."""
    session_dir = _live_session(tmp_path)
    runtime = RuntimeCoordinator(
        capture=_LiveCapture(str(session_dir)), recordings_root=tmp_path
    )
    runtime._state = RuntimeState.RECORDING
    path = bridge_socket_path(f"scarecrow-test-{time.time_ns()}.sock")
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
        yield runtime, client
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_read_only_snapshots_are_served_while_command_lease_is_busy(
    tmp_path: Path,
) -> None:
    """Both snapshot requests sent at recording start must succeed.

    The Mac sends ``live_speaker_op`` (snapshot) and ``live_summary_snapshot``
    in one tick; neither may lose a race for the single COMMAND lease.
    """
    release = threading.Event()
    with _bridge_client(tmp_path) as (runtime, client):
        handle = runtime.lifecycle.dispatch_operation(
            OperationKind.COMMAND, lambda _token: release.wait(5.0)
        )
        try:
            assert runtime.lifecycle.active is not None
            snap = _send(client, "snap-1", {"op": "snapshot"})
            summary = _send(client, "sum-1", {}, command="live_summary_snapshot")
        finally:
            release.set()
            handle.wait(timeout=2.0)

    assert snap["command"] == "live_speaker_op"
    assert snap["ok"] is True, snap
    assert summary["command"] == "live_summary_snapshot"
    assert summary["ok"] is True, summary


def test_mac_session_path_snapshot_emits_punctuation_through_root_guard(
    tmp_path: Path,
) -> None:
    """Use the Mac's actual absolute session payload, not an empty shortcut."""
    with _bridge_client(tmp_path) as (runtime, client):
        session = tmp_path / "live_session"
        cache = {
            "session_id": str(session),
            "sequence": 3,
            "snapshot": True,
            "windows": [
                {
                    "window_id": "a" * 64,
                    "members": [
                        {
                            "entry_id": "line_1",
                            "parent_id": "line_1",
                            "source": "sys",
                            "speaker_id": "ls:sys",
                            "raw": "hello world",
                        }
                    ],
                    "texts": ["Hello world."],
                }
            ],
            "removed": [],
            "warnings": [],
        }
        (session / "live_transcript_format.json").write_text(json.dumps(cache))
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "version": BRIDGE_VERSION,
                    "type": "command",
                    "command": "live_summary_snapshot",
                    "request_id": "format-recover",
                    "payload": {"session_id": str(session)},
                }
            )
        )
        events = []
        while True:
            frame = recv_frame(client)
            if frame.get("request_id") == "format-recover":
                reply = frame
                break
            events.append(frame)
        assert reply["ok"] is True, reply
        assert any(
            frame.get("event") == "transcript_format" and frame["payload"] == cache
            for frame in events
        )
        foreign = _send(
            client,
            "foreign-format",
            {"session_id": str(tmp_path / "other")},
            command="live_summary_snapshot",
        )
        assert foreign["ok"] is False
        runtime.capture.session_id = str(tmp_path.parent / "outside-library")
        outside = _send(
            client,
            "outside-root-format",
            {"session_id": runtime.capture.session_id},
            command="live_summary_snapshot",
        )
        assert outside["ok"] is False
        runtime.capture.session_id = str(session)
        fence = RecordingFence(tmp_path)
        ledger = fence.read("live_session")
        assert ledger is not None, "Recovery must retain the ordinary root guard"
        ledger["state"] = "preparing"
        fence.write(ledger)
        fenced = _send(
            client,
            "fenced-format",
            {"session_id": str(session)},
            command="live_summary_snapshot",
        )
        assert fenced["ok"] is False
        empty_fenced = _send(
            client, "fenced-active-format", {}, command="live_summary_snapshot"
        )
        assert empty_fenced["ok"] is False


def test_busy_rejection_reply_carries_the_wire_command_name(tmp_path: Path) -> None:
    """A lease rejection names the command the peer sent, not the op kind."""
    release = threading.Event()
    with _bridge_client(tmp_path) as (runtime, client):
        handle = runtime.lifecycle.dispatch_operation(
            OperationKind.COMMAND, lambda _token: release.wait(5.0)
        )
        try:
            reply = _send(
                client,
                "label-1",
                {"op": "label", "speaker_id": "ls:mic", "name": "Alice"},
            )
        finally:
            release.set()
            handle.wait(timeout=2.0)

    assert reply["ok"] is False
    assert reply["error_code"] == "busy"
    assert reply["command"] == "live_speaker_op"
    assert reply["request_id"] == "label-1"

"""
Stop-response ordering against decisions and pipeline-finished, and in-flight heartbeat
behavior.
"""

from __future__ import annotations

import socket
import threading
import time

from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    NativeBridgeServer,
    _SocketWriter,
    encode_frame,
)
from scarecrow.native_runtime import (
    RuntimeCoordinator,
)
from tests._native_bridge_support import (
    _BridgeCapture,
    bridge_socket_path,
    recv_frame,
    recv_until,
)


def test_stop_response_precedes_decision_and_pipeline_finished_on_same_socket() -> None:
    class PipelineCapture(_BridgeCapture):
        post_processing_pending = True

        def bind_runtime(self, runtime) -> None:
            self.runtime = runtime

        def begin_postprocessing(self, callback) -> bool:
            def run() -> None:
                result = self.runtime.request_summary_decision(
                    "Review summary", options=("accept",), timeout=1.0
                )
                callback(result is not None, None if result is not None else "timeout")

            threading.Thread(target=run, daemon=True).start()
            return True

    path = bridge_socket_path(f"scarecrow-pipeline-{time.time_ns()}.sock")
    runtime = RuntimeCoordinator(capture=PipelineCapture())
    server = NativeBridgeServer(path, runtime=runtime, idle_timeout=2.0)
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
        client.sendall(
            encode_frame({"type": "command", "command": "start", "request_id": "start"})
        )
        recv_until(client, lambda frame: frame.get("request_id") == "start")
        client.sendall(
            encode_frame({"type": "command", "command": "stop", "request_id": "stop"})
        )
        stop = recv_until(client, lambda frame: frame.get("request_id") == "stop")
        assert stop["state"] == "processing"
        decision = recv_until(
            client, lambda frame: frame.get("event") == "decision_request"
        )
        client.sendall(
            encode_frame(
                {
                    "type": "decision",
                    "request_id": decision["payload"]["request_id"],
                    "kind": "summary",
                    "value": "accept",
                }
            )
        )
        ack = recv_until(
            client,
            lambda frame: frame.get("request_id") == decision["payload"]["request_id"],
        )
        assert ack["ok"] is True
        finished = recv_until(
            client, lambda frame: frame.get("event") == "pipeline_finished"
        )
        assert finished["state"] == "stopped"
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_slow_stop_keeps_heartbeat_alive_and_response_precedes_pipeline() -> None:
    class SlowStopCapture(_BridgeCapture):
        post_processing_pending = True

        def __init__(self) -> None:
            self.stop_started = threading.Event()
            self.allow_close = threading.Event()
            self.pipeline_started = threading.Event()

        def bind_runtime(self, runtime) -> None:
            self.runtime = runtime

        def stop(self):
            self.stop_started.set()
            assert self.allow_close.wait(1.0)
            return "durably-closed"

        def begin_postprocessing(self, callback) -> bool:
            self.pipeline_started.set()
            self.runtime.emit_status("pipeline-started")
            callback(True, None)
            return True

    path = bridge_socket_path(f"scarecrow-slow-stop-{time.time_ns()}.sock")
    capture = SlowStopCapture()
    server = NativeBridgeServer(
        path,
        runtime=RuntimeCoordinator(capture=capture),
        handshake_timeout=1.0,
        idle_timeout=1.0,
    )
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(1.0)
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
        client.sendall(
            encode_frame({"type": "command", "command": "start", "request_id": "start"})
        )
        recv_until(client, lambda frame: frame.get("request_id") == "start")
        client.sendall(
            encode_frame({"type": "command", "command": "stop", "request_id": "stop"})
        )
        assert capture.stop_started.wait(0.5)

        client.sendall(encode_frame({"type": "heartbeat", "request_id": "during-stop"}))
        pong = recv_until(
            client,
            lambda frame: (
                frame.get("type") == "pong" and frame.get("request_id") == "during-stop"
            ),
        )
        assert pong["state"] == "processing"
        assert not capture.pipeline_started.is_set()

        capture.allow_close.set()
        stop = recv_until(client, lambda frame: frame.get("request_id") == "stop")
        assert stop["ok"] is True
        assert stop["payload"]["result"] == "durably-closed"
        pipeline = recv_until(
            client,
            lambda frame: (
                frame.get("event") == "status"
                and frame.get("payload", {}).get("message") == "pipeline-started"
            ),
        )
        assert pipeline["state"] == "processing"
        assert capture.pipeline_started.is_set()
    finally:
        capture.allow_close.set()
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_stop_in_flight_rejects_commands_and_decisions_but_pongs() -> None:
    class SlowCapture(_BridgeCapture):
        def __init__(self) -> None:
            self.stop_started = threading.Event()
            self.allow_close = threading.Event()

        def stop(self):
            self.stop_started.set()
            assert self.allow_close.wait(1.0)
            return "closed"

    class DispatchSpy(RuntimeCoordinator):
        def __init__(self, capture) -> None:
            super().__init__(capture=capture)
            self.commands = []

        def dispatch(self, command):
            self.commands.append(command.get("command"))
            return super().dispatch(command)

    path = bridge_socket_path(f"scarecrow-concurrent-stop-{time.time_ns()}.sock")
    capture = SlowCapture()
    runtime = DispatchSpy(capture)
    server = NativeBridgeServer(path, runtime=runtime, idle_timeout=1.0)
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(1.0)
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
        client.sendall(
            encode_frame({"type": "command", "command": "start", "request_id": "start"})
        )
        recv_until(client, lambda frame: frame.get("request_id") == "start")
        client.sendall(
            encode_frame({"type": "command", "command": "stop", "request_id": "stop"})
        )
        assert capture.stop_started.wait(0.5)

        client.sendall(
            encode_frame({"type": "command", "command": "pause", "request_id": "pause"})
            + encode_frame(
                {"type": "command", "command": "stop", "request_id": "duplicate"}
            )
            + encode_frame(
                {
                    "type": "command",
                    "command": "import_audio_begin",
                    "request_id": "import-begin",
                    "payload": {},
                }
            )
            + encode_frame(
                {
                    "type": "command",
                    "command": "import_audio_resume",
                    "request_id": "import-resume",
                    "payload": {},
                }
            )
            + encode_frame(
                {
                    "type": "decision",
                    "request_id": "decision",
                    "kind": "summary",
                    "value": "accept",
                }
            )
            + encode_frame({"type": "heartbeat", "request_id": "heartbeat"})
        )
        by_id = {}
        expected_ids = {
            "pause",
            "duplicate",
            "import-begin",
            "import-resume",
            "decision",
            "heartbeat",
        }
        while set(by_id) != expected_ids:
            frame = recv_frame(client)
            request_id = frame.get("request_id")
            if request_id in expected_ids:
                by_id[request_id] = frame
        assert by_id["pause"]["error_code"] == "busy"
        assert by_id["duplicate"]["error_code"] == "busy"
        assert by_id["import-begin"]["error_code"] == "busy"
        assert by_id["import-resume"]["error_code"] == "busy"
        assert by_id["decision"]["error_code"] == "busy"
        # A refusal carries no payload, so the client cannot tell what was
        # refused from its shape; it has to be told.
        assert by_id["pause"]["command"] == "pause"
        assert by_id["duplicate"]["command"] == "stop"
        assert by_id["import-begin"]["command"] == "import_audio_begin"
        assert by_id["import-resume"]["command"] == "import_audio_resume"
        assert by_id["decision"]["command"] == "decision"
        assert by_id["heartbeat"]["type"] == "pong"
        # The bridge admits ordinary commands through dispatch_operation;
        # only the dedicated stop-finalization path calls the synchronous
        # coordinator dispatch hook.
        assert runtime.commands == ["stop"]

        capture.allow_close.set()
        stop = recv_until(client, lambda frame: frame.get("request_id") == "stop")
        assert stop["ok"] is True
    finally:
        capture.allow_close.set()
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_closed_writer_cannot_authorize_postprocessing() -> None:
    class PendingCapture(_BridgeCapture):
        post_processing_pending = True

        def __init__(self) -> None:
            self.pipeline_started = False

        def begin_postprocessing(self, _callback) -> bool:
            self.pipeline_started = True
            return True

    local, peer = socket.socketpair()
    writer = _SocketWriter(local, capacity=1)
    writer.close()
    capture = PendingCapture()
    runtime = RuntimeCoordinator(capture=capture)
    runtime.dispatch({"type": "command", "command": "start", "request_id": "start"})
    server = NativeBridgeServer(runtime=runtime)
    try:
        server._stop_finalizing.set()
        server._finalize_stop(
            {"type": "command", "command": "stop", "request_id": "stop"},
            writer,
        )
        assert not capture.pipeline_started
        assert writer.queue.empty()
    finally:
        peer.close()
        local.close()

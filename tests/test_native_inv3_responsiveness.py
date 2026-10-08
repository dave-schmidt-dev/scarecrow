"""INV-3: actual native source teardown never owns the bridge reader."""

from __future__ import annotations

import math
import os
import socket
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    NativeBridgeServer,
    encode_frame,
)
from tests._native_bridge_support import recv_frame
from tests.native_pipeline_harness import _bounded_wait, native_pipeline
from tests.test_native_terminal_retention import cleanup_synthetic


def receive(sock, request_id, *, timeout=1.0):
    """Read real frames through one finite monotonic response budget."""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        assert remaining > 0, f"No bounded response for {request_id}"
        sock.settimeout(remaining)
        frame = recv_frame(sock)
        if frame.get("request_id") == request_id:
            return frame


async def test_actual_teardown_keeps_bridge_responsive_and_failure_closes_once():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        source, system, raw, batch = (
            owner.aec_capture,
            owner.sys_capture,
            owner.audio_recorder,
            owner._batch,
        )
        session, holder = owner.session, owner._far_sink_holder
        stream, close = source._stream, source._stream.close
        entered, release = threading.Event(), threading.Event()
        closes, serving_errors = [], []

        def held_close():
            closes.append(threading.get_ident())
            entered.set()
            assert release.wait(timeout=3.0), "Test did not release hardware boundary"
            close()
            raise OSError("synthetic INV3 source close failure")

        with tempfile.TemporaryDirectory(
            prefix="sc-inv3-", dir=os.environ["TMPDIR"]
        ) as directory:
            server = NativeBridgeServer(
                Path(directory) / "bridge.sock",
                runtime=owner._runtime,
                handshake_timeout=1.0,
                idle_timeout=2.0,
            )
            server.start()

            def serve():
                try:
                    server.serve_forever()
                except BaseException as error:
                    serving_errors.append(error)

            serving = threading.Thread(target=serve, name="inv3-test-reader")
            serving.start()
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(1.0)
            try:
                client.connect(str(server.socket_path))
                client.sendall(
                    encode_frame(
                        {
                            "protocol": BRIDGE_PROTOCOL,
                            "versions": [BRIDGE_VERSION],
                            "type": "hello",
                            "request_id": "hello",
                        }
                    )
                )
                assert recv_frame(client)["type"] == "hello_ack"
                with patch.object(stream, "close", side_effect=held_close):
                    client.sendall(
                        encode_frame(
                            {
                                "type": "command",
                                "command": "stop",
                                "request_id": "stop-failure",
                            }
                        )
                    )
                    assert entered.wait(timeout=1.0)
                    assert closes == [closes[0]] and closes[0] != serving.ident
                    token = owner._runtime.lifecycle.active.token
                    assert math.isfinite(token.deadline)
                    assert 0 < token.deadline - token.admitted_at <= 30.1
                    before = time.monotonic()
                    client.sendall(
                        encode_frame({"type": "heartbeat", "request_id": "held-pong"})
                    )
                    pong = receive(client, "held-pong")
                    assert pong["type"] == "pong" and pong["state"] == "processing"
                    client.sendall(
                        encode_frame(
                            {
                                "type": "command",
                                "command": "status",
                                "request_id": "held-status",
                            }
                        )
                    )
                    busy = receive(client, "held-status")
                    assert busy["command"] == "status" and busy["ok"] is False
                    assert busy["error_code"] == "busy" and busy["payload"] == {}
                    assert time.monotonic() - before < 1.0 and not release.is_set()
                    assert (
                        owner.sys_capture is system
                        and holder.target == system.ingest_frames
                    )
                    release.set()
                    failed = receive(client, "stop-failure")
                    assert failed["command"] == "stop" and failed["ok"] is False
                    assert failed["error_code"] == "capture_failure"
                    assert "synthetic INV3 source close failure" in failed["error"]
                    assert failed["state"] == "error" and failed["payload"] == {}
                    _bounded_wait(
                        lambda: not server._stop_finalizing.is_set(),
                        "Stop response finalizer",
                    )
                    client.sendall(
                        encode_frame(
                            {
                                "type": "command",
                                "command": "stop",
                                "request_id": "stop-replay",
                            }
                        )
                    )
                    replay = receive(client, "stop-replay")
                    assert replay["ok"] is False and replay["error"] == failed["error"]
                    assert len(closes) == 1 and stream.closed
                    assert owner.aec_capture is source and owner.sys_capture is system
                    assert session.active_marker_path.exists()
                    assert owner.resource_snapshot.state.value == "quarantined"
                    assert not owner.post_processing_pending and raw.is_durably_closed
            finally:
                release.set()
                # Free synthetic boundaries only after retained-proof assertions.
                cleanup_synthetic(owner, source, system, raw, batch)
                client.close()
                server.close()
                serving.join(timeout=2.0)
                assert not serving.is_alive() and not serving_errors

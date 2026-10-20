"""Real handshake/epoch/response routing for library-owned enrichment actions."""

import socket
import threading

from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    NativeBridgeServer,
    encode_frame,
)
from scarecrow.native_runtime import RuntimeCoordinator
from tests._native_bridge_support import _BridgeCapture, bridge_socket_path, recv_until


def test_real_hello_advertises_reference_actions_and_fences_connection_epoch(tmp_path):
    root = tmp_path / "library"
    root.mkdir()
    runtime = RuntimeCoordinator(capture=_BridgeCapture(), recordings_root=root)
    path = bridge_socket_path("enrichment-wire.sock")
    server = NativeBridgeServer(
        path, runtime=runtime, handshake_timeout=1.0, idle_timeout=3.0
    )
    server.start()
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(3)
    client.connect(str(path))
    try:
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "version": BRIDGE_VERSION,
                    "type": "hello",
                    "recording_document_versions": [3],
                }
            )
        )
        hello = recv_until(client, lambda frame: frame.get("type") == "hello_ack")
        assert "recording_enrichment_v1" in hello["capabilities"]
        epoch = hello["recording_document_epoch"]

        def send(request_id, payload, *, connection_epoch=epoch):
            frame = {
                "protocol": BRIDGE_PROTOCOL,
                "version": 1,
                "type": "command",
                "command": "recording_enrichment",
                "request_id": request_id,
                "payload": payload,
            }
            if connection_epoch is not None:
                frame["recording_document_epoch"] = connection_epoch
            client.sendall(encode_frame(frame))
            return recv_until(
                client,
                lambda f: (
                    f.get("request_id") == request_id and f.get("type") == "response"
                ),
            )

        refused = send(
            "missing-epoch", {"action": "settings_read"}, connection_epoch=None
        )
        assert not refused["ok"]
        first = send("read", {"action": "settings_read"})
        assert first["ok"] and first["payload"]["mode"] == "off"
        assert list(root.iterdir()) == []
        saved = send(
            "write",
            {
                "action": "settings_update",
                "library_id": str(root),
                "mode": "local_catalog",
                "expected_settings_revision": 0,
                "command_id": "enable-real-wire",
            },
        )
        assert saved["ok"], saved
        assert saved["payload"]["catalog_count"] == 0
        assert saved["payload"]["receipt"]["command_id"] == "enable-real-wire"
        repeated = send(
            "retry",
            {
                "action": "settings_update",
                "library_id": str(root),
                "mode": "local_catalog",
                "expected_settings_revision": 0,
                "command_id": "enable-real-wire",
            },
        )
        assert repeated["ok"]
        assert repeated["payload"]["receipt"] == saved["payload"]["receipt"]
    finally:
        client.close()
        server.close()
        worker.join(3)

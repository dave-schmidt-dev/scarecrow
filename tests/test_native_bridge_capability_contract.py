"""Cross-language contract: every capability the Swift client gates on is advertised."""

from __future__ import annotations

import re
import socket
import threading
import time
from pathlib import Path

from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    NativeBridgeServer,
    encode_frame,
)
from scarecrow.native_runtime import RuntimeCoordinator
from tests._native_bridge_support import _BridgeCapture, recv_frame

ROOT = Path(__file__).resolve().parents[1]
SWIFT_SOURCES = ROOT / "native" / "ScarecrowMac"
CONTAINS = re.compile(r"capabilities(?:\([^()]*\))?\.contains\(\"([^\"]+)\"\)")
SUPERSET = re.compile(r"capabilities\.isSuperset\(of:\s*\[([^\]]*)\]\)")


def swift_capability_gates() -> list[set[str]]:
    """Return any-of groups: one per ``||`` chain, one per required string."""
    groups: list[set[str]] = []
    for source in sorted(SWIFT_SOURCES.rglob("*.swift")):
        if "ScarecrowMacTests" in source.parts:
            continue
        for line in source.read_text().splitlines():
            for array in SUPERSET.findall(line):
                groups.extend({name} for name in re.findall(r"\"([^\"]+)\"", array))
            names = CONTAINS.findall(line)
            if not names:
                continue
            if "||" in line:
                groups.append(set(names))
            else:
                groups.extend({name} for name in names)
    return groups


def advertised_capabilities() -> set[str]:
    path = Path("/tmp") / f"scarecrow-test-{time.time_ns()}.sock"
    server = NativeBridgeServer(
        path,
        runtime=RuntimeCoordinator(capture=_BridgeCapture()),
        handshake_timeout=1.0,
        idle_timeout=2.0,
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
        hello = recv_frame(client)
        assert hello["type"] == "hello_ack"
        return set(hello["capabilities"])
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_hello_ack_advertises_every_swift_gated_capability() -> None:
    gates = swift_capability_gates()
    flat = set().union(*gates)
    # Guard the parser itself: known gates must be discovered.
    assert {
        "capture_snapshot",
        "capture_preferences_update",
        "recording_documents",
    } <= flat
    advertised = advertised_capabilities()
    missing = [sorted(group) for group in gates if not group & advertised]
    assert not missing, f"Swift gates on unadvertised capabilities: {missing}"

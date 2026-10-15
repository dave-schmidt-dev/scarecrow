"""Cross-language contract: every capability the Swift client gates on is advertised."""

from __future__ import annotations

import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    NativeBridgeServer,
    encode_frame,
)
from scarecrow.native_bridge.framing import BridgeProtocolError
from scarecrow.native_bridge.recording_document_transport import (
    compatible_response,
    negotiate_document_version,
    request_feature_error,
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


@pytest.mark.parametrize(
    "versions,selected", [(None, 2), ([1], 1), ([1, 2], 2), ([2, 3], 3), ([3, 4], 3)]
)
def test_common_version(versions, selected):
    hello = {} if versions is None else {"recording_document_versions": versions}
    chosen, epoch = negotiate_document_version(hello)
    assert chosen == selected and len(epoch) == 32
    assert negotiate_document_version(hello)[1] != epoch


@pytest.mark.parametrize(
    "values",
    [[], [True], [False, 3], ["3"], [3, 3], [0], [256], [4], list(range(1, 10))],
)
def test_malformed_or_future_advertisements(values):
    with pytest.raises(BridgeProtocolError):
        negotiate_document_version({"recording_document_versions": values})


def test_reconnect_epoch_fences_feature_request():
    frame = {
        "command": "recording_read",
        "payload": {},
        "recording_document_epoch": "old",
    }
    assert request_feature_error(frame, 3, "new", SimpleNamespace())
    frame["recording_document_epoch"] = "new"
    assert request_feature_error(frame, 3, "new", SimpleNamespace()) is None


def test_legacy_reader_receives_anchored_original_only():
    message = {
        "command": "recording_read",
        "payload": {
            "document_version": 3,
            "entries": [
                {
                    "line_index": 0,
                    "source_digest": "anchor",
                    "original_text": "source",
                    "text": "edited",
                    "speaker": "human",
                },
                {
                    "line_index": -1,
                    "source_digest": "",
                    "text": "addition",
                    "is_sidecar_addition": True,
                },
            ],
            "history": [{"correction": "edit"}],
            "summary_chunks": ["human summary"],
        },
    }
    response = compatible_response(message, 2)
    assert response["payload"]["entries"][0]["text"] == "source"
    assert len(response["payload"]["entries"]) == 1
    assert response["payload"]["correction_state_available"] is False
    assert response["payload"]["summary_chunks"] == []
    assert message["payload"]["entries"][0]["text"] == "edited"


def test_v3_socket_negotiation_fences_stale_epoch(tmp_path):
    runtime = RuntimeCoordinator(capture=_BridgeCapture(), recordings_root=tmp_path)
    server = NativeBridgeServer(
        tmp_path / "bridge.sock", runtime=runtime, handshake_timeout=1, idle_timeout=2
    )
    peer, connection = socket.socketpair()
    peer.settimeout(2)
    thread = threading.Thread(
        target=server.serve_connection, args=(connection,), daemon=True
    )
    thread.start()
    try:
        peer.sendall(
            encode_frame(
                {
                    "type": "hello",
                    "versions": [1],
                    "recording_document_versions": [1, 2, 3],
                }
            )
        )
        ack = recv_frame(peer)
        assert ack["recording_document_version"] == 3
        peer.sendall(
            encode_frame(
                {
                    "type": "command",
                    "command": "recording_document",
                    "request_id": "stale",
                    "payload": {"session_id": "synthetic"},
                    "recording_document_epoch": "old",
                }
            )
        )
        while (response := recv_frame(peer)).get("request_id") != "stale":
            pass
        assert (
            response["ok"] is False and response["error_code"] == "unsupported_version"
        )
    finally:
        peer.close()
        server.close()
        thread.join(timeout=2)


def test_legacy_reader_cannot_mutate_v3_or_leak_corrected_search():
    store = SimpleNamespace(
        load_document=lambda address: SimpleNamespace(document_version=3)
    )
    runtime = SimpleNamespace(document_store=store)
    frame = {"command": "recording_edit", "payload": {"session_id": "synthetic"}}
    assert request_feature_error(frame, 2, "epoch", runtime)
    response = compatible_response(
        {
            "command": "recording_search",
            "payload": {
                "results": [
                    {
                        "address": "synthetic",
                        "snippet": "corrected",
                        "document_version": 3,
                    }
                ]
            },
        },
        2,
        runtime,
    )
    assert (
        response["payload"]["results"] == []
        and response["payload"]["incomplete"] is True
    )


@pytest.mark.parametrize("incomplete", [False, True])
def test_legacy_search_preserves_unversioned_hits_without_store(incomplete):
    message = {
        "command": "recording_search",
        "payload": {
            "results": [{"address": "synthetic", "snippet": "source"}],
            "incomplete": incomplete,
        },
    }
    assert (
        compatible_response(message, 2, SimpleNamespace(document_store=None)) == message
    )


def test_legacy_search_filters_only_known_incompatible_versions_without_loading():
    def forbidden_load(_address):
        raise AssertionError("search projection must not reload documents")

    hits = [
        {"address": str(version), "document_version": version}
        for version in [1, 2, 3, 4]
    ]
    response = compatible_response(
        {"command": "recording_search", "payload": {"results": hits}},
        2,
        SimpleNamespace(document_store=SimpleNamespace(load_document=forbidden_load)),
    )
    assert response["payload"]["results"] == hits[:2]
    assert response["payload"]["incomplete"] is True


def test_human_draft_requires_schema3_current_epoch_before_dispatch():
    calls = []
    runtime = SimpleNamespace(
        document_store=SimpleNamespace(
            load_document=lambda address: calls.append(address)
        )
    )
    frame = {
        "command": "recording_edit",
        "recording_document_epoch": "current",
        "payload": {"session_id": "synthetic", "human_draft": {"operation": "save"}},
    }
    for selected in (1, 2):
        assert request_feature_error(frame, selected, "current", runtime)
    assert request_feature_error(frame, 3, "old-epoch", runtime)
    assert request_feature_error(frame, 3, "current", runtime) is None
    assert calls == []

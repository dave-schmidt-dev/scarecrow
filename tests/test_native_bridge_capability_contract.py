"""Cross-language contract: every capability the Swift client gates on is advertised."""

from __future__ import annotations

import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow.live_speaker_labels import validate_op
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
from scarecrow.runtime_protocol import (
    CommandName,
    RuntimeCommand,
    capture_control_request,
)
from tests._native_bridge_support import (
    _BridgeCapture,
    bridge_socket_path,
    recv_frame,
    recv_until,
)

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
    path = bridge_socket_path(f"scarecrow-test-{time.time_ns()}.sock")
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
    assert "prior_context_v1" in advertised
    assert "recording_agenda_v1" in advertised
    assert "recording_attachments_v1" in advertised
    missing = [sorted(group) for group in gates if not group & advertised]
    assert not missing, f"Swift gates on unadvertised capabilities: {missing}"


@pytest.mark.parametrize(
    "versions,selected",
    [(None, 2), ([1], 1), ([1, 2], 2), ([2, 3], 3), ([3, 4], 4)],
)
def test_common_version(versions, selected):
    hello = {} if versions is None else {"recording_document_versions": versions}
    chosen, epoch = negotiate_document_version(hello)
    assert chosen == selected and len(epoch) == 32
    assert negotiate_document_version(hello)[1] != epoch


@pytest.mark.parametrize(
    "values",
    [[], [True], [False, 3], ["3"], [3, 3], [0], [256], [5], list(range(1, 10))],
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


def test_v3_reader_sees_v4_source_only_without_split_feature_metadata():
    message = {
        "command": "recording_read",
        "payload": {
            "document_version": 4,
            "entries": [
                {
                    "line_index": 0,
                    "source_digest": "anchor",
                    "original_text": "source text",
                    "text": "first part",
                    "speaker": "Mira",
                }
            ],
            "feature_metadata": {"__human_speaker_splits_v1__": {"value": {}}},
            "participant_metadata": {"participants": []},
        },
    }
    response = compatible_response(message, 3)
    assert response["payload"]["is_read_only"] is True
    assert response["payload"]["entries"][0]["text"] == "source text"
    assert "feature_metadata" not in response["payload"]
    assert "participant_metadata" not in response["payload"]
    assert message["payload"]["entries"][0]["text"] == "first part"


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
    frame = {
        "command": "recording_edit",
        "payload": {"session_id": "synthetic"},
        "recording_document_epoch": "epoch",
    }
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


def test_v3_client_cannot_mutate_v4_document():
    store = SimpleNamespace(
        load_document=lambda address: SimpleNamespace(document_version=4)
    )
    runtime = SimpleNamespace(document_store=store)
    frame = {
        "command": "recording_edit",
        "payload": {"session_id": "synthetic"},
        "recording_document_epoch": "epoch",
    }
    assert "original source is read-only" in request_feature_error(
        frame, 3, "epoch", runtime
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


def test_v3_search_keeps_v3_corrected_hits_and_filters_only_v4():
    hits = [
        {
            "address": "v3-recording",
            "document_version": 3,
            "snippet": "corrected v3 snippet",
            "is_corrected": True,
        },
        {
            "address": "v4-recording",
            "document_version": 4,
            "snippet": "corrected v4 snippet",
            "is_corrected": True,
        },
    ]
    response = compatible_response(
        {"command": "recording_search", "payload": {"results": hits}}, 3
    )

    assert response["payload"]["results"] == [hits[0]]
    assert response["payload"]["incomplete"] is True
    assert hits[0]["snippet"] == "corrected v3 snippet"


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
    assert calls == ["synthetic"]


# The exact envelope ScarecrowBridgeFrameParser.command sends: ``protocol`` is
# top-level transport metadata on every command (BUG: it leaked into strict
# capture payloads, so every real capture_snapshot was refused and Start
# stayed disabled with "App selection unknown").
SWIFT_CAPTURE_FRAMES = {
    "capture_snapshot": {"routing_details_version": 1},
    "capture_preferences_update": {
        "expected_revision": 2,
        "changes": {"routing_mode": "all"},
        "routing_details_version": 1,
    },
}


def _swift_frame(command: str, payload: dict, request_id: str = "swift-1") -> dict:
    return {
        "protocol": BRIDGE_PROTOCOL,
        "version": BRIDGE_VERSION,
        "type": "command",
        "command": command,
        "request_id": request_id,
        "payload": payload,
    }


@pytest.mark.parametrize("command", sorted(SWIFT_CAPTURE_FRAMES))
def test_swift_capture_envelope_passes_strict_validation(command):
    parsed = RuntimeCommand.from_message(
        _swift_frame(command, SWIFT_CAPTURE_FRAMES[command])
    )
    assert "protocol" not in parsed.payload
    capture_control_request(parsed.name, parsed.payload)


@pytest.mark.parametrize("name", list(CommandName))
def test_envelope_protocol_never_enters_any_payload(name):
    frame = _swift_frame(name.value, {})
    # documentCommand adds the negotiated epoch to recording_* commands.
    frame["recording_document_epoch"] = "epoch-1"
    try:
        parsed = RuntimeCommand.from_message(frame)
    except ValueError:
        return  # Commands requiring a payload reject {} independently.
    assert "protocol" not in parsed.payload
    assert "recording_document_epoch" not in parsed.payload


def test_swift_participant_metadata_op_passes_strict_op_validation():
    # BUG: the epoch leaked into live_speaker_op payloads, so saving live
    # participant metadata failed "unexpected field for op".
    metadata = {
        "version": 1,
        "note_sha256": "0" * 64,
        "roster_revision": "rev-1",
        "participants": [],
    }
    op = {
        "op": "participant_metadata",
        "op_id": "op-1",
        "ts": 1.0,
        "metadata": metadata,
    }
    frame = _swift_frame("live_speaker_op", dict(op))
    frame["recording_document_epoch"] = "epoch-1"
    parsed = RuntimeCommand.from_message(frame)
    assert parsed.payload == op
    validate_op(parsed.payload)


class _SnapshotCapture(_BridgeCapture):
    """Minimal capture-controls owner shaped like the production snapshot."""

    revision = 2

    def capture_controls_snapshot(self, *, routing_details_version=None):
        snapshot: dict[str, object] = {
            "preferences": {
                "schema_version": 1,
                "revision": self.revision,
                "routing_mode": "all",
                "include_bundle_ids": [],
                "exclude_bundle_ids": [],
                "mic_gain": "normal",
                "sys_gain": "normal",
            },
            "recording": False,
            "paused": False,
            "capture_generation": 0,
        }
        if routing_details_version == 1:
            snapshot["routing_details_version"] = 1
            snapshot["routing"] = {
                "state": "unsupported",
                "applied": None,
                "receipt": None,
                "timing": {"availability": "unavailable"},
            }
        return snapshot

    def update_capture_preferences(self, changes, expected_revision):
        assert expected_revision == self.revision and changes
        self.revision += 1
        return self.capture_controls_snapshot()


def test_real_bridge_accepts_swift_capture_frames_end_to_end():
    path = bridge_socket_path(f"scarecrow-test-{time.time_ns()}.sock")
    server = NativeBridgeServer(
        path,
        runtime=RuntimeCoordinator(capture=_SnapshotCapture()),
        handshake_timeout=1.0,
        idle_timeout=5.0,
    )
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(5.0)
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
        expected_revision = {"capture_snapshot": 2, "capture_preferences_update": 3}
        for command in ("capture_snapshot", "capture_preferences_update"):
            request_id = f"swift-{command}"
            client.sendall(
                encode_frame(
                    _swift_frame(command, SWIFT_CAPTURE_FRAMES[command], request_id)
                )
            )
            reply = recv_until(
                client,
                lambda f, rid=request_id: (
                    f.get("type") == "response" and f.get("request_id") == rid
                ),
            )
            assert reply["ok"] is True, reply
            assert (
                reply["payload"]["preferences"]["revision"]
                == expected_revision[command]
            )
            assert reply["payload"]["routing_details_version"] == 1
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)

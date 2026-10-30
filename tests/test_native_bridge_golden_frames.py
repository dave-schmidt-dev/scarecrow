"""Golden bridge frames replayed through the real Python worker.

The Swift suite (``ScarecrowBridgeGoldenFrameTests``) reads the same
``tests/fixtures/bridge/*.json`` files: it asserts its encoders write these
requests and decodes these replies. Here each request goes through a real
``NativeBridgeServer`` + ``RuntimeCoordinator`` and the reply must match the
fixture exactly. Regression for 2026-10-17, when the Swift envelope keys
leaked into strict command payloads while both suites stayed green.
Regenerate replies with ``scripts/regenerate_bridge_golden_frames.py``.
"""

from __future__ import annotations

import pytest

from scarecrow.native_bridge import BRIDGE_PROTOCOL, BRIDGE_VERSION
from scarecrow.native_bridge.recording_document_transport import (
    negotiate_document_version,
)
from scarecrow.runtime_protocol import RuntimeCommand
from scripts import check_sensitive_content as gate
from tests._bridge_golden import (
    FIXTURE_DIR,
    FIXTURES,
    GOLDEN_EPOCH,
    HELLO,
    ROOT,
    canonical,
    fixture_path,
    load_fixture,
    replay,
)

_ENVELOPE = {"protocol", "version", "type", "command", "request_id", "payload"}
_COMMANDS = [name for name in FIXTURES if name != HELLO]


def test_hello_golden_frame_negotiates_v4_and_v3_remains_supported():
    fixture = load_fixture(HELLO)
    exchange = fixture["exchanges"][0]
    assert exchange["request"]["recording_document_versions"] == [1, 2, 3, 4]
    assert exchange["reply"]["recording_document_version"] == 4
    assert (
        negotiate_document_version({"recording_document_versions": [1, 2, 3]})[0] == 3
    )


def test_fixture_set_is_exactly_the_golden_list():
    assert sorted(p.stem for p in FIXTURE_DIR.glob("*.json")) == sorted(FIXTURES)


@pytest.mark.parametrize("name", FIXTURES)
def test_fixture_is_admitted_by_the_content_gate_without_a_hash(name):
    path = fixture_path(name)
    relative = path.relative_to(ROOT).as_posix()
    manifest = gate._load_manifest()
    assert relative not in manifest, "golden frames are allowlisted, never hash-pinned"
    assert gate._check_blob(relative, path.read_bytes(), manifest) is None


@pytest.mark.parametrize("name", FIXTURES)
def test_real_worker_replies_match_golden_frames(name, tmp_path):
    fixture = load_fixture(name)
    expected = [item["reply"] for item in fixture["exchanges"]]
    actual = replay(name, tmp_path)
    for index, (want, got) in enumerate(zip(expected, actual, strict=True)):
        assert canonical(got) == canonical(want), (
            f"{name} exchange {index}: the real worker's reply drifted from the "
            "golden frame. If the change is intended, run "
            "scripts/regenerate_bridge_golden_frames.py and check the Swift "
            "golden-frame tests still decode it."
        )


@pytest.mark.parametrize("name", _COMMANDS)
def test_requests_are_swift_envelopes_and_strip_to_their_payload(name):
    for item in load_fixture(name)["exchanges"]:
        request = item["request"]
        extra = set(request) - _ENVELOPE
        assert extra <= {"recording_document_epoch"}, extra
        if extra:
            assert request["recording_document_epoch"] == GOLDEN_EPOCH
        assert request["protocol"] == BRIDGE_PROTOCOL
        assert request["version"] == BRIDGE_VERSION
        assert request["type"] == "command"
        parsed = RuntimeCommand.from_message(request)
        assert parsed.name.value == request["command"]
        assert parsed.request_id == request["request_id"]
        # No envelope key may reach a strict payload validator.
        assert canonical(parsed.payload) == canonical(request["payload"])


@pytest.mark.parametrize("name", _COMMANDS)
def test_golden_replies_are_successful_responses_to_their_request(name):
    for item in load_fixture(name)["exchanges"]:
        reply, request = item["reply"], item["request"]
        assert reply["type"] == "response" and reply["ok"] is True, reply
        assert reply["request_id"] == request["request_id"]
        assert reply["command"] == request["command"]

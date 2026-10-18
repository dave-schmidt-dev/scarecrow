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

import json

import pytest

from scarecrow.native_bridge import BRIDGE_PROTOCOL, BRIDGE_VERSION
from scarecrow.runtime_protocol import RuntimeCommand
from tests._bridge_golden import (
    FIXTURE_DIR,
    FIXTURES,
    GOLDEN_EPOCH,
    HELLO,
    PROVENANCE,
    canonical,
    fixture_path,
    load_fixture,
    provenance_entry,
    provenance_key,
    replay,
)

_ENVELOPE = {"protocol", "version", "type", "command", "request_id", "payload"}
_COMMANDS = [name for name in FIXTURES if name != HELLO]


def test_fixture_set_is_exactly_the_golden_list():
    assert sorted(p.stem for p in FIXTURE_DIR.glob("*.json")) == sorted(FIXTURES)


@pytest.mark.parametrize("name", FIXTURES)
def test_fixture_bytes_match_synthetic_provenance(name):
    files = json.loads(PROVENANCE.read_text(encoding="utf-8"))["files"]
    text = fixture_path(name).read_text(encoding="utf-8")
    assert files.get(provenance_key(name)) == provenance_entry(name, text), (
        "run scripts/regenerate_bridge_golden_frames.py to re-pin the fixture"
    )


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

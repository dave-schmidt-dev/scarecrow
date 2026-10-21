"""INV-5 refusals for library Move to Trash: live, stale and bridged owners."""

import hashlib
import json
import os
import uuid

import pytest

from scarecrow.native_runtime.recording_trash import TOKEN_FILE
from scarecrow.recording_document import DocumentReadOnlyError
from scarecrow.runtime_protocol import RuntimeCommand
from tests.test_recording_trash_admission import prepare, seed, setup


def _owner_marker(pid, create_time):
    return json.dumps(
        {"pid": pid, "create_time": create_time, "start": "2026-10-19T12:00:00"}
    ).encode()


def test_live_owner_marker_refuses_library_trash(tmp_path):
    """INV-5: the running owner (PID plus start time) keeps the recording."""
    import psutil

    from scarecrow.session.active_marker import session_is_live

    ledger, _, directory = setup(tmp_path)
    marker = _owner_marker(os.getpid(), psutil.Process().create_time())
    (directory / ".active").write_bytes(marker)
    assert session_is_live(directory)
    with pytest.raises(DocumentReadOnlyError):
        prepare(ledger, directory)
    assert not (directory / TOKEN_FILE).exists()
    assert (directory / ".active").read_bytes() == marker
    assert (directory / "audio.opus").read_bytes() == b"synthetic audio bytes"


def test_stale_owner_marker_still_refuses_until_recovery_clears_it(tmp_path):
    """An ownerless dead marker stays protected; Trash never adopts recovery."""
    from scarecrow.session.active_marker import session_is_live

    ledger, _, directory = setup(tmp_path)
    (directory / ".active").write_bytes(_owner_marker(2**22 + 7, 1.0))
    assert not session_is_live(directory)
    with pytest.raises(DocumentReadOnlyError):
        prepare(ledger, directory)
    assert not (directory / TOKEN_FILE).exists()


def test_bridge_trash_prepare_refuses_live_owner_through_swift_envelope(tmp_path):
    """The Mac library's real frame reaches the refusal, not a payload error."""
    import psutil

    from scarecrow.native_bridge import BRIDGE_PROTOCOL, BRIDGE_VERSION
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.runtime_protocol import RuntimeErrorCode

    directory = seed(tmp_path)
    marker = _owner_marker(os.getpid(), psutil.Process().create_time())
    (directory / ".active").write_bytes(marker)
    info = directory.stat()
    frame = {
        "protocol": BRIDGE_PROTOCOL,
        "version": BRIDGE_VERSION,
        "type": "command",
        "command": "recording_trash_prepare",
        "request_id": "library-trash-1",
        "recording_document_epoch": "epoch-1",
        "payload": {
            "address": directory.name,
            "intent_id": str(uuid.uuid4()),
            "native_handles_drained": True,
            "bookmark": "c3ludGhldGlj",
            "resource_identity": f"{info.st_dev}:{info.st_ino}",
            "expected_source_sha256": hashlib.sha256(
                (directory / "transcript.jsonl").read_bytes()
            ).hexdigest(),
        },
    }
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        response = runtime.dispatch(RuntimeCommand.from_message(frame))
    finally:
        runtime.shutdown()
    assert response.ok is False
    assert response.error_code is RuntimeErrorCode.INVALID_STATE
    assert "protect" in (response.error or "")
    assert not (directory / TOKEN_FILE).exists()
    assert (directory / ".active").read_bytes() == marker


def _dead_capture_marker(**changes):
    marker = {
        "owner": "local-capture",
        "pid": 2**22 + 7,
        "create_time": 1.0,
        "start": "2026-10-19T11:38:41",
    }
    marker.update(changes)
    return json.dumps(marker).encode()


def _empty_capture(tmp_path, marker):
    ledger, _, directory = setup(tmp_path)
    (directory / "audio.opus").unlink()
    (directory / ".active").write_bytes(marker)
    (directory / ".recording_document.lock").write_bytes(b"")
    return ledger, directory


def test_dead_capture_with_no_audio_may_move_to_trash_keeping_its_marker(tmp_path):
    """A killed recorder that never wrote audio has nothing to recover."""
    from scarecrow.session.active_marker import session_is_live

    marker = _dead_capture_marker()
    ledger, directory = _empty_capture(tmp_path, marker)
    assert not session_is_live(directory)
    receipt = prepare(ledger, directory)
    assert receipt["state"] == "prepared"
    assert (directory / TOKEN_FILE).exists()
    assert (directory / ".active").read_bytes() == marker


@pytest.mark.parametrize(
    "name",
    [
        "audio.wav",
        "audio_sys.wav.incomplete",
        ".audio.wav.1.tmp",
        "aec_near_input.wav",
        "mix.opus",
        ".native-pipeline.json",
        "iphone_events.jsonl",
    ],
)
def test_dead_capture_with_audio_or_protected_evidence_still_refuses(tmp_path, name):
    marker = _dead_capture_marker()
    ledger, directory = _empty_capture(tmp_path, marker)
    (directory / name).write_bytes(b"x")
    with pytest.raises(DocumentReadOnlyError):
        prepare(ledger, directory)
    assert not (directory / TOKEN_FILE).exists()
    assert (directory / ".active").read_bytes() == marker


@pytest.mark.parametrize(
    "marker",
    [
        _dead_capture_marker(phase="recorded"),
        _dead_capture_marker(owner="native-import-supervisor"),
        _dead_capture_marker(owner=None),
        b"{not json",
        b"[]",
    ],
)
def test_other_dead_markers_keep_their_protection(tmp_path, marker):
    ledger, directory = _empty_capture(tmp_path, marker)
    with pytest.raises(DocumentReadOnlyError):
        prepare(ledger, directory)
    assert not (directory / TOKEN_FILE).exists()
    assert (directory / ".active").read_bytes() == marker


def test_live_capture_with_no_audio_still_refuses(tmp_path):
    import psutil

    marker = _dead_capture_marker(
        pid=os.getpid(), create_time=psutil.Process().create_time()
    )
    ledger, directory = _empty_capture(tmp_path, marker)
    with pytest.raises(DocumentReadOnlyError):
        prepare(ledger, directory)
    assert not (directory / TOKEN_FILE).exists()


def test_bridge_trash_prepare_accepts_dead_capture_with_no_audio(tmp_path):
    """The Mac library's real frame is admitted for an audio-less dead capture."""
    from scarecrow.native_bridge import BRIDGE_PROTOCOL, BRIDGE_VERSION
    from scarecrow.native_runtime import RuntimeCoordinator

    directory = seed(tmp_path)
    (directory / "audio.opus").unlink()
    marker = _dead_capture_marker()
    (directory / ".active").write_bytes(marker)
    info = directory.stat()
    frame = {
        "protocol": BRIDGE_PROTOCOL,
        "version": BRIDGE_VERSION,
        "type": "command",
        "command": "recording_trash_prepare",
        "request_id": "library-trash-2",
        "recording_document_epoch": "epoch-1",
        "payload": {
            "address": directory.name,
            "intent_id": str(uuid.uuid4()),
            "native_handles_drained": True,
            "bookmark": "c3ludGhldGlj",
            "resource_identity": f"{info.st_dev}:{info.st_ino}",
            "expected_source_sha256": hashlib.sha256(
                (directory / "transcript.jsonl").read_bytes()
            ).hexdigest(),
        },
    }
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        response = runtime.dispatch(RuntimeCommand.from_message(frame))
    finally:
        runtime.shutdown()
    assert response.ok is True, response.error
    assert (directory / ".active").read_bytes() == marker


def test_symlinked_marker_keeps_its_protection(tmp_path):
    ledger, directory = _empty_capture(tmp_path, _dead_capture_marker())
    real = tmp_path / "elsewhere.json"
    real.write_bytes(_dead_capture_marker())
    (directory / ".active").unlink()
    (directory / ".active").symlink_to(real)
    with pytest.raises(DocumentReadOnlyError):
        prepare(ledger, directory)

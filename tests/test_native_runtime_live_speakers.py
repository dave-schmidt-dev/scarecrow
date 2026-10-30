"""Tests for native runtime live speaker operations, bridge command and events.

Verifies live active-marker checks, invariant INV-7 (no SPEAKER_ leaks),
payload serialization limits, error paths, and bridge event emission.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import psutil
import pytest

from scarecrow.live_speaker_labels import LiveSpeakerState, snapshot
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import (
    CommandName,
    EventName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeState,
)


class _FakeLiveCapture:
    """Fake capture owner exposing an active session_id."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.session_started_at = 1000.0

    def stop(self) -> str:
        return "closed"


def _setup_live_session(
    tmp_path: Path,
    session_name: str = "live_session",
    entry_count: int = 5,
    *,
    is_live: bool = True,
) -> tuple[Path, RuntimeCoordinator]:
    """Create a temporary recording session and coordinator in RECORDING state."""
    session_dir = tmp_path / session_name
    session_dir.mkdir(parents=True, exist_ok=True)

    lines = [
        {
            "type": "transcript",
            "text": f"Live transcript turn {i}.",
            "elapsed": float(i),
            "source": "mic" if i % 2 == 0 else "sys",
            "speaker": "SPEAKER_00",
        }
        for i in range(entry_count)
    ]
    (session_dir / "transcript.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )

    if is_live:
        (session_dir / ".active").write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "create_time": psutil.Process().create_time(),
                }
            ),
            encoding="utf-8",
        )

    capture = _FakeLiveCapture(str(session_dir))
    coordinator = RuntimeCoordinator(capture=capture, recordings_root=tmp_path)
    coordinator._state = RuntimeState.RECORDING
    return session_dir, coordinator


def test_no_emitted_speaker_id_contains_speaker_pattern(tmp_path: Path) -> None:
    """Invariant INV-7: speaker identities must never contain 'SPEAKER_'."""
    _session_dir, coordinator = _setup_live_session(tmp_path, entry_count=4)
    try:
        cmd_snap = RuntimeCommand(
            name=CommandName.LIVE_SPEAKER_OP,
            request_id="req_snap",
            payload={"op": "snapshot"},
        )
        resp_snap = coordinator.dispatch(cmd_snap)
        assert resp_snap.ok is True
        speakers = resp_snap.payload.get("speakers", [])
        assignments = resp_snap.payload.get("assignments", {})
        assert len(speakers) > 0

        for spk in speakers:
            assert "SPEAKER_" not in spk["id"]
        for spk_id in assignments.values():
            assert "SPEAKER_" not in spk_id

        # Attempting an op that passes SPEAKER_xx must be rejected
        cmd_bad = RuntimeCommand(
            name=CommandName.LIVE_SPEAKER_OP,
            request_id="req_bad",
            payload={
                "op": "label",
                "speaker_id": "SPEAKER_00",
                "name": "Leaked Label",
            },
        )
        resp_bad = coordinator.dispatch(cmd_bad)
        assert resp_bad.ok is False
        assert resp_bad.error_code == RuntimeErrorCode.INVALID_COMMAND

        # Check emitted bridge events
        events = [
            e for e in coordinator.drain_events() if e.name is EventName.LIVE_SPEAKERS
        ]
        assert len(events) == 1
        for spk in events[0].payload.get("speakers", []):
            assert "SPEAKER_" not in spk["id"]
        for spk_id in events[0].payload.get("assignments", {}).values():
            assert "SPEAKER_" not in spk_id
    finally:
        coordinator.shutdown()


def test_2000_entry_snapshot_serializes_under_byte_cap(tmp_path: Path) -> None:
    """A 2,000-entry live speaker snapshot must serialize under 65,536 bytes."""
    _session_dir, coordinator = _setup_live_session(
        tmp_path, "large_session", entry_count=2000
    )
    try:
        cmd = RuntimeCommand(
            name=CommandName.LIVE_SPEAKER_OP,
            request_id="req_large",
            payload={"op": "snapshot"},
        )
        resp = coordinator.dispatch(cmd)
        assert resp.ok is True
        payload = resp.payload
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        assert len(encoded) <= 65536
        assert len(payload["assignments"]) == 2000

        events = [
            e for e in coordinator.drain_events() if e.name is EventName.LIVE_SPEAKERS
        ]
        assert len(events) == 1
        event_encoded = json.dumps(events[0].payload, separators=(",", ":")).encode(
            "utf-8"
        )
        assert len(event_encoded) <= 65536

        # Test snapshot truncation fallback when byte limit is artificially small
        small_snap = snapshot(
            LiveSpeakerState(
                speakers=resp.payload["speakers"],
                assignments=resp.payload["assignments"],
            ),
            max_bytes=1024,
        )
        assert small_snap.get("truncated") is True
        small_encoded = json.dumps(small_snap, separators=(",", ":")).encode("utf-8")
        assert len(small_encoded) <= 1024
    finally:
        coordinator.shutdown()


def test_live_speaker_op_errors_for_unknown_entry_id(tmp_path: Path) -> None:
    """Operations targeting non-existent entries must return INVALID_COMMAND."""
    _session_dir, coordinator = _setup_live_session(tmp_path, entry_count=2)
    try:
        coordinator.drain_events()
        cmd = RuntimeCommand(
            name=CommandName.LIVE_SPEAKER_OP,
            request_id="req_unknown",
            payload={
                "op": "assign",
                "entry_id": "line_999",
                "speaker_id": "ls:1",
                "scope": "turn",
            },
        )
        resp = coordinator.dispatch(cmd)
        assert resp.ok is False
        assert resp.error_code == RuntimeErrorCode.INVALID_COMMAND
        assert "unknown entry_id" in resp.error
        live_events = [
            e for e in coordinator.drain_events() if e.name is EventName.LIVE_SPEAKERS
        ]
        assert live_events == []
    finally:
        coordinator.shutdown()


def test_live_speaker_op_errors_without_live_active_owner(tmp_path: Path) -> None:
    """Operations must fail when the session does not have a live .active marker."""
    session_dir, coordinator = _setup_live_session(
        tmp_path, "dead_session", entry_count=3, is_live=False
    )
    try:
        cmd = RuntimeCommand(
            name=CommandName.LIVE_SPEAKER_OP,
            request_id="req_dead",
            payload={"op": "snapshot"},
        )
        resp = coordinator.dispatch(cmd)
        assert resp.ok is False
        assert resp.error_code == RuntimeErrorCode.INVALID_STATE
        assert "not live" in resp.error

        # Stale marker with non-running PID must also fail
        (session_dir / ".active").write_text(
            json.dumps({"pid": 999999}), encoding="utf-8"
        )
        resp_stale = coordinator.dispatch(cmd)
        assert resp_stale.ok is False
        assert resp_stale.error_code == RuntimeErrorCode.INVALID_STATE

        # Non-recording runtime state must fail
        coordinator._state = RuntimeState.IDLE
        resp_idle = coordinator.dispatch(cmd)
        assert resp_idle.ok is False
        assert resp_idle.error_code == RuntimeErrorCode.INVALID_STATE
    finally:
        coordinator.shutdown()


def test_valid_op_emits_exactly_one_live_speakers_event(tmp_path: Path) -> None:
    """Every successful live speaker operation emits exactly one bridge event."""
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    try:
        coordinator.drain_events()
        cmd_label = RuntimeCommand(
            name=CommandName.LIVE_SPEAKER_OP,
            request_id="req_label",
            payload={"op": "label", "speaker_id": "ls:mic", "name": "Alice"},
        )
        resp = coordinator.dispatch(cmd_label)
        assert resp.ok is True

        events = [
            e for e in coordinator.drain_events() if e.name is EventName.LIVE_SPEAKERS
        ]
        assert len(events) == 1
        event = events[0]
        assert event.payload["session_id"] == str(session_dir)
        speakers = {s["id"]: s["name"] for s in event.payload["speakers"]}
        assert speakers.get("ls:mic") == "Alice"

        # Journal file in session_dir should contain the op
        journal_file = session_dir / "speaker_ops.jsonl"
        assert journal_file.exists()
        lines = [json.loads(line) for line in journal_file.read_text().splitlines()]
        assert len(lines) == 1
        assert lines[0]["op"] == "label"
        assert lines[0]["name"] == "Alice"
        # The reply names the appended op so the client can undo it.
        assert resp.payload["op_id"] == lines[0]["op_id"]
    finally:
        coordinator.shutdown()


def test_sequential_fixture_ops_dispatch_successfully(tmp_path: Path) -> None:
    """Verify all canonical ops from fixtures execute via coordinator."""
    fixture_path = Path("tests/fixtures/live_speaker_ops.json")
    with open(fixture_path, encoding="utf-8") as f:
        fixture_ops = json.load(f)

    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    try:
        coordinator.drain_events()
        actual_ids = {}
        for idx, op_payload in enumerate(fixture_ops):
            operation = dict(op_payload)
            if operation["op"] == "assign":
                operation.pop("speaker_id")
                operation["create_new"] = True
            if operation["op"] == "undo":
                operation["target_op_id"] = actual_ids[operation["target_op_id"]]
            cmd = RuntimeCommand(
                name=CommandName.LIVE_SPEAKER_OP,
                request_id=f"req_fixture_{idx}",
                payload=operation,
            )
            resp = coordinator.dispatch(cmd)
            assert resp.ok is True, resp.error
            actual_ids[op_payload["op_id"]] = resp.payload["op_id"]
            events = [
                e
                for e in coordinator.drain_events()
                if e.name is EventName.LIVE_SPEAKERS
            ]
            assert len(events) == 1
            assert events[0].payload["session_id"] == str(session_dir)
    finally:
        coordinator.shutdown()


def test_unreadable_or_missing_transcript_returns_typed_error_without_journaling(
    tmp_path,
):
    session, coordinator = _setup_live_session(tmp_path, entry_count=1)
    try:
        source = session / "transcript.jsonl"
        for content in ["malformed", None]:
            if content is None:
                source.unlink()
            else:
                source.write_text(content)
            response = coordinator.dispatch(
                RuntimeCommand(
                    name=CommandName.LIVE_SPEAKER_OP,
                    request_id="invalid-source",
                    payload={
                        "op": "assign",
                        "entry_id": "line_0",
                        "scope": "turn",
                        "create_new": True,
                    },
                )
            )
            assert not response.ok
            assert response.error_code == RuntimeErrorCode.UNAVAILABLE
            assert "transcript source could not be validated" in response.error
            assert not (session / "speaker_ops.jsonl").read_text()
    finally:
        coordinator.shutdown()


def test_source_capacity_admission_returns_typed_unavailable(tmp_path, monkeypatch):
    from scarecrow import recording_document

    session, coordinator = _setup_live_session(tmp_path, entry_count=1)
    monkeypatch.setattr(recording_document, "MAX_DOCUMENT_BYTES", 16)
    try:
        response = coordinator.dispatch(
            RuntimeCommand(
                name=CommandName.LIVE_SPEAKER_OP,
                request_id="capacity-source",
                payload={
                    "op": "assign",
                    "entry_id": "line_0",
                    "scope": "turn",
                    "create_new": True,
                },
            )
        )
        assert not response.ok and response.error_code == RuntimeErrorCode.UNAVAILABLE
        assert not (session / "speaker_ops.jsonl").read_text()
    finally:
        coordinator.shutdown()


def test_suggestion_reload_swaps_library_snapshot_without_blocking_runtime(tmp_path):
    import queue
    import threading

    from scarecrow.live_speaker_detection import LiveSpeakerDetector, _Session
    from scarecrow.live_speaker_labels import journal_transaction
    from scarecrow.live_speaker_open_set import _Cluster
    from scarecrow.live_speaker_suggestions import SUGGESTION_NO_EVIDENCE
    from scarecrow.speaker_library.primitives import EMBEDDING_MODEL_ID

    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=1)
    library_path = tmp_path / "known_speakers.json"
    library_path.write_text("old", encoding="utf-8")
    load_started = threading.Event()
    finish_reload = threading.Event()
    writer_acquired = threading.Event()
    detection_done = threading.Event()
    loader_calls = 0
    replies = []
    detection_libraries = []
    matched_libraries = []
    errors = []

    class Library:
        def __init__(self):
            self._path = library_path
            self.available = True
            self.embedding_model = EMBEDDING_MODEL_ID

        def model_matches(self):
            return True

        def stats(self):
            return {"samples_per_speaker": {}}

        def match(self, _vector):
            matched_libraries.append(self)
            return []

    def load_library():
        nonlocal loader_calls
        loader_calls += 1
        if loader_calls > 1:
            load_started.set()
            if not finish_reload.wait(timeout=5):
                raise TimeoutError("test library reload was not released")
        return Library()

    state = _Session(session_dir, queue.Queue())
    state.entry_sources["line_0"] = "sys"
    detector = LiveSpeakerDetector(library_loader=load_library)
    detector._session = state
    old_library = detector._usable_library(state)
    library_path.write_text("new library contents", encoding="utf-8")

    def query():
        try:
            replies.append(
                detector.suggestions_for(state, "line_0", "sys", refresh=True)
            )
        except BaseException as exc:
            errors.append(exc)

    def write_journal():
        with journal_transaction(session_dir):
            writer_acquired.set()

    def detect():
        try:
            detection_libraries.append(
                detector._library_name(state, _Cluster([0.0]), "sys")
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            detection_done.set()

    threads = [threading.Thread(target=query)]
    try:
        threads[0].start()
        assert load_started.wait(timeout=2)
        writer = threading.Thread(target=write_journal)
        detection = threading.Thread(target=detect)
        threads.extend((writer, detection))
        writer.start()
        detection.start()
        assert writer_acquired.wait(timeout=2)
        assert detection_done.wait(timeout=2)
        assert detection_libraries == [None]
        assert matched_libraries == [old_library]
    finally:
        finish_reload.set()
        for thread in threads:
            thread.join(timeout=5)
        coordinator.shutdown()

    assert all(not thread.is_alive() for thread in threads)
    assert errors == [] and loader_calls == 2
    assert len(replies) == 1 and replies[0]["status"] == SUGGESTION_NO_EVIDENCE
    assert state.library is not old_library


@pytest.mark.parametrize(
    "broken_check", ["available", "model_matches", "embedding_model"]
)
def test_library_status_check_failure_is_latched_unavailable(tmp_path, broken_check):
    import queue

    from scarecrow.live_speaker_detection import LiveSpeakerDetector, _Session
    from scarecrow.live_speaker_suggestions import SUGGESTION_LIBRARY_UNAVAILABLE
    from scarecrow.speaker_library.primitives import EMBEDDING_MODEL_ID

    session_dir = tmp_path / "session"
    session_dir.mkdir()
    library_path = tmp_path / "library.json"
    library_path.write_text("synthetic library", encoding="utf-8")
    loader_calls = 0

    class BrokenLibrary:
        _path = library_path

        @property
        def available(self):
            if broken_check == "available":
                raise RuntimeError("synthetic availability failure")
            return True

        def model_matches(self):
            if broken_check == "model_matches":
                raise RuntimeError("synthetic model check failure")
            return True

        @property
        def embedding_model(self):
            if broken_check == "embedding_model":
                raise RuntimeError("synthetic model identity failure")
            return EMBEDDING_MODEL_ID

    def load_library():
        nonlocal loader_calls
        loader_calls += 1
        return BrokenLibrary()

    state = _Session(session_dir, queue.Queue())
    detector = LiveSpeakerDetector(library_loader=load_library)

    assert detector._usable_library(state) is None
    assert detector._usable_library(state) is None
    assert loader_calls == 1
    assert state.library_snapshot is not None
    assert state.library_snapshot.status == SUGGESTION_LIBRARY_UNAVAILABLE

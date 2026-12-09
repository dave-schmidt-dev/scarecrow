"""
Durable annotation projection, snapshots, operator notices, and final-flush transcript.
"""

from __future__ import annotations

import json
import uuid

from scarecrow.annotations import project_annotations
from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    RuntimeErrorCode,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.session import Session
from tests._native_runtime_support import (
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessSession,
    _HeadlessTranscriber,
    command,
)

_ANNOTATION_ID_1 = "00000000-0000-0000-0000-000000000001"
_ANNOTATION_ID_2 = "00000000-0000-0000-0000-000000000002"
_ANNOTATION_ID_3 = "00000000-0000-0000-0000-000000000003"


class _FinalTranscriptBatch(_HeadlessBatch):
    def __init__(self, owner: ScarecrowHeadlessCaptureOwner) -> None:
        super().__init__()
        self.owner = owner

    def flush_final(self, _mic, _system, *, include_ui) -> None:
        self.calls.append("flush")
        self.owner._on_batch_transcript(
            "final words", 12, include_ui=include_ui, source="mic"
        )


def test_annotations_are_persisted_with_provenance(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start", surface="native")).ok

    for kind in ("name", "note", "context", "task", "speaker"):
        response = runtime.dispatch(command(kind, kind, text=f"{kind} value"))
        assert response.ok

    notes = [event for event in session.events if event.get("type") == "note"]
    assert [event["tag"] for event in notes] == [
        "NAME",
        "NOTE",
        "CONTEXT",
        "TASK",
        "SPEAKERS",
    ]
    assert session.pending_name == "name value"
    assert all(event["source"] == "native" for event in notes)
    assert all(isinstance(event["elapsed"], int) for event in notes)
    assert all("T" in event["timestamp"] for event in notes)
    assert session.flushes == 5


def test_annotation_projector_preserves_creation_and_safe_noops() -> None:
    """Projection is append-only, deterministic, and safe on hostile history."""
    history = [
        {"type": "transcript", "text": "keep this", "elapsed": 1},
        {
            "type": "note",
            "tag": "TASK",
            "text": "original",
            "annotation_id": _ANNOTATION_ID_1.upper(),
            "timestamp": "created",
            "elapsed": 2,
            "source": "native",
        },
        {"type": "note", "tag": "NOTE", "text": "legacy"},
        {
            "type": "annotation_update",
            "annotation_id": _ANNOTATION_ID_1.replace("-", ""),
            "operation_id": "update-1",
            "text": "edited",
            "timestamp": "edited-at",
            "elapsed": 3,
            "source": "mac",
            "tag": "NOTE",
        },
        {
            "type": "annotation_update",
            "annotation_id": _ANNOTATION_ID_1.replace("-", ""),
            "operation_id": "update-1",
            "text": "duplicate must not apply",
        },
        {
            "type": "annotation_update",
            "annotation_id": _ANNOTATION_ID_2,
            "operation_id": "missing-1",
            "text": "missing target",
        },
        {"type": "annotation_delete", "annotation_id": _ANNOTATION_ID_1.upper()},
    ]

    projected = project_annotations(history)
    task = next(
        event for event in projected if event.get("annotation_id") == _ANNOTATION_ID_1
    )
    assert [event["type"] for event in projected] == ["transcript", "note", "note"]
    assert task["tag"] == "TASK"
    assert task["text"] == "edited"
    assert task["timestamp"] == "created"
    assert task["elapsed"] == 2
    assert task["source"] == "native"
    assert task["mutation"] == {
        "type": "annotation_update",
        "operation_id": "update-1",
        "source": "mac",
        "timestamp": "edited-at",
        "elapsed": 3,
    }
    assert projected[-1]["text"] == "legacy"
    assert project_annotations(projected) == projected


def test_annotation_projector_deletes_and_rejects_malformed_creates() -> None:
    history = [
        {
            "type": "note",
            "tag": "NAME",
            "text": "first",
            "annotation_id": _ANNOTATION_ID_1,
        },
        {
            "type": "note",
            "tag": "NAME",
            "text": "second",
            "annotation_id": _ANNOTATION_ID_2,
        },
        {
            "type": "annotation_delete",
            "annotation_id": _ANNOTATION_ID_2,
            "operation_id": "d2",
        },
        {
            "type": "annotation_delete",
            "annotation_id": _ANNOTATION_ID_2,
            "operation_id": "d3",
        },
        {
            "type": "annotation_delete",
            "annotation_id": _ANNOTATION_ID_1,
            "operation_id": "d1",
        },
        {"type": "note", "tag": "TASK", "annotation_id": "bad"},
    ]
    assert project_annotations(history) == []


def test_runtime_annotation_mutations_refresh_pending_name(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(
        command("name", text="First", annotation_id=_ANNOTATION_ID_1)
    ).ok
    assert runtime.dispatch(
        command("name", text="Second", annotation_id=_ANNOTATION_ID_2)
    ).ok
    assert session.pending_name == "Second"
    assert runtime.dispatch(
        command(
            "annotation_delete",
            annotation_id=_ANNOTATION_ID_2,
            operation_id="delete-2",
        )
    ).ok
    assert session.pending_name == "First"
    assert runtime.dispatch(
        command(
            "annotation_delete",
            annotation_id=_ANNOTATION_ID_1,
            operation_id="delete-1",
        )
    ).ok
    assert session.pending_name is None
    assert [event["type"] for event in session.events[-2:]] == [
        "annotation_delete",
        "annotation_delete",
    ]


def test_annotation_snapshot_replays_the_durable_projection(tmp_path) -> None:
    """Task 2.1 / reconnect replay.

    A Mac client keeps its annotation list optimistically, so a client that
    attaches mid-session — or reconnects after a dropped socket — knows
    nothing about what is durable. The snapshot is the only correct answer:
    reissuing the mutation commands would duplicate operations, and trusting
    the client's local list would resurrect deleted notes.
    """
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    empty = runtime.dispatch(command("annotations"))
    assert empty.ok and empty.payload["annotations"] == []
    assert empty.payload["revision"] == 0

    assert runtime.dispatch(
        command("note", text="one", annotation_id=_ANNOTATION_ID_1)
    ).ok
    assert runtime.dispatch(
        command("note", text="two", annotation_id=_ANNOTATION_ID_2)
    ).ok
    assert runtime.dispatch(
        command("note", text="three", annotation_id=_ANNOTATION_ID_3)
    ).ok
    assert runtime.dispatch(
        command(
            "annotation_update",
            annotation_id=_ANNOTATION_ID_2,
            text="two edited",
            operation_id="op-1",
        )
    ).ok
    assert runtime.dispatch(
        command(
            "annotation_delete",
            annotation_id=_ANNOTATION_ID_3,
            operation_id="op-2",
        )
    ).ok

    snapshot = runtime.dispatch(command("annotations"))
    assert snapshot.ok
    items = snapshot.payload["annotations"]
    # Matches durable create/update/delete history: the edit is applied, the
    # delete is honored, and nothing is duplicated.
    assert [(i["annotation_id"], i["text"]) for i in items] == [
        (_ANNOTATION_ID_1, "one"),
        (_ANNOTATION_ID_2, "two edited"),
    ]
    assert snapshot.payload["revision"] == 5
    assert snapshot.payload["session_id"] == str(session.session_dir)


def test_annotation_snapshot_revision_only_advances_on_applied_changes(
    tmp_path,
) -> None:
    """A rejected duplicate must not look like fresh state.

    The revision is what a reconnecting client uses to decide whether a
    snapshot is newer than its own edit. If a no-op mutation bumped it, a
    stale snapshot would out-rank a real local change.
    """
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(
        command("note", text="one", annotation_id=_ANNOTATION_ID_1)
    ).ok
    first = runtime.dispatch(command("annotations")).payload["revision"]

    # Replayed operation id — the projector already treats it as a no-op.
    assert runtime.dispatch(
        command(
            "annotation_update",
            annotation_id=_ANNOTATION_ID_1,
            text="edited",
            operation_id="op-1",
        )
    ).ok
    applied = runtime.dispatch(command("annotations")).payload["revision"]
    assert applied == first + 1

    replay = runtime.dispatch(
        command(
            "annotation_update",
            annotation_id=_ANNOTATION_ID_1,
            text="edited again",
            operation_id="op-1",
        )
    )
    assert replay.ok
    assert replay.payload["result"]["applied"] is False
    assert runtime.dispatch(command("annotations")).payload["revision"] == applied
    # And the duplicate created no second item.
    assert len(runtime.dispatch(command("annotations")).payload["annotations"]) == 1


def test_annotation_snapshot_is_scoped_to_the_live_session(tmp_path) -> None:
    """A snapshot names its session so a reply from the previous one can be
    discarded instead of rendered as cross-session state."""
    sessions: list[_HeadlessSession] = []

    def _make_session(**_kwargs):
        root = tmp_path / f"run-{len(sessions)}"
        root.mkdir()
        session = _HeadlessSession(root)
        sessions.append(session)
        return session

    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=_make_session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    owner.start({"surface": "native"})
    owner.append_annotation(
        "note", "first session", source="native", annotation_id=_ANNOTATION_ID_1
    )
    first = owner.annotation_snapshot()
    owner.stop()

    owner.start({"surface": "native"})
    second = owner.annotation_snapshot()

    assert first["session_id"] != second["session_id"]
    assert second["annotations"] == []
    assert second["revision"] == 0  # not carried across sessions


def test_annotation_snapshot_requires_an_active_capture() -> None:
    runtime = RuntimeCoordinator()
    response = runtime.dispatch(command("annotations"))
    assert response.ok is False
    assert response.error_code is RuntimeErrorCode.INVALID_STATE


def test_operator_notices_reach_the_event_lane(tmp_path) -> None:
    """Saves and control changes echo into the native surface's event lane.

    The native transcript has a centre column for what the TUI splits between
    its banner row and its overlay panel.  Before this, only segment rotation
    reached it, so saving context produced a transient toast and nothing else.
    """
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    events: list = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=events.append)
    assert runtime.dispatch(command("start", surface="native")).ok

    assert runtime.dispatch(command("context", text="Q3 planning")).ok
    assert runtime.dispatch(command("task", text="")).ok
    assert runtime.dispatch(command("speaker", text="mic:Dave sys:Mira,Jordan")).ok
    assert runtime.dispatch(command("mute", source="mic", muted=True)).ok
    assert runtime.dispatch(command("gain", source="mic", preset="high")).ok
    assert runtime.dispatch(command("pause")).ok
    assert runtime.dispatch(command("resume")).ok
    assert runtime.dispatch(command("flush")).ok

    lane = [
        event.payload["text"]
        for event in events
        if event.name is EventName.TRANSCRIPT and event.payload.get("source") == "event"
    ]
    assert lane == [
        "[CONTEXT] Q3 planning",
        "\u2691 [TASK] moment flagged",
        "[SPEAKERS] mic:Dave sys:Mira,Jordan",
        "Speakers set \u2014 mic: Dave | sys: Mira, Jordan",
        "Mic muted",
        "Mic gain \u2192 high",
        "Recording paused",
        "Recording resumed",
        "Flushed pending audio",
    ]
    # The lane is a live echo, not a second record: the durable copy is the
    # session's own ``note`` event, which must not gain transcript rows.
    assert not [
        event
        for event in session.events
        if event.get("type") == "transcript" and event.get("source") == "event"
    ]


def test_event_lane_notices_never_fail_the_command_they_describe() -> None:
    """A notice that cannot be rendered is dropped, not raised."""
    runtime = RuntimeCoordinator()

    class _Exploding:
        @property
        def elapsed(self):
            raise RuntimeError("elapsed unavailable")

    runtime.capture = _Exploding()
    runtime._emit_event_line("still fine")
    runtime._emit_event_line("   ")


def test_annotations_survive_owner_stop_in_canonical_jsonl(tmp_path) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start", surface="native")).ok
    assert runtime.dispatch(command("name", "name", text="Parity Check")).ok
    assert runtime.dispatch(command("note", "note", text="Persist me")).ok
    assert runtime.dispatch(command("stop", "stop")).ok

    events = [
        json.loads(line)
        for line in session.transcript_path.read_text(encoding="utf-8").splitlines()
    ]
    annotations = [event for event in events if event.get("type") == "note"]
    assert [event["tag"] for event in annotations] == ["NAME", "NOTE"]
    assert [event["text"] for event in annotations] == ["Parity Check", "Persist me"]
    assert all(event["source"] == "native" for event in annotations)
    assert all("timestamp" in event and "elapsed" in event for event in annotations)


def test_native_stop_persists_and_emits_final_flush_transcript(tmp_path) -> None:
    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **kwargs: _FinalTranscriptBatch(kwargs["owner"]),
        sys_audio=False,
    )
    runtime_events = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=runtime_events.append)

    assert runtime.dispatch(command("start", surface="native")).ok
    stopped = runtime.dispatch(command("stop", "stop"))
    assert stopped.ok

    events = [
        json.loads(line)
        for line in session.transcript_path.read_text(encoding="utf-8").splitlines()
    ]
    transcript = next(event for event in events if event.get("type") == "transcript")
    assert transcript["text"] == "final words"
    assert transcript["elapsed"] == 12
    emitted = next(
        event for event in runtime_events if event.name is EventName.TRANSCRIPT
    )
    assert emitted.payload == {
        "text": "final words",
        "source": "mic",
        "final": True,
        "elapsed": 12.0,
    }


def test_annotation_validation_and_invalid_state_are_typed() -> None:
    runtime = RuntimeCoordinator()
    assert runtime.dispatch(command("note", text="hello")).error_code.value == (
        "invalid_state"
    )
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(command("note", "empty", text="   ")).error_code.value == (
        "invalid_command"
    )
    oversized = "x" * 16_385
    assert (
        runtime.dispatch(command("note", "oversized", text=oversized)).error_code.value
        == "invalid_command"
    )


def test_annotation_mutations_reject_inactive_targets_and_allow_replays(
    tmp_path,
) -> None:
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    assert runtime.dispatch(
        command("note", text="temporary", annotation_id=_ANNOTATION_ID_1)
    ).ok
    deleted = runtime.dispatch(
        command(
            "annotation_delete",
            annotation_id=_ANNOTATION_ID_1,
            operation_id="delete-once",
        )
    )
    assert deleted.ok

    replay = runtime.dispatch(
        command(
            "annotation_delete",
            annotation_id=_ANNOTATION_ID_1,
            operation_id="delete-once",
        )
    )
    assert replay.ok
    assert replay.payload["result"]["applied"] is False

    for action, operation_id in (
        ("annotation_update", "update-inactive"),
        ("annotation_delete", "delete-inactive"),
    ):
        response = runtime.dispatch(
            command(
                action,
                annotation_id=_ANNOTATION_ID_1,
                text="must not apply",
                operation_id=operation_id,
            )
        )
        assert not response.ok
        assert response.error_code is RuntimeErrorCode.STALE


def test_annotation_ids_are_uuid_canonical_and_generated_ids_are_uuid(
    tmp_path,
) -> None:
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok

    invalid = runtime.dispatch(
        command("note", text="invalid ID", annotation_id="not-a-uuid")
    )
    assert not invalid.ok
    assert invalid.error_code is RuntimeErrorCode.INVALID_COMMAND

    created = runtime.dispatch(command("note", text="generated ID"))
    assert created.ok
    uuid.UUID(created.payload["annotation_id"])

    assert runtime.dispatch(
        command("note", text="lowercase ID", annotation_id=_ANNOTATION_ID_1)
    ).ok
    updated = runtime.dispatch(
        command(
            "annotation_update",
            annotation_id=_ANNOTATION_ID_1.upper(),
            text="uppercase update",
            operation_id="uppercase-update",
        )
    )
    assert updated.ok
    assert updated.payload["result"]["applied"] is True
    snapshot = runtime.dispatch(command("annotations"))
    note = next(
        item
        for item in snapshot.payload["annotations"]
        if item["annotation_id"] == _ANNOTATION_ID_1
    )
    assert note["text"] == "uppercase update"


def test_legacy_non_uuid_note_projects_and_can_be_deleted(tmp_path) -> None:
    legacy = {
        "type": "note",
        "tag": "NOTE",
        "text": "legacy note",
        "annotation_id": "legacy-1",
    }
    assert [n["text"] for n in project_annotations([legacy])] == ["legacy note"]

    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)
    assert runtime.dispatch(command("start")).ok
    owner._annotation_history.append(dict(legacy))

    deleted = runtime.dispatch(
        command(
            "annotation_delete", annotation_id="legacy-1", operation_id="del-legacy"
        )
    )
    assert deleted.ok
    assert deleted.payload["result"]["applied"] is True
    snapshot = runtime.dispatch(command("annotations"))
    assert snapshot.payload["annotations"] == []


def test_meeting_type_command_lifecycle_and_persistence(tmp_path) -> None:
    session = _HeadlessSession(tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=lambda **_kwargs: session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(capture=owner)

    # 1. Rejected when idle (outside recording)
    idle_resp = runtime.dispatch(command("meeting_type", meeting_type="class"))
    assert not idle_resp.ok
    assert idle_resp.error_code == RuntimeErrorCode.INVALID_STATE

    # Start recording
    assert runtime.dispatch(command("start", surface="native")).ok

    # 2. Rejects bad meeting_type value
    bad_resp = runtime.dispatch(
        {"command": "meeting_type", "payload": {"meeting_type": "invalid"}}
    )
    assert not bad_resp.ok
    assert bad_resp.error_code == RuntimeErrorCode.INVALID_COMMAND

    # 3. Accepted while recording
    rec_resp = runtime.dispatch(command("meeting_type", meeting_type="class"))
    assert rec_resp.ok
    assert rec_resp.payload["meeting_type"] == "class"

    mt_events = [e for e in session.events if e.get("type") == "meeting_type"]
    assert len(mt_events) == 1
    assert mt_events[0]["meeting_type"] == "class"
    assert isinstance(mt_events[0]["elapsed"], int)
    assert "T" in mt_events[0]["timestamp"]

    # 4. Accepted while paused
    assert runtime.dispatch(command("pause")).ok
    paused_resp = runtime.dispatch(command("meeting_type", meeting_type="work"))
    assert paused_resp.ok
    assert paused_resp.payload["meeting_type"] == "work"

    mt_events = [e for e in session.events if e.get("type") == "meeting_type"]
    assert len(mt_events) == 2
    assert mt_events[1]["meeting_type"] == "work"

    # 5. Rejected after stop (processing/stopped state)
    assert runtime.dispatch(command("stop")).ok
    stopped_resp = runtime.dispatch(command("meeting_type", meeting_type="general"))
    assert not stopped_resp.ok
    assert stopped_resp.error_code in {
        RuntimeErrorCode.INVALID_STATE,
        RuntimeErrorCode.BUSY,
    }

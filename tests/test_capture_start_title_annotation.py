"""A title supplied at Start is durable annotation state, not session metadata."""

from __future__ import annotations

import json
import re
import uuid

from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.config import Config
from scarecrow.native_runtime import EventName, RuntimeCoordinator
from scarecrow.session import Session
from tests._native_runtime_support import (
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessTranscriber,
    command,
)


def _owner(tmp_path, *, session_factory=Session):
    owner = HeadlessCaptureExecutor(
        cfg=Config(DEFAULT_RECORDINGS_DIR=tmp_path),
        transcriber=_HeadlessTranscriber(),
        session_factory=session_factory,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )
    events = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=events.append)
    return owner, runtime, events


def _events(session):
    return [
        json.loads(line)
        for line in session.transcript_path.read_text(encoding="utf-8").splitlines()
    ]


def _notes(session):
    return [event for event in _events(session) if event.get("type") == "note"]


def _shutdown(owner, runtime):
    try:
        if owner._recording:
            owner.stop()
    finally:
        runtime.shutdown()


def test_start_title_is_one_durable_name_annotation_with_uuid(tmp_path):
    owner, runtime, _emitted = _owner(tmp_path)
    append_annotation = owner.append_annotation

    def append_after_start(kind, text, *, source, annotation_id=None):
        assert not owner._controls_lock._is_owned()
        assert not owner._lock._is_owned()
        assert owner._recording is True
        return append_annotation(kind, text, source=source, annotation_id=annotation_id)

    owner.append_annotation = append_after_start
    try:
        assert runtime.dispatch(
            command("start", "start", session_name="CB Ricki Call")
        ).ok

        notes = _notes(owner._session)
        assert len(notes) == 1
        assert notes[0]["tag"] == "NAME"
        assert notes[0]["text"] == "CB Ricki Call"
        assert notes[0]["source"] == "start"
        assert re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            notes[0]["annotation_id"],
        )
        assert str(uuid.UUID(notes[0]["annotation_id"])) == notes[0]["annotation_id"]
        assert owner._session.pending_rename_target() is not None
    finally:
        _shutdown(owner, runtime)


def test_start_title_survives_an_interrupted_session(tmp_path):
    owner, runtime, _emitted = _owner(tmp_path)
    try:
        assert runtime.dispatch(command("start", "start", session_name="Planning")).ok
        session_dir = owner._session.session_dir

        interrupted = Session.open_existing(session_dir)
        notes = _notes(interrupted)
        assert [(note["tag"], note["text"]) for note in notes] == [("NAME", "Planning")]
    finally:
        _shutdown(owner, runtime)


def test_deleting_start_title_clears_pending_name(tmp_path):
    owner, runtime, _emitted = _owner(tmp_path)
    try:
        assert runtime.dispatch(command("start", "start", session_name="Planning")).ok
        note = _notes(owner._session)[0]
        assert owner._session.pending_rename_target() is not None

        deleted = owner.delete_annotation(
            note["annotation_id"], operation_id="delete-title", source="native"
        )

        assert deleted["applied"] is True
        assert owner._session.pending_rename_target() is None
        assert _events(owner._session)[-1]["type"] == "annotation_delete"
    finally:
        _shutdown(owner, runtime)


def test_timestamp_led_start_name_does_not_write_name_note(tmp_path):
    owner, runtime, _emitted = _owner(tmp_path)
    try:
        assert runtime.dispatch(
            command(
                "start",
                "start",
                session_name="2026-10-30_12-00-00_legacy",
            )
        ).ok
        assert _notes(owner._session) == []
    finally:
        _shutdown(owner, runtime)


def test_failed_start_title_append_does_not_fail_start(tmp_path):
    def failing_session_factory(**kwargs):
        session = Session(**kwargs)
        append_event = session.append_event

        def append_with_failed_start_title(event):
            if event.get("type") == "note" and event.get("tag") == "NAME":
                return False
            return append_event(event)

        session.append_event = append_with_failed_start_title
        return session

    owner, runtime, events = _owner(tmp_path, session_factory=failing_session_factory)
    try:
        response = runtime.dispatch(command("start", "start", session_name="Planning"))

        assert response.ok
        assert owner._recording is True
        assert any(
            event.name is EventName.WARNING
            and "Start title" in event.payload.get("message", "")
            for event in events
        )
    finally:
        _shutdown(owner, runtime)

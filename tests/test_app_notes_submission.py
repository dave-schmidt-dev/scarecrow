"""Native note/task persistence; TUI overlay/input/Enter/local counters retired."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from scarecrow.native_runtime import CommandName, RuntimeCommand
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import native_pipeline


async def test_empty_note_submission_is_noop() -> None:
    """Whitespace NOTE is a typed rejection with no canonical event write."""
    async with native_pipeline(with_runtime=True) as owner:
        session = owner.session
        before = session.transcript_path.read_bytes()
        revision = owner.annotation_snapshot()["revision"]
        with patch.object(
            session, "append_event", wraps=session.append_event
        ) as append:
            response = owner._runtime.dispatch(
                RuntimeCommand(CommandName.NOTE, "empty-note", {"text": "   "})
            )
            assert not response.ok and response.error_code.value == "invalid_command"
            append.assert_not_called()
        assert session.transcript_path.read_bytes() == before
        assert owner.annotation_snapshot()["revision"] == revision


async def test_note_submission_writes_to_session(tmp_path: Path) -> None:
    """Actual NOTE/TASK commands append and flush, then survive actual Stop."""
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        session = owner.session
        with patch.object(session, "force_flush", wraps=session.force_flush) as flush:
            assert owner._runtime.dispatch(
                RuntimeCommand(CommandName.NOTE, "note", {"text": "plain note here"})
            ).ok
            assert owner._runtime.dispatch(
                RuntimeCommand(CommandName.TASK, "task", {"text": "save this note"})
            ).ok
            assert flush.call_count == 2
        note_events = [
            e for e in _read_jsonl(session.transcript_path) if e.get("type") == "note"
        ]
        assert any(
            e.get("tag") == "TASK" and "save this note" in e.get("text", "")
            for e in note_events
        )
        assert [(e["tag"], e["text"]) for e in note_events] == [
            ("NOTE", "plain note here"),
            ("TASK", "save this note"),
        ]
        assert all(e["source"] == "native" and e["timestamp"] for e in note_events)
        assert owner._runtime.dispatch(RuntimeCommand(CommandName.STOP, "stop")).ok
        assert session._finalized and session._transcript_file is None
        persisted = [
            e for e in _read_jsonl(session.transcript_path) if e.get("type") == "note"
        ]
        assert persisted == note_events

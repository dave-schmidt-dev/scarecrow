"""Native empty marker commands; TUI preview labels/flags/counters are retired."""

from __future__ import annotations

from pathlib import Path

from scarecrow.native_runtime import CommandName, RuntimeCommand
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import native_pipeline


async def _empty_marker(root, name, tag):
    async with native_pipeline(with_runtime=True, recordings_dir=root) as owner:
        runtime, session = owner._runtime, owner.session
        before = session.transcript_path.read_bytes()
        for rejected in (CommandName.NAME, CommandName.NOTE, CommandName.SPEAKER):
            response = runtime.dispatch(
                RuntimeCommand(rejected, f"empty-{rejected.value}", {"text": "   "})
            )
            assert not response.ok and response.error_code.value == "invalid_command"
            assert session.transcript_path.read_bytes() == before
        assert runtime.dispatch(RuntimeCommand(name, "empty-marker", {"text": ""})).ok
        note_events = [
            e for e in _read_jsonl(session.transcript_path) if e.get("type") == "note"
        ]
        assert len(note_events) == 1
        assert note_events[0]["tag"] == tag and note_events[0]["text"] == ""
        assert note_events[0]["source"] == "native"
        assert (
            note_events[0]["timestamp"] and note_events[0]["elapsed"] == owner.elapsed
        )


async def test_bare_t_emits_zero_content_task_event(tmp_path: Path) -> None:
    """Native TASK retains the bare /t canonical empty-marker behavior."""
    await _empty_marker(tmp_path, CommandName.TASK, "TASK")


async def test_bare_task_emits_zero_content_task_event(tmp_path: Path) -> None:
    """Native TASK retains the bare /task canonical empty-marker behavior."""
    await _empty_marker(tmp_path, CommandName.TASK, "TASK")


async def test_bare_c_emits_zero_content_context_event(tmp_path: Path) -> None:
    await _empty_marker(tmp_path, CommandName.CONTEXT, "CONTEXT")


async def test_t_with_text_unchanged(tmp_path: Path) -> None:
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        assert owner._runtime.dispatch(
            RuntimeCommand(CommandName.TASK, "task", {"text": "follow up on budget"})
        ).ok
        note_events = [
            e
            for e in _read_jsonl(owner.session.transcript_path)
            if e.get("type") == "note"
        ]
        assert len(note_events) == 1
        assert note_events[0]["tag"] == "TASK"
        assert note_events[0]["text"] == "follow up on budget"

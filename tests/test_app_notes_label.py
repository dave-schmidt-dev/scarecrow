"""
_notes_label_for pure-helper unit tests and the bare /t, /task, /c marker-flag shortcut
behavior.
"""

from __future__ import annotations

from pathlib import Path

from textual.widgets import Input

from scarecrow.app import ScarecrowApp
from tests.helpers import _app, _read_jsonl

# ---------------------------------------------------------------------------
# _notes_label_for — pure helper, no TUI needed
# ---------------------------------------------------------------------------


class TestNotesLabelFor:
    """Direct unit tests for the _notes_label_for pure helper."""

    def _make_app(self) -> ScarecrowApp:
        from scarecrow.app import ScarecrowApp

        return ScarecrowApp()

    def test_non_sp_command_returns_default_label(self) -> None:
        app = self._make_app()
        result = app._notes_label_for("/task do something")
        assert result == app._DEFAULT_NOTES_LABEL

    def test_empty_input_returns_default_label(self) -> None:
        app = self._make_app()
        assert app._notes_label_for("") == app._DEFAULT_NOTES_LABEL

    def test_sp_alone_returns_hint_empty(self) -> None:
        app = self._make_app()
        assert app._notes_label_for("/sp") == app._SPEAKERS_HINT_EMPTY

    def test_speakers_alone_returns_hint_empty(self) -> None:
        app = self._make_app()
        assert app._notes_label_for("/speakers") == app._SPEAKERS_HINT_EMPTY

    def test_sp_with_mic_and_sys_renders_preview(self) -> None:
        app = self._make_app()
        result = app._notes_label_for("/sp mic:Dave sys:Mike,Justin")
        assert "mic: Dave" in result
        assert "sys: Mike, Justin" in result
        assert "preview" in result

    def test_speakers_long_form_with_args_renders_preview(self) -> None:
        app = self._make_app()
        result = app._notes_label_for("/speakers sys:Alice,Bob")
        assert "sys: Alice, Bob" in result

    def test_sp_with_bare_names_renders_mic_preview(self) -> None:
        """Bare names (no prefix) are treated as mic speakers in the hint."""
        app = self._make_app()
        result = app._notes_label_for("/sp Dave Sarah")
        assert "mic: Dave, Sarah" in result

    def test_sp_with_only_whitespace_args_returns_hint_empty(self) -> None:
        """'/sp ' (trailing space, no real content) should show the empty hint."""
        app = self._make_app()
        result = app._notes_label_for("/sp   ")
        assert result == app._SPEAKERS_HINT_EMPTY

    def test_case_insensitive_prefix(self) -> None:
        app = self._make_app()
        result = app._notes_label_for("/SP mic:Dave")
        assert "mic: Dave" in result


# ---------------------------------------------------------------------------
# Bare /t and /c marker-flag tests (Task 3)
# ---------------------------------------------------------------------------


async def test_bare_t_emits_zero_content_task_event(tmp_path: Path) -> None:
    """Bare /t (no args) must emit a zero-content TASK note event to the session."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/t"

        app._submit_note()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    note_events = [e for e in events if e.get("type") == "note"]
    assert len(note_events) == 1
    ev = note_events[0]
    assert ev["tag"] == "TASK"
    assert ev["text"] == ""


async def test_bare_task_emits_zero_content_task_event(tmp_path: Path) -> None:
    """Bare /task (no args) must emit a zero-content TASK note event."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/task"

        app._submit_note()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    note_events = [e for e in events if e.get("type") == "note"]
    assert len(note_events) == 1
    assert note_events[0]["tag"] == "TASK"
    assert note_events[0]["text"] == ""


async def test_bare_c_emits_zero_content_context_event(tmp_path: Path) -> None:
    """Bare /c (no args) must emit a zero-content CONTEXT note event."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/c"

        app._submit_note()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    note_events = [e for e in events if e.get("type") == "note"]
    assert len(note_events) == 1
    assert note_events[0]["tag"] == "CONTEXT"
    assert note_events[0]["text"] == ""


async def test_bare_t_shows_flag_confirmation_in_overlay() -> None:
    """Bare /t must show the ⚑ [TASK] flagged confirmation in the overlay."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/t"

        app._overlay_lines.clear()
        app._submit_note()
        await pilot.pause()

        overlay_text = " ".join(str(line) for line in app._overlay_lines)
        assert "TASK" in overlay_text
        assert "moment flagged" in overlay_text or "⚑" in overlay_text


async def test_t_with_text_unchanged(tmp_path: Path) -> None:
    """/t <text> must still write a TASK note with the provided text."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/t follow up on budget"

        app._submit_note()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    note_events = [e for e in events if e.get("type") == "note"]
    assert len(note_events) == 1
    assert note_events[0]["tag"] == "TASK"
    assert note_events[0]["text"] == "follow up on budget"


async def test_bare_t_increments_task_count() -> None:
    """Bare /t must increment the TASK note counter."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/t"

        app._submit_note()
        await pilot.pause()

        assert app._note_counts.get("TASK", 0) == 1

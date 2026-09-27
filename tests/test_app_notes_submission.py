"""
Phase 5 note submission: overlay write, input clearing, tag prefix, word count, idle
state, session write, enter key.
"""

from __future__ import annotations

from pathlib import Path

from textual.widgets import Input

from scarecrow.app import ScarecrowApp
from tests.helpers import _app, _read_jsonl

# ---------------------------------------------------------------------------
# Phase 5: Note submission logic
# ---------------------------------------------------------------------------


async def test_note_submission_writes_to_overlay() -> None:
    """_submit_note must write the note text to the overlay (_overlay_lines)."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "test note text"

        # Clear overlay so we can measure deltas
        app._overlay_lines.clear()

        app._submit_note()
        await pilot.pause()

        overlay_text = " ".join(str(line) for line in app._overlay_lines)
        assert "test note text" in overlay_text


async def test_note_submission_clears_input() -> None:
    """_submit_note must clear the Input widget value after submission."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "clear me"

        app._submit_note()
        await pilot.pause()

        assert input_widget.value == ""


async def test_note_submission_includes_tag_prefix() -> None:
    """_submit_note must include the tag in the overlay output."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/task follow up on this"

        app._overlay_lines.clear()

        app._submit_note()
        await pilot.pause()

        overlay_text = " ".join(str(line) for line in app._overlay_lines)
        assert "TASK" in overlay_text


async def test_note_submission_increments_word_count() -> None:
    """_submit_note must increment _word_count by the number of words in the note."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._word_count = 0
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "hello world"

        app._submit_note()
        await pilot.pause()

        assert app._word_count == 2


async def test_empty_note_submission_is_noop() -> None:
    """_submit_note with empty or whitespace input must not write to overlay."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause(delay=0.2)

        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "   "

        initial_overlay_count = len(app._overlay_lines)
        initial_word_count = app._word_count

        app._submit_note()
        await pilot.pause()

        assert len(app._overlay_lines) == initial_overlay_count
        assert app._word_count == initial_word_count


async def test_note_submission_when_idle() -> None:
    """_submit_note without a session must still write to overlay (UI-only)."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=None)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "no session note"

        app._overlay_lines.clear()

        app._submit_note()
        await pilot.pause()

        overlay_text = " ".join(str(line) for line in app._overlay_lines)
        assert "no session note" in overlay_text


async def test_note_submission_writes_to_session(tmp_path: Path) -> None:
    """_submit_note must write the note line to the transcript file via session."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/task save this note"

        app._submit_note()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    note_events = [e for e in events if e.get("type") == "note"]
    assert any(
        e.get("tag") == "TASK" and "save this note" in e.get("text", "")
        for e in note_events
    )


async def test_enter_submits_note() -> None:
    """Pressing Enter in the note Input must submit the note to overlay."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        input_widget = app.query_one("#note-input", Input)
        await pilot.click("#note-input")
        await pilot.pause()

        input_widget.value = "enter key note"

        app._overlay_lines.clear()

        await pilot.press("enter")
        await pilot.pause()

        overlay_text = " ".join(str(line) for line in app._overlay_lines)
        assert "enter key note" in overlay_text

"""
Note/task counters and their on-screen display, including event timestamp and elapsed
time.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

from textual.widgets import Input

from scarecrow.app import AppState, ScarecrowApp
from tests.helpers import _app, _mock_recorder

# ---------------------------------------------------------------------------
# Note count tracking
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_note_counts_increment(mock_session_cls, mock_recorder_cls) -> None:
    """_note_counts must track counts per type after each submission."""
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session_cls.return_value = MagicMock()

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        input_widget = app.query_one("#note-input", Input)

        # Submit a plain note
        input_widget.value = "plain note here"
        app._submit_note()
        await pilot.pause()

        # Submit a /task note
        input_widget.value = "/task follow up on this"
        app._submit_note()
        await pilot.pause()

        assert app._note_counts["NOTE"] == 1
        assert app._note_counts["TASK"] == 1


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_note_display_shows_task_and_note_counts(
    mock_session_cls, mock_recorder_cls
) -> None:
    """_note_counts must track Tasks and Notes counts after submissions."""
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session_cls.return_value = MagicMock()

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        input_widget = app.query_one("#note-input", Input)

        # Add a task note
        input_widget.value = "/task follow up"
        app._submit_note()
        await pilot.pause()

        # Add a plain note
        input_widget.value = "plain note"
        app._submit_note()
        await pilot.pause()

        assert app._note_counts["TASK"] == 1
        assert app._note_counts["NOTE"] == 1


async def test_note_event_has_timestamp_and_elapsed(tmp_path: Path) -> None:
    """note events must include both an ISO 8601 timestamp field and elapsed."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(session=real_session)
        app._elapsed = 55
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "note with timestamp"

        app._submit_note()
        await pilot.pause()

    events = [
        json.loads(line)
        for line in real_session.transcript_path.read_text().splitlines()
    ]
    note_events = [e for e in events if e.get("type") == "note"]
    assert note_events, "Expected at least one note event"
    ev = note_events[0]
    assert "elapsed" in ev, "note event must have 'elapsed' field"
    assert "timestamp" in ev, "note event must have 'timestamp' field"
    pattern = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$"
    assert re.match(pattern, ev["timestamp"]), (
        f"note timestamp {ev['timestamp']!r} does not match ISO 8601"
    )

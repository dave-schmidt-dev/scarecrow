"""JSONL schema contract tests for Scarecrow transcript format.

Verifies that every event type emitted by the app conforms to the documented
JSONL schema, with all required fields present and correctly typed.

NOTE: These tests assume the standardized schema where all events have both
``timestamp`` (ISO 8601) and ``elapsed`` (int seconds).  The session_start
and session_end events are exempt from the ``elapsed`` requirement because
they record wall-clock instants rather than recording-relative positions.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

# ---------------------------------------------------------------------------
# Schema definition
# ---------------------------------------------------------------------------

REQUIRED_FIELDS: dict[str, set[str]] = {
    "session_start": {
        "type",
        "schema_version",
        "timestamp",
        "session_dir",
    },
    "session_end": {"type", "timestamp"},
    "transcript": {"type", "elapsed", "timestamp", "text"},
    "divider": {"type", "elapsed", "timestamp"},
    "pause": {"type", "elapsed", "timestamp"},
    "resume": {"type", "elapsed", "timestamp"},
    "note": {"type", "tag", "elapsed", "timestamp", "text"},
    "warning": {"type", "elapsed", "timestamp", "text"},
    "recording_start": {"type", "elapsed", "timestamp"},
    "session_metrics": {"type", "elapsed", "timestamp", "word_count"},
    "session_renamed": {"type", "timestamp", "name", "slug", "session_dir"},
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _read_jsonl(path: Path) -> list[dict]:
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(line) for line in lines]


def _validate_event(event: dict) -> list[str]:
    """Return a list of schema violations for an event dict."""
    violations: list[str] = []
    etype = event.get("type")
    if etype is None:
        return ["missing 'type' field"]
    if etype not in REQUIRED_FIELDS:
        return [f"unknown event type: {etype!r}"]
    required = REQUIRED_FIELDS[etype]
    missing = required - set(event.keys())
    if missing:
        violations.append(f"{etype}: missing fields {sorted(missing)}")
    return violations


# ---------------------------------------------------------------------------
# 1. session_start
# ---------------------------------------------------------------------------


def test_session_start_schema(tmp_path: Path) -> None:
    """session_start event must have all required fields."""
    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)
    session.finalize()

    events = _read_jsonl(session.transcript_path)
    starts = [e for e in events if e["type"] == "session_start"]
    assert len(starts) == 1
    violations = _validate_event(starts[0])
    assert violations == [], f"Schema violations: {violations}"
    # timestamp must be ISO 8601 (contains 'T')
    assert "T" in starts[0]["timestamp"]
    assert isinstance(starts[0]["schema_version"], int)


# ---------------------------------------------------------------------------
# 2. session_end
# ---------------------------------------------------------------------------


def test_session_end_schema(tmp_path: Path) -> None:
    """session_end event must have all required fields."""
    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)
    session.write_end_header()
    session.finalize()

    events = _read_jsonl(session.transcript_path)
    ends = [e for e in events if e["type"] == "session_end"]
    assert len(ends) == 1
    violations = _validate_event(ends[0])
    assert violations == [], f"Schema violations: {violations}"
    # timestamp must be ISO 8601
    assert "T" in ends[0]["timestamp"]


# ---------------------------------------------------------------------------
# 3. transcript
# ---------------------------------------------------------------------------


async def test_transcript_event_schema(tmp_path: Path) -> None:
    """transcript event emitted by _record_transcript must have all required fields."""
    from scarecrow.app import ScarecrowApp
    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)
    app = ScarecrowApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        app._runtime_capture.update_resources(session=session)
        app._elapsed = 42
        app._record_transcript("hello world", batch_elapsed=42, include_ui=False)
    session.finalize()

    events = _read_jsonl(session.transcript_path)
    transcripts = [e for e in events if e["type"] == "transcript"]
    assert len(transcripts) >= 1
    violations = _validate_event(transcripts[0])
    assert violations == [], f"Schema violations: {violations}"
    assert transcripts[0]["text"] == "hello world"
    assert transcripts[0]["elapsed"] == 42


# ---------------------------------------------------------------------------
# 4. note
# ---------------------------------------------------------------------------


async def test_note_event_schema(tmp_path: Path) -> None:
    """note event emitted by _submit_note must have all required fields."""
    from textual.widgets import Input

    from scarecrow.app import ScarecrowApp
    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)
    app = ScarecrowApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        app._runtime_capture.update_resources(session=session)
        input_widget = app.query_one("#note-input", Input)
        input_widget.value = "/task do something"
        app._submit_note()
    session.finalize()

    events = _read_jsonl(session.transcript_path)
    notes = [e for e in events if e["type"] == "note"]
    assert len(notes) == 1
    violations = _validate_event(notes[0])
    assert violations == [], f"Schema violations: {violations}"
    assert notes[0]["tag"] == "TASK"
    assert notes[0]["text"] == "do something"


# ---------------------------------------------------------------------------
# 5. warning
# ---------------------------------------------------------------------------


async def test_warning_event_schema(tmp_path: Path) -> None:
    """warning event emitted by _warn_transcript must have all required fields."""
    from scarecrow.app import ScarecrowApp
    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)
    app = ScarecrowApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        app._runtime_capture.update_resources(session=session)
        app._warn_transcript("Audio overflow detected")
    session.finalize()

    events = _read_jsonl(session.transcript_path)
    warnings = [e for e in events if e["type"] == "warning"]
    assert len(warnings) == 1
    violations = _validate_event(warnings[0])
    assert violations == [], f"Schema violations: {violations}"
    assert warnings[0]["text"] == "Audio overflow detected"


# ---------------------------------------------------------------------------
# 6. pause
# ---------------------------------------------------------------------------


async def test_pause_event_schema(tmp_path: Path) -> None:
    """pause event emitted by action_pause must have all required fields."""
    from scarecrow.app import AppState, ScarecrowApp
    from scarecrow.runtime_protocol import CommandName, RuntimeCommand
    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)
    mock_rec = MagicMock()
    # A1.3: pause_drain's Stage 2 force-flush now drains mic via
    # drain_buffer_with_energies() — a bare MagicMock auto-attribute
    # returns a truthy, non-unpackable Mock and crashes the gate's caller,
    # so give it an explicit "no buffered audio" default (mirrors
    # tests/helpers.py's _mock_recorder()).
    mock_rec.drain_buffer_with_energies.return_value = None

    app = ScarecrowApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        app._runtime_capture.update_resources(session=session)
        app._runtime_capture.update_resources(mic=mock_rec)
        app._elapsed = 75

        def start_for_schema(_payload: object) -> None:
            app.state = AppState.RECORDING

        app._runtime_capture._operation_callbacks["start"] = start_for_schema
        assert app._runtime_owner.dispatch(
            RuntimeCommand(CommandName.START), inline=True
        ).ok
        app.action_pause()
    session.finalize()

    events = _read_jsonl(session.transcript_path)
    pauses = [e for e in events if e["type"] == "pause"]
    assert len(pauses) == 1
    violations = _validate_event(pauses[0])
    assert violations == [], f"Schema violations: {violations}"
    assert pauses[0]["elapsed"] == 75


# ---------------------------------------------------------------------------
# 7. resume
# ---------------------------------------------------------------------------


async def test_resume_event_schema(tmp_path: Path) -> None:
    """resume event (PAUSED->RECORDING toggle) must have all required fields."""
    from scarecrow.app import AppState, ScarecrowApp
    from scarecrow.runtime_protocol import CommandName, RuntimeCommand
    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)
    mock_rec = MagicMock()
    # A1.3: see test_pause_event_schema above — defensive default in case
    # this toggle path ever reaches pause_drain's mic Stage 2.
    mock_rec.drain_buffer_with_energies.return_value = None

    app = ScarecrowApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        app._runtime_capture.update_resources(session=session)
        app._runtime_capture.update_resources(mic=mock_rec)
        app._elapsed = 80

        def start_for_schema(_payload: object) -> None:
            app.state = AppState.RECORDING

        app._runtime_capture._operation_callbacks["start"] = start_for_schema
        assert app._runtime_owner.dispatch(
            RuntimeCommand(CommandName.START), inline=True
        ).ok
        app.action_pause()  # RECORDING → PAUSED
        app.action_pause()  # PAUSED → RECORDING, emits resume event
    session.finalize()

    events = _read_jsonl(session.transcript_path)
    resumes = [e for e in events if e["type"] == "resume"]
    assert len(resumes) == 1
    violations = _validate_event(resumes[0])
    assert violations == [], f"Schema violations: {violations}"
    assert resumes[0]["elapsed"] == 80


# ---------------------------------------------------------------------------
# 8. Full-session round-trip: all event types pass schema validation
# ---------------------------------------------------------------------------


def test_recording_start_schema(tmp_path: Path) -> None:
    """recording_start event must have required fields."""
    # This event is written by the app, not Session directly.
    # Test via direct append_event to validate schema.
    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)
    session.append_event(
        {
            "type": "recording_start",
            "elapsed": 0,
            "timestamp": "2026-03-28T14:00:00",
        }
    )
    session.finalize()
    events = _read_jsonl(session.transcript_path)
    starts = [e for e in events if e["type"] == "recording_start"]
    assert len(starts) == 1
    violations = _validate_event(starts[0])
    assert violations == [], f"Schema violations: {violations}"


def test_session_metrics_schema(tmp_path: Path) -> None:
    """session_metrics event must have required fields."""
    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)
    session.append_event(
        {
            "type": "session_metrics",
            "elapsed": 300,
            "timestamp": "2026-03-28T14:05:00",
            "word_count": 42,
        }
    )
    session.finalize()
    events = _read_jsonl(session.transcript_path)
    metrics = [e for e in events if e["type"] == "session_metrics"]
    assert len(metrics) == 1
    violations = _validate_event(metrics[0])
    assert violations == [], f"Schema violations: {violations}"
    assert metrics[0]["word_count"] == 42


# ---------------------------------------------------------------------------
# 9. transcript with optional "source" field
# ---------------------------------------------------------------------------


def test_transcript_source_field_is_optional(tmp_path: Path) -> None:
    """transcript events may carry an optional 'source' field ('mic' or 'sys')."""
    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)

    # Without source — must be valid
    session.append_event(
        {
            "type": "transcript",
            "elapsed": 10,
            "timestamp": "2026-03-31T10:00:10",
            "text": "hello",
        }
    )
    # With source="mic" — must be valid
    session.append_event(
        {
            "type": "transcript",
            "elapsed": 20,
            "timestamp": "2026-03-31T10:00:20",
            "text": "from microphone",
            "source": "mic",
        }
    )
    # With source="sys" — must be valid
    session.append_event(
        {
            "type": "transcript",
            "elapsed": 30,
            "timestamp": "2026-03-31T10:00:30",
            "text": "from system audio",
            "source": "sys",
        }
    )
    session.finalize()

    events = _read_jsonl(session.transcript_path)
    transcripts = [e for e in events if e["type"] == "transcript"]
    assert len(transcripts) == 3

    for event in transcripts:
        violations = _validate_event(event)
        assert violations == [], f"Schema violations: {violations}"

    # Verify source values are preserved
    assert "source" not in transcripts[0]
    assert transcripts[1]["source"] == "mic"
    assert transcripts[2]["source"] == "sys"


def test_all_events_pass_schema_validation(tmp_path: Path) -> None:
    """Every event in a JSONL file written directly must pass schema validation."""
    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)
    session.append_event(
        {
            "type": "transcript",
            "elapsed": 0,
            "timestamp": "2026-03-28T14:00:00",
            "text": "hello",
        }
    )
    session.append_event(
        {"type": "divider", "elapsed": 60, "timestamp": "2026-03-28T14:01:00"}
    )
    session.append_event(
        {
            "type": "note",
            "tag": "TASK",
            "elapsed": 65,
            "timestamp": "2026-03-28T14:01:05",
            "text": "do it",
        }
    )
    session.append_event(
        {
            "type": "warning",
            "elapsed": 70,
            "timestamp": "2026-03-28T14:01:10",
            "text": "overflow",
        }
    )
    session.append_event(
        {"type": "pause", "elapsed": 80, "timestamp": "2026-03-28T14:01:20"}
    )
    session.append_event(
        {"type": "resume", "elapsed": 90, "timestamp": "2026-03-28T14:01:30"}
    )
    session.write_end_header()
    session.finalize()

    events = _read_jsonl(session.transcript_path)
    all_violations: list[str] = []
    for i, event in enumerate(events):
        violations = _validate_event(event)
        if violations:
            all_violations.append(f"Event {i} ({event.get('type', '?')}): {violations}")
    assert all_violations == [], "Schema violations:\n" + "\n".join(all_violations)

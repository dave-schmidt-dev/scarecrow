"""Canonical note timing; two TUI widget-counter cases retired as presentation."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import patch

from scarecrow.native_runtime import CommandName, RuntimeCommand, RuntimeState
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import native_pipeline


async def test_note_event_has_timestamp_and_elapsed(tmp_path: Path) -> None:
    """Actual note commands preserve timestamp, active elapsed and wall anchor."""
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        assert owner._runtime.state is RuntimeState.RECORDING
        owner._started_at -= 55
        anchor = owner._session_started_at
        command = RuntimeCommand(
            CommandName.NOTE, "timed-note", {"text": "note with timestamp"}
        )
        response = owner._runtime.dispatch(command)
        assert response.ok
        events = _read_jsonl(owner.session.transcript_path)
        note_events = [e for e in events if e.get("type") == "note"]
        assert note_events, "Expected at least one note event"
        ev = note_events[0]
        assert "elapsed" in ev, "note event must have elapsed"
        assert "timestamp" in ev, "note event must have timestamp"
        pattern = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$"
        assert re.match(pattern, ev["timestamp"]), (
            f"note timestamp {ev['timestamp']!r} does not match ISO 8601"
        )
        assert ev["elapsed"] == 55 and ev["source"] == "native"
        assert ev["tag"] == "NOTE" and ev["text"] == "note with timestamp"
        paused = owner._runtime.dispatch(RuntimeCommand(CommandName.PAUSE, "pause"))
        assert paused.ok
        elapsed = owner.elapsed
        # Advance only the external monotonic clock while the actual source
        # is paused; canonical active elapsed and the wall anchor stay frozen.
        with patch(
            "scarecrow.capture_executor.core.time.monotonic",
            return_value=owner._started_at + 355,
        ):
            assert owner.elapsed == elapsed
            assert owner._runtime.dispatch(
                RuntimeCommand(CommandName.NOTE, "paused-note", {"text": "paused note"})
            ).ok
        paused_note = [
            e
            for e in _read_jsonl(owner.session.transcript_path)
            if e.get("type") == "note"
        ][-1]
        assert paused_note["elapsed"] == elapsed == ev["elapsed"]
        assert owner._session_started_at == anchor
        assert owner._runtime.dispatch(RuntimeCommand(CommandName.RESUME, "resume")).ok
        assert owner._session_started_at == anchor and owner.elapsed == elapsed

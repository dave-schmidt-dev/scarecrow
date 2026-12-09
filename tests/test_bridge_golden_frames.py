"""Cross-language fixture for event, meter, and response sequencing."""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow.runtime_protocol import (
    EventName,
    RuntimeEvent,
    RuntimeResponse,
    RuntimeState,
)


def test_state_frames_share_the_runtime_event_sequence_counter() -> None:
    fixture_path = (
        Path(__file__).parent / "fixtures" / "bridge_state" / "state_frames.json"
    )
    event = RuntimeEvent(
        sequence=1,
        name=EventName.STATE,
        state=RuntimeState.PROCESSING,
        timestamp=1.0,
        payload={"state": RuntimeState.PROCESSING.value},
    ).to_message()
    meter = RuntimeEvent(
        sequence=2,
        name=EventName.METER,
        state=RuntimeState.PROCESSING,
        timestamp=1.1,
        payload={"mic": 0.25, "system": 0.5},
    ).to_message()
    response = RuntimeResponse(
        request_id="golden",
        ok=True,
        state=RuntimeState.PROCESSING,
        state_sequence=2,
        payload={},
        command="status",
    ).to_message()
    expected = {"frames": [event, meter, response]}

    fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
    assert fixture == expected
    assert event["sequence"] < meter["sequence"] == response["state_sequence"]

"""Shared NAME-projection cases, consumed by ScarecrowMacTypedRecordingNameTests.

The same fixture drives `scarecrow/annotations.py` on the host and the Swift
reader that renames interrupted recordings from `transcript.jsonl`, so the two
projections cannot drift apart.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scarecrow.annotations import project_annotations

FIXTURE = Path(__file__).parent / "fixtures" / "name_projection_cases.json"


def effective_name(events: list[dict[str, Any]]) -> str | None:
    """The last active NAME note's text, as the Mac reader projects it."""
    names = [
        event["text"].strip()
        for event in project_annotations(events)
        if event.get("type") == "note" and event.get("tag") == "NAME"
    ]
    return next((name for name in reversed(names) if name), None)


@pytest.mark.parametrize(
    "case",
    json.loads(FIXTURE.read_text(encoding="utf-8")),
    ids=lambda case: case["name"],
)
def test_name_projection_fixture_cases(case: dict[str, Any]) -> None:
    """Every shared history projects to the same effective Name on both sides."""
    assert effective_name(case["events"]) == case["expected_name"]

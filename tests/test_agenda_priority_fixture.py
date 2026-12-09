"""Shared fixture cases for agenda uncovered-priority behavior."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scarecrow.agenda import uncovered_priority

FIXTURE = Path(__file__).parent / "fixtures" / "agenda_uncovered_priority_cases.json"


@pytest.mark.parametrize(
    "case",
    json.loads(FIXTURE.read_text(encoding="utf-8")),
    ids=lambda case: case["name"],
)
def test_uncovered_priority_fixture_cases(case: dict[str, Any]) -> None:
    assert uncovered_priority(case["document"], case["states"]) == case["expected"]

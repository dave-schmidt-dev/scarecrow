"""Live invariant coverage checks for the construction seam."""

from __future__ import annotations

from pathlib import Path


def test_inv3_and_inv4_cover_factory_construction() -> None:
    invariants = Path("INVARIANTS.md").read_text(encoding="utf-8")
    assert "scarecrow/capture_factories.py" in invariants

    for invariant in ("INV-3", "INV-4"):
        start = invariants.index(f"### {invariant}")
        next_heading = invariants.find("\n### ", start + 1)
        section = (
            invariants[start:] if next_heading < 0 else invariants[start:next_heading]
        )
        assert "scarecrow/capture_factories.py" in section

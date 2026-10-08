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


def test_inv9_covers_actual_native_ownership_and_system_writer_mixins() -> None:
    invariants = Path("INVARIANTS.md").read_text(encoding="utf-8")
    start = invariants.index("### INV-9")
    end = invariants.index("\n### ", start + 1)
    section = invariants[start:end]
    for path in (
        "scarecrow/capture_executor/**",
        "scarecrow/capture_resources.py",
        "scarecrow/capture_lifecycle.py",
        "scarecrow/system_audio_ingestion.py",
        "scarecrow/system_audio_terminal.py",
        "scarecrow/system_audio_writer.py",
        "scarecrow/system_routing_boundary.py",
    ):
        assert path in section
    assert "tests/test_inv9_single_tap.py" in section
    assert "unconditional" in section and "native" in section

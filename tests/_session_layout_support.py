"""Shared fixtures for the flat-versus-hidden session layout tests."""

from __future__ import annotations

import json
import os
from pathlib import Path

from scarecrow.session_layout import STATE_DIR_NAME, StateFile, create_state_dir

LAYOUTS = ("flat", "hidden")

DEAD_PID = 2_000_000_000


def make_recording(root: Path, layout: str, name: str = "recording") -> Path:
    """Create a recording directory in the requested layout.

    A hidden recording gets its state directory through the production
    ``create_state_dir``; nothing else is written.
    """
    recording = root / name
    recording.mkdir(parents=True)
    if layout == "hidden":
        create_state_dir(recording)
    return recording


def write_transcript(recording: Path, events: list[dict] | None = None) -> Path:
    """Write a closed transcript (a start header plus the given events)."""
    rows = [{"type": "session_start", "timestamp": "2026-07-01T10:00:00"}]
    rows += events or []
    rows.append({"type": "session_end"})
    path = recording / "transcript.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def write_dead_marker(recording: Path, **fields: object) -> bytes:
    """Write a local-capture ``.active`` marker whose owner is dead."""
    marker = {"pid": DEAD_PID, "start": "2026-07-01T10:00:00", **fields}
    marker.setdefault("owner", "local-capture")
    raw = json.dumps(marker, sort_keys=True).encode()
    (recording / ".active").write_bytes(raw)
    return raw


def state_leaf_names(recording: Path, layout: str) -> list[str]:
    """Sorted names a layout keeps its state under (the state dir, or the root)."""
    holder = recording / STATE_DIR_NAME if layout == "hidden" else recording
    return sorted(entry.name for entry in holder.iterdir())


def assert_state_at(recording: Path, layout: str, *items: StateFile) -> None:
    """Assert each state file exists where the layout puts it and nowhere else."""
    for item in items:
        name = item.relative_names()[0]
        in_root = os.path.lexists(recording / name)
        in_state = os.path.lexists(recording / STATE_DIR_NAME / name)
        assert in_state if layout == "hidden" else in_root, (layout, name)
        assert not in_root if layout == "hidden" else not in_state, (layout, name)


def run_in_both(scenario, tmp_path: Path) -> dict:
    """Run a scenario in each layout, require equal observations, return them.

    ``scenario(root, layout)`` builds its own recording under ``root`` and
    returns a JSON-like dict of everything an observer could see.
    """
    seen = {layout: scenario(tmp_path / layout, layout) for layout in LAYOUTS}
    differing = {
        key: (seen["flat"].get(key), seen["hidden"].get(key))
        for key in seen["flat"].keys() | seen["hidden"].keys()
        if seen["flat"].get(key) != seen["hidden"].get(key)
    }
    assert not differing, f"flat vs hidden: {differing}"
    return seen["hidden"]

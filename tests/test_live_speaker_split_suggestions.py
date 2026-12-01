"""Saved voice names on split parts of a live transcript line."""

from __future__ import annotations

import json

import pytest

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.live_speaker_open_set import _Cluster
from tests.test_live_speaker_library_suggestions import (
    JOURNAL,
    _binding,
    _detector,
    _library,
    _library_loader,
    _vector,
)
from tests.test_native_runtime_live_speakers import _setup_live_session


def test_saved_name_can_be_assigned_to_a_split_part(tmp_path):
    """A split part is not a transcript entry; its line's source must satisfy the
    binding instead of failing as "This turn's source changed"."""
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=3)
    centroid = _vector(1)
    split = {"op": "split", "op_id": "split-1", "ts": 1.0, "entry_id": "line_1"}
    with (session_dir / JOURNAL).open("a", encoding="utf-8") as journal:
        journal.write(json.dumps({**split, "at_words": [2]}) + "\n")
    library_path = tmp_path / "known_speakers.json"
    _library(library_path, {"Ada": centroid})
    detector, state = _detector(session_dir, "sys", None, _library_loader(library_path))
    state.entry_sources["line_1~2"] = "sys"
    state.entry_clusters["line_1~2"] = _Cluster(centroid, anchor_entry_id="line_1~2")
    coordinator.live_speaker_detector = detector
    try:
        reply = coordinator.handle_live_speaker_op(
            {"op": "suggestions", "entry_id": "line_1~2", "source": "sys"}
        )
        binding = _binding(reply)
        coordinator.handle_live_speaker_op(
            {"op": "validate_suggestion_binding", **binding}
        )
        assigned = coordinator.handle_live_speaker_op(
            {"op": "assign_saved_name", **binding, "name": "Ada", "create_new": True}
        )
        state.entry_sources["line_1~2"] = "mic"
        with pytest.raises(RuntimeCommandError):
            coordinator.handle_live_speaker_op(
                {"op": "validate_suggestion_binding", **binding}
            )
    finally:
        coordinator.shutdown()

    speaker_id = assigned["assignments"]["line_1~2"]
    names = {speaker["id"]: speaker["name"] for speaker in assigned["speakers"]}
    assert names[speaker_id] == "Ada"

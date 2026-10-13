"""Tests for live speaker label journal, pure fold, and snapshot generation."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from scarecrow.live_speaker_labels import (
    LiveSpeakerState,
    append_op,
    fold,
    next_speaker_id,
    read_ops,
    snapshot,
    speaker_entries,
    validate_op,
)


def test_fixture_ops_validate() -> None:
    fixture_path = Path("tests/fixtures/live_speaker_ops.json")
    assert fixture_path.exists()
    ops = json.loads(fixture_path.read_text(encoding="utf-8"))
    assert len(ops) == 6
    for op in ops:
        validated = validate_op(op)
        assert validated["op"] == op["op"]


def test_mac_embedded_fixture_matches_json() -> None:
    """The Mac test embeds this fixture to avoid a TCC prompt; keep them identical."""
    swift = Path(
        "native/ScarecrowMacTests/ScarecrowSpeakerPopoverTests.swift"
    ).read_text(encoding="utf-8")
    match = re.search(r'liveSpeakerOpsFixture = #"(.*?)"#', swift)
    assert match is not None
    fixture = json.loads(
        Path("tests/fixtures/live_speaker_ops.json").read_text(encoding="utf-8")
    )
    assert json.loads(match.group(1)) == fixture


def test_validation_rejects_malformed_and_cluster_labels() -> None:
    with pytest.raises(ValueError):
        validate_op(
            {
                "op": "detect",
                "speaker_id": "SPEAKER_00",
                "entry_id": "e1",
                "confidence": 0.5,
            }
        )
    with pytest.raises(ValueError):
        validate_op({"op": "label", "speaker_id": "ls:1", "name": "x" * 81})
    with pytest.raises(ValueError):
        validate_op(
            {"op": "merge", "from_speaker_id": "ls:1", "into_speaker_id": "ls:1"}
        )
    with pytest.raises(ValueError):
        validate_op({"op": "unknown"})


def test_journal_append_read_and_skipped_corrupt_line(tmp_path: Path) -> None:
    op = {"op": "label", "speaker_id": "ls:mic", "name": "Alice"}
    written = append_op(tmp_path, op, entries=[("line_0", "mic")])
    assert written["op_id"]
    assert written["ts"]

    # Append a corrupt / truncated line directly
    with open(tmp_path / "speaker_ops.jsonl", "a", encoding="utf-8") as handle:
        handle.write('{"op":"detect", "truncated"\n')

    ops, skipped = read_ops(tmp_path)
    assert len(ops) == 1
    assert ops[0]["name"] == "Alice"
    assert skipped == 1


def test_source_defaults_are_named_for_their_source() -> None:
    entries = [("line_0", "mic"), ("line_1", "sys")]
    state = fold([], entries)
    assert state.assignments["line_0"] == "ls:mic"
    assert state.assignments["line_1"] == "ls:sys"
    assert state.speakers["ls:mic"]["name"] == "Mic speaker"
    assert state.speakers["ls:sys"]["name"] == "System speaker"
    assert state.speakers["ls:mic"]["color_index"] == 0
    assert state.speakers["ls:sys"]["color_index"] == 1
    assert not state.speakers["ls:mic"]["human"]
    assert not state.speakers["ls:sys"]["human"]


def test_unknown_overflow_is_not_a_roster_identity_but_pending_voice_is_numbered():
    entries = [("unknown", "mic"), ("pending", "mic")]
    ops = [
        {
            "op": "detect",
            "op_id": "u",
            "entry_id": "unknown",
            "speaker_id": "ls:unknown:entry-one",
            "confidence": 0.0,
        },
        {
            "op": "detect",
            "op_id": "p",
            "entry_id": "pending",
            "speaker_id": "ls:1",
            "confidence": 0.5,
            "provisional": True,
        },
    ]
    state = fold(ops, entries)
    assert state.assignments["unknown"] == "ls:unknown:entry-one"
    assert "ls:unknown:entry-one" not in state.speakers
    assert state.speakers["ls:1"] == {
        "name": "Speaker 1",
        "human": False,
        "color_index": 0,
        "default": True,
        "provisional": True,
    }


def test_renaming_a_default_speaker_keeps_its_turns() -> None:
    entries = [("line_0", "mic"), ("line_1", "mic")]
    ops = [{"op": "label", "op_id": "1", "speaker_id": "ls:mic", "name": "Alice"}]
    state = fold(ops, entries)
    assert state.assignments == {"line_0": "ls:mic", "line_1": "ls:mic"}
    assert state.speakers["ls:mic"]["name"] == "Alice"
    assert state.speakers["ls:mic"]["human"] is True


def test_earlier_detection_survives_a_later_label_of_that_speaker() -> None:
    entries = [("line_0", "mic")]
    ops = [
        {
            "op": "detect",
            "op_id": "1",
            "entry_id": "line_0",
            "speaker_id": "ls:9",
            "confidence": 0.8,
        },
        {"op": "label", "op_id": "2", "speaker_id": "ls:9", "name": "Alice"},
    ]
    state = fold(ops, entries)
    assert state.assignments["line_0"] == "ls:9"
    assert state.speakers["ls:9"]["name"] == "Alice"


def test_turn_scope_changes_only_that_turn() -> None:
    entries = [("line_0", "mic"), ("line_1", "mic"), ("line_2", "mic")]
    ops = [
        {
            "op": "assign",
            "op_id": "1",
            "entry_id": "line_0",
            "speaker_id": "ls:2",
            "scope": "turn",
        }
    ]
    state = fold(ops, entries)
    assert state.assignments["line_0"] == "ls:2"
    assert state.assignments["line_1"] == "ls:mic"
    assert state.assignments["line_2"] == "ls:mic"


def test_following_scope_is_sticky_but_a_later_detection_may_change_a_follower() -> (
    None
):
    entries = [("line_0", "mic"), ("line_1", "mic"), ("line_2", "mic")]
    ops = [
        {
            "op": "assign",
            "op_id": "1",
            "entry_id": "line_0",
            "speaker_id": "ls:2",
            "scope": "following",
        },
        {
            "op": "detect",
            "op_id": "2",
            "entry_id": "line_2",
            "speaker_id": "ls:3",
            "confidence": 0.9,
        },
        {
            "op": "detect",
            "op_id": "3",
            "entry_id": "line_0",
            "speaker_id": "ls:3",
            "confidence": 0.9,
        },
    ]
    state = fold(ops, entries)
    assert state.assignments["line_0"] == "ls:2"  # the clicked turn is pinned
    assert state.assignments["line_1"] == "ls:2"
    assert state.assignments["line_2"] == "ls:3"


def test_assign_scope_following_reassigns_only_later_entries_of_same_old_speaker() -> (
    None
):
    entries = [
        ("line_0", "mic"),
        ("line_1", "sys"),
        ("line_2", "mic"),
        ("line_3", "mic"),
    ]
    ops = [
        {
            "op": "assign",
            "op_id": "1",
            "entry_id": "line_2",
            "speaker_id": "ls:3",
            "scope": "following",
        }
    ]
    state = fold(ops, entries)
    assert state.assignments["line_0"] == "ls:mic"
    assert state.assignments["line_1"] == "ls:sys"
    assert state.assignments["line_2"] == "ls:3"
    assert state.assignments["line_3"] == "ls:3"


def test_later_detect_cannot_override_human_assign_nor_labeled() -> None:
    entries = [("line_0", "mic"), ("line_1", "mic")]
    ops = [
        {
            "op": "assign",
            "op_id": "1",
            "entry_id": "line_0",
            "speaker_id": "ls:2",
            "scope": "turn",
        },
        {
            "op": "label",
            "op_id": "2",
            "speaker_id": "ls:2",
            "name": "Alice",
        },
        {
            "op": "detect",
            "op_id": "3",
            "entry_id": "line_0",
            "speaker_id": "ls:3",
            "confidence": 0.9,
        },
        {
            "op": "detect",
            "op_id": "4",
            "entry_id": "line_1",
            "speaker_id": "ls:4",
            "confidence": 0.9,
        },
    ]
    state = fold(ops, entries)
    assert state.assignments["line_0"] == "ls:2"
    # "This turn" does not pin the next turn, so its detection applies.
    assert state.assignments["line_1"] == "ls:4"
    assert state.speakers["ls:2"]["name"] == "Alice"
    assert state.speakers["ls:2"]["human"] is True


def test_undo_restores_prior_speaker() -> None:
    entries = [("line_0", "mic")]
    ops = [
        {
            "op": "assign",
            "op_id": "op1",
            "entry_id": "line_0",
            "speaker_id": "ls:2",
            "scope": "turn",
        },
        {
            "op": "undo",
            "op_id": "op2",
            "target_op_id": "op1",
        },
    ]
    state = fold(ops, entries)
    assert state.assignments["line_0"] == "ls:mic"


def test_chained_merges_resolve_to_final_target() -> None:
    entries = [("line_0", "mic"), ("line_1", "mic"), ("line_2", "mic")]
    ops = [
        {
            "op": "assign",
            "op_id": "1",
            "entry_id": "line_0",
            "speaker_id": "ls:1",
            "scope": "turn",
        },
        {
            "op": "assign",
            "op_id": "2",
            "entry_id": "line_1",
            "speaker_id": "ls:2",
            "scope": "turn",
        },
        {
            "op": "assign",
            "op_id": "3",
            "entry_id": "line_2",
            "speaker_id": "ls:3",
            "scope": "turn",
        },
        {
            "op": "merge",
            "op_id": "4",
            "from_speaker_id": "ls:1",
            "into_speaker_id": "ls:2",
        },
        {
            "op": "merge",
            "op_id": "5",
            "from_speaker_id": "ls:2",
            "into_speaker_id": "ls:3",
        },
    ]
    state = fold(ops, entries)
    assert state.assignments["line_0"] == "ls:3"
    assert state.assignments["line_1"] == "ls:3"
    assert state.assignments["line_2"] == "ls:3"
    assert state.speakers["ls:3"]["human"] is True


def test_next_speaker_id_allocates_sequential_ids() -> None:
    assert next_speaker_id([]) == "ls:1"
    ops = [
        {"speaker_id": "ls:1"},
        {"into_speaker_id": "ls:3"},
        {"from_speaker_id": "ls:2"},
    ]
    assert next_speaker_id(ops) == "ls:4"


def test_snapshot_truncation_when_over_budget() -> None:
    speakers = {"ls:1": {"name": "Speaker 1", "human": False, "color_index": 0}}
    assignments = {f"line_{i}": "ls:1" for i in range(100)}
    state = LiveSpeakerState(speakers=speakers, assignments=assignments, notices=0)

    snap = snapshot(state, max_bytes=300)
    assert snap.get("truncated") is True
    assert len(snap["assignments"]) < 100
    assert "line_99" in snap["assignments"]


def test_notes_never_spend_a_default_speaker_number(tmp_path):
    """A [NAME] note between lines must not become a hidden default speaker."""
    from scarecrow.recording_document_io import load_source_entries

    events = [
        {"type": "transcript", "text": "a", "source": "sys", "elapsed": 0},
        {
            "type": "note",
            "tag": "NAME",
            "text": "Podcast",
            "annotation_id": "x",
            "source": "mac",
            "elapsed": 13,
        },
        {"type": "transcript", "text": "b", "source": "sys", "elapsed": 20},
    ]
    (tmp_path / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events)
    )
    _, entries = load_source_entries(tmp_path)
    spoken = speaker_entries(entries)
    assert [eid for eid, _ in spoken] == ["line_0", "line_2"]
    ops = [
        {
            "op": "detect",
            "op_id": "1",
            "ts": 1.0,
            "entry_id": "line_2",
            "speaker_id": "ls:1",
            "confidence": 0.9,
        }
    ]
    names = {sid: v["name"] for sid, v in fold(ops, spoken).speakers.items()}
    assert names == {"ls:sys": "System speaker", "ls:1": "Speaker 1"}


def test_numeric_labels_do_not_renumber_or_collide_with_source_defaults():
    ops = [
        {
            "op": "detect",
            "op_id": "a",
            "entry_id": "a",
            "speaker_id": "ls:1",
            "confidence": 1,
        },
        {
            "op": "detect",
            "op_id": "b",
            "entry_id": "b",
            "speaker_id": "ls:7",
            "confidence": 1,
        },
    ]
    entries = [("before", "mic"), ("a", "mic"), ("b", "sys")]
    full = fold(ops, entries)
    removed = fold(ops[1:], [("b", "sys")])
    assert (
        full.speakers["ls:7"]["name"] == removed.speakers["ls:7"]["name"] == "Speaker 7"
    )
    assert full.speakers["ls:mic"]["name"] == "Mic speaker"
    assert full.speakers["ls:1"]["name"] == "Speaker 1"
    assert full.speakers["ls:mic"]["default"] and full.speakers["ls:7"]["default"]

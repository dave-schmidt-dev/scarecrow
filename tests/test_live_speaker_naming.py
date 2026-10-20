"""Live speaker naming regressions (synthetic ops and vectors only).

Detection moves placeholder lines off a named speaker, numbered voices show
their own number, the client can name one line in a single command, and a
named line's voice keeps that name when it stabilizes and is promoted.
"""

from __future__ import annotations

import queue
import re
from contextlib import contextmanager
from pathlib import Path

import numpy as np
import pytest

import scarecrow.live_speaker_labels as labels
import scarecrow.native_runtime.live_speakers as runtime_speakers
from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.live_speaker_detection import LiveSpeakerDetector, _Session
from scarecrow.live_speaker_labels import append_op, fold, read_ops
from scarecrow.live_speaker_roster import roster_op_from_names
from scarecrow.recording_document import DocumentValidationError
from scarecrow.runtime_protocol import RuntimeErrorCode
from tests.test_native_runtime_live_speakers import _setup_live_session


def detect(entry: str, speaker: str, **flags: bool) -> dict[str, object]:
    return {
        "op": "detect",
        "entry_id": entry,
        "speaker_id": speaker,
        "confidence": 0.8,
        **flags,
    }


def label(speaker: str, name: str) -> dict[str, object]:
    return {"op": "label", "speaker_id": speaker, "name": name}


def names(state) -> dict[str, str]:
    return {sid: str(info["name"]) for sid, info in state.speakers.items()}


def test_naming_the_source_default_never_pins_later_detected_lines() -> None:
    """The 19:20 shape: two labels on ``ls:sys`` merged three voices."""
    entries = [(f"line_{i}", "sys") for i in range(1, 6)]
    ops = [
        label("ls:sys", "A"),
        detect("line_1", "ls:unknown:x"),
        detect("line_2", "ls:1", provisional=True),
        detect("line_1", "ls:1", provisional=True),
        label("ls:sys", "B"),
        detect("line_3", "ls:unknown:y"),
        detect("line_4", "ls:1", promotion=True),
        detect("line_5", "ls:unknown:z"),
    ]
    assignments = fold(ops, entries).assignments
    assert "ls:sys" not in assignments.values()
    assert assignments == {
        "line_1": "ls:1",
        "line_2": "ls:1",
        "line_3": "ls:unknown:y",
        "line_4": "ls:1",
        "line_5": "ls:unknown:z",
    }


def test_a_named_voice_does_not_keep_the_lines_of_a_new_voice() -> None:
    entries = [(f"line_{i}", "sys") for i in range(1, 5)]
    ops = [
        detect("line_1", "ls:1"),
        label("ls:1", "A"),
        detect("line_2", "ls:2"),
        detect("line_3", "ls:1"),
        detect("line_4", "ls:2"),
    ]
    state = fold(ops, entries)
    assert state.assignments == {
        "line_1": "ls:1",
        "line_2": "ls:2",
        "line_3": "ls:1",
        "line_4": "ls:2",
    }
    assert state.speakers["ls:1"]["name"] == "A"


def test_a_line_detected_before_its_speaker_was_named_keeps_that_speaker() -> None:
    entries = [("line_1", "mic"), ("line_2", "mic")]
    ops = [
        detect("line_1", "ls:1"),
        label("ls:1", "A"),
        detect("line_1", "ls:2"),
        detect("line_2", "ls:2"),
    ]
    state = fold(ops, entries)
    assert state.assignments["line_1"] == "ls:1"  # evidence, then a human name
    assert state.assignments["line_2"] == "ls:2"  # only a sticky carry-over


def test_a_placeholder_line_on_a_named_default_can_still_split() -> None:
    entries = [("line_1", "sys"), ("line_2", "sys")]
    split = {"op": "split", "entry_id": "line_1", "at_words": [1]}
    named = [label("ls:sys", "A")]
    labels.validate_current(labels.validate_op(split), named, entries)  # admitted
    ops = [*named, split, detect("line_1~1", "ls:1"), detect("line_1~2", "ls:2")]
    state = fold(ops, entries)
    assert state.splits == {"line_1": (1,)}
    assert state.assignments["line_1~1"] == "ls:1"
    assert state.assignments["line_1~2"] == "ls:2"


def test_numbered_voices_show_their_number_and_defaults_their_source() -> None:
    entries = [("m", "mic"), ("s", "sys"), ("a", "mic"), ("b", "sys"), ("c", "sys")]
    ops = [detect("a", "ls:1"), detect("b", "ls:2"), detect("c", "ls:3")]
    shown = names(fold(ops, entries))
    assert shown == {
        "ls:mic": "Mic speaker",
        "ls:sys": "System speaker",
        "ls:1": "Speaker 1",
        "ls:2": "Speaker 2",
        "ls:3": "Speaker 3",
    }
    assert len(set(shown.values())) == len(shown)  # no default shares a name
    assert names(fold([detect("a", "ls:custom")], entries))["ls:custom"] == (
        "Unidentified"
    )


def test_numbers_stay_put_through_merge_and_removal() -> None:
    entries = [(f"l{i}", "mic") for i in range(5)]
    ops = [detect(f"l{i}", f"ls:{i + 1}") for i in range(4)]
    ops = [{**op, "op_id": f"o{i}", "ts": float(i)} for i, op in enumerate(ops)]
    ops += [
        {"op": "merge", "from_speaker_id": "ls:2", "into_speaker_id": "ls:1"},
        {"op": "exclude", "entry_id": "l2"},
    ]
    shown = names(fold(ops, entries))
    assert shown["ls:1"] == "Speaker 1" and shown["ls:4"] == "Speaker 4"
    assert labels.next_speaker_id(ops) == "ls:5"  # a merged number is never reused


def test_source_fallback_names_match_the_mac_fallback() -> None:
    """Python and the Swift sticky fallback name each source spelling alike."""
    swift = (
        Path(__file__).parents[1]
        / "native/ScarecrowMac/Models/ScarecrowSpeakerTurn.swift"
    ).read_text()
    body = swift[swift.index("func defaultName(forSource") :]
    body = body[: body.index("default:")]
    cases = re.findall(r"case ([^:]+): return \"([^\"]+)\"", body)
    assert len(cases) == 2
    entries = []
    for spellings, name in cases:
        for spelling in re.findall(r'"([^"]*)"', spellings):
            entries.append((f"line_{len(entries)}", spelling))
            assert labels._SOURCE_NAMES[f"ls:{spelling}"] == name
    shown = names(fold([], entries))
    assert not any(re.fullmatch(r"Speaker \d+", name) for name in shown.values())


def test_runtime_names_a_new_speaker_in_one_transaction(tmp_path, monkeypatch):
    path, coordinator = _setup_live_session(tmp_path, entry_count=3)
    opened: list[object] = []
    original = labels.journal_transaction

    @contextmanager
    def counted(session):
        opened.append(session)
        with original(session) as handle:
            yield handle

    monkeypatch.setattr(labels, "journal_transaction", counted)
    monkeypatch.setattr(runtime_speakers, "journal_transaction", counted)
    try:
        reply = coordinator.handle_live_speaker_op(
            {
                "op": "assign",
                "entry_id": "line_1",
                "scope": "turn",
                "create_new": True,
                "name": "  Ada  ",
            }
        )
    finally:
        coordinator.shutdown()
    ops = read_ops(path)[0]
    assert len(opened) == 1
    assert [op["op"] for op in ops] == ["assign", "label"]
    assign, named = ops
    assert assign["speaker_id"] == named["speaker_id"] == "ls:1"
    assert assign["ts"] == named["ts"]  # one command: the fold pairs them by ts
    assert "name" not in assign
    assert named["name"] == "Ada"
    assert reply["op_id"] == assign["op_id"]
    assert reply["assignments"]["line_1"] == "ls:1"
    assert {s["id"]: s["name"] for s in reply["speakers"]}["ls:1"] == "Ada"


ASSIGN = {"op": "assign", "entry_id": "line_0", "scope": "turn"}


@pytest.mark.parametrize(
    "payload",
    [
        {**ASSIGN, "name": "Ada"},
        {**ASSIGN, "speaker_id": "ls:mic", "name": "Ada"},
        {**ASSIGN, "create_new": True, "name": "   "},
        {**ASSIGN, "create_new": True, "name": "x" * 81},
        {**ASSIGN, "create_new": True, "name": 7},
        {**ASSIGN, "create_new": True, "name": None},
        {
            "op": "merge",
            "from_speaker_id": "ls:mic",
            "into_speaker_id": "ls:sys",
            "name": "Ada",
        },
        {"op": "snapshot", "name": "Ada"},
    ],
)
def test_runtime_rejects_a_name_outside_a_new_speaker_assignment(tmp_path, payload):
    path, coordinator = _setup_live_session(tmp_path, entry_count=3)
    try:
        with pytest.raises(RuntimeCommandError) as caught:
            coordinator.handle_live_speaker_op(payload)
    finally:
        coordinator.shutdown()
    assert caught.value.code is RuntimeErrorCode.INVALID_COMMAND
    assert read_ops(path)[0] == []


def test_roster_mode_still_refuses_a_new_speaker_with_or_without_a_name(tmp_path):
    path, coordinator = _setup_live_session(tmp_path, entry_count=3)
    try:
        append_op(path, roster_op_from_names([("Ann", "mic"), ("Bo", "sys")], []))
        before = (path / labels.JOURNAL_FILENAME).read_bytes()
        for payload in (
            {**ASSIGN, "create_new": True},
            {**ASSIGN, "create_new": True, "name": "Ada"},
        ):
            with pytest.raises(RuntimeCommandError) as caught:
                coordinator.handle_live_speaker_op(payload)
            assert caught.value.code is RuntimeErrorCode.INVALID_COMMAND
        assert (path / labels.JOURNAL_FILENAME).read_bytes() == before
    finally:
        coordinator.shutdown()


def _detector(tmp_path, lines):
    state = _Session(tmp_path, queue.Queue())
    state.entry_sources = dict.fromkeys(lines, "mic")
    detector = LiveSpeakerDetector(library_loader=lambda: None)
    detector._session = state
    return detector, state, list(state.entry_sources.items())


def _voice(n: int = 0) -> np.ndarray:
    return np.eye(32)[n]


def test_promotion_adopts_the_human_speaker_of_a_voice_line(tmp_path) -> None:
    detector, state, entries = _detector(tmp_path, ["a", "b", "c", "d"])
    detector._emit_detect(state, "a", "mic", _voice())  # novel: unattributed
    create = {"op": "assign", "entry_id": "a", "scope": "turn"}
    human = append_op(tmp_path, create, entries=entries, create_new=True)
    human_id = str(human["speaker_id"])
    append_op(tmp_path, label(human_id, "Ada"), entries=entries)
    detector._emit_detect(state, "b", "mic", _voice())  # stable
    detector._emit_detect(state, "c", "mic", _voice())  # promoted
    detector._emit_detect(state, "d", "mic", _voice())  # joins the cluster
    ops = read_ops(tmp_path)[0]
    later = [op for op in ops[ops.index(human) :] if op["op"] == "detect"]
    promoted = [op for op in later if op.get("promotion") is True]
    assert promoted
    assert {op["speaker_id"] for op in later} == {human_id}
    state_after = fold(ops, entries)
    assert all(state_after.assignments[e] == human_id for e in "abcd")
    assert state_after.speakers[human_id]["name"] == "Ada"


def test_an_adopted_unnamed_speaker_can_still_be_named(tmp_path) -> None:
    detector, state, entries = _detector(tmp_path, ["a", "b"])
    detector._emit_detect(state, "a", "mic", _voice())
    create = {"op": "assign", "entry_id": "a", "scope": "turn"}
    human_id = append_op(tmp_path, create, entries=entries, create_new=True)[
        "speaker_id"
    ]
    detector._emit_detect(state, "b", "mic", _voice())  # stable, not promoted
    ops = read_ops(tmp_path)[0]
    stable = next(op for op in ops if op["op"] == "detect" and op["entry_id"] == "b")
    assert stable["speaker_id"] == human_id
    assert stable["provisional"] is True
    assert fold(ops, entries).speakers[human_id]["provisional"] is False
    append_op(tmp_path, label(human_id, "Ada"), entries=entries)
    named = fold(read_ops(tmp_path)[0], entries)
    assert named.assignments["b"] == human_id
    assert named.speakers[human_id]["name"] == "Ada"


NAME_LINE = {**ASSIGN, "entry_id": "line_1", "create_new": True, "name": "Ada"}


def _fail_second_source_read(monkeypatch) -> None:
    original, calls = labels.current_source_entries, []

    def flaky(session):
        calls.append(session)
        if len(calls) == 2:
            raise DocumentValidationError("artifact changed during read")
        return original(session)

    monkeypatch.setattr(labels, "current_source_entries", flaky)


def _refuse_the_label(monkeypatch) -> None:
    original = labels.validate_current

    def refusing(op, ops, entries, **kwargs):
        if op["op"] == "label":
            raise ValueError("label refused")
        return original(op, ops, entries, **kwargs)

    monkeypatch.setattr(labels, "validate_current", refusing)


@pytest.mark.parametrize("inject", [_fail_second_source_read, _refuse_the_label])
def test_naming_a_line_never_journals_an_unnamed_speaker(tmp_path, monkeypatch, inject):
    """The assign and its name land together or not at all."""
    path, coordinator = _setup_live_session(tmp_path, entry_count=3)
    inject(monkeypatch)
    try:
        coordinator.handle_live_speaker_op(NAME_LINE)
    except RuntimeCommandError:
        pass
    finally:
        coordinator.shutdown()
    assert [op["op"] for op in read_ops(path)[0]] in ([], ["assign", "label"])


def test_undoing_a_named_line_removes_the_name_and_redo_restores_it(tmp_path):
    path, coordinator = _setup_live_session(tmp_path, entry_count=3)
    try:
        named = coordinator.handle_live_speaker_op(NAME_LINE)
        undo = {"op": "undo", "target_op_id": named["op_id"]}
        undone = coordinator.handle_live_speaker_op(undo)
        undo_id = read_ops(path)[0][-1]["op_id"]
        redo = {"op": "undo", "target_op_id": undo_id}
        redone = coordinator.handle_live_speaker_op(redo)
    finally:
        coordinator.shutdown()
    shown = {s["id"]: s["name"] for s in undone["speakers"]}
    assert "ls:1" not in shown and "Ada" not in shown.values()
    assert undone["assignments"]["line_1"] == "ls:sys"
    assert {s["id"]: s["name"] for s in redone["speakers"]}["ls:1"] == "Ada"
    assert redone["assignments"]["line_1"] == "ls:1"


@pytest.mark.parametrize("speaker", ["ls:1", "ls:mic"])
def test_undoing_an_assign_keeps_a_rename_of_an_existing_speaker(speaker) -> None:
    entries = [("line_1", "mic"), ("line_2", "mic")]
    ops = [
        {**detect("line_1", "ls:1"), "op_id": "d"},
        {**ASSIGN, "entry_id": "line_2", "speaker_id": speaker, "op_id": "a"},
        {**label(speaker, "Bo"), "op_id": "l"},
        {"op": "undo", "target_op_id": "a", "op_id": "u"},
    ]
    assert fold(ops, entries).speakers[speaker]["name"] == "Bo"


SPLIT_TURN = {**ASSIGN, "entry_id": "line_1", "create_new": True}


def test_undoing_a_new_speaker_keeps_a_separate_rename(tmp_path):
    """Split turn, then rename that voice in its own command: undoing the split
    moves the line back but keeps the rename, live and folded from the journal."""
    path, coordinator = _setup_live_session(tmp_path, entry_count=4)
    try:
        split = coordinator.handle_live_speaker_op(SPLIT_TURN)
        voice = split["assignments"]["line_1"]
        coordinator.handle_live_speaker_op(label(voice, "Alice"))
        joined = {**ASSIGN, "entry_id": "line_3", "speaker_id": voice}
        coordinator.handle_live_speaker_op(joined)
        undone = coordinator.handle_live_speaker_op(
            {"op": "undo", "target_op_id": split["op_id"]}
        )
    finally:
        coordinator.shutdown()
    reloaded = fold(
        read_ops(path)[0],
        labels.speaker_entries(labels.current_source_entries(path)),
    )
    live = {s["id"]: s["name"] for s in undone["speakers"]}
    assert undone["assignments"]["line_1"] == reloaded.assignments["line_1"]
    assert reloaded.assignments["line_1"] == "ls:sys"
    assert undone["assignments"]["line_3"] == reloaded.assignments["line_3"] == voice
    assert live[voice] == reloaded.speakers[voice]["name"] == "Alice"


@pytest.mark.parametrize(
    ("assign_ts", "label_ts", "bundled"),
    [(5.0, 5.0, True), (5.0, 6.0, False), (None, None, False)],
)
def test_only_a_name_written_with_its_new_speaker_is_undone_with_it(
    assign_ts, label_ts, bundled
) -> None:
    """The one-write name shares its assign's ``ts``; a later rename does not."""

    def stamped(op: dict[str, object], ts: float | None) -> dict[str, object]:
        return op if ts is None else {**op, "ts": ts}

    entries = [("line_1", "sys"), ("line_2", "sys")]
    ops = [
        stamped(
            {**ASSIGN, "entry_id": "line_1", "speaker_id": "ls:1", "op_id": "a"},
            assign_ts,
        ),
        stamped({**label("ls:1", "Alice"), "op_id": "l"}, label_ts),
        {**ASSIGN, "entry_id": "line_2", "speaker_id": "ls:1", "op_id": "b", "ts": 7.0},
        {"op": "undo", "target_op_id": "a", "op_id": "u", "ts": 8.0},
    ]
    state = fold(ops, entries)
    assert state.assignments == {"line_1": "ls:sys", "line_2": "ls:1"}
    assert state.speakers["ls:1"]["name"] == ("Speaker 1" if bundled else "Alice")

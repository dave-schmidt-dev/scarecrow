"""Split and unsplit journal ops: fold expansion, snapshot, runtime, config."""

from __future__ import annotations

import json
import os
from pathlib import Path

import psutil
import pytest

from scarecrow.config import Config
from scarecrow.live_speaker_labels import (
    LiveSpeakerState,
    fold,
    read_ops,
    snapshot,
    validate_op,
)
from scarecrow.live_speaker_roster import check_admission
from scarecrow.live_speaker_split import split_parent
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import (
    CommandName,
    EventName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeState,
)

SPLIT_ENTRY = "line_3"


def _op(op_id: str, **fields) -> dict:
    return {"op_id": op_id, "ts": 1.0, **fields}


def test_split_expands_entry_and_inherits_assignment() -> None:
    entries = [("line_0", "mic"), (SPLIT_ENTRY, "mic"), ("line_4", "mic")]
    ops = [
        _op(
            "d",
            op="detect",
            entry_id=SPLIT_ENTRY,
            speaker_id="ls:7",
            confidence=0.9,
        ),
        _op("s", op="split", entry_id=SPLIT_ENTRY, at_words=[2]),
    ]
    state = fold(ops, entries)
    assert state.splits == {SPLIT_ENTRY: (2,)}
    assert SPLIT_ENTRY not in state.assignments
    assert state.assignments["line_3~1"] == "ls:7"
    assert state.assignments["line_3~2"] == "ls:7"
    assert state.assignments["line_4"] == "ls:7"


def test_default_assignment_is_inherited_by_sub_entries() -> None:
    state = fold(
        [_op("s", op="split", entry_id=SPLIT_ENTRY, at_words=[3])],
        [(SPLIT_ENTRY, "mic")],
    )
    assert state.assignments == {"line_3~1": "ls:mic", "line_3~2": "ls:mic"}
    assert state.splits == {SPLIT_ENTRY: (3,)}


def test_three_indexes_produce_four_sub_entries() -> None:
    state = fold(
        [_op("s", op="split", entry_id=SPLIT_ENTRY, at_words=[1, 2, 3])],
        [(SPLIT_ENTRY, "mic")],
    )
    assert sorted(state.assignments) == [
        "line_3~1",
        "line_3~2",
        "line_3~3",
        "line_3~4",
    ]
    assert state.splits == {SPLIT_ENTRY: (1, 2, 3)}


def test_human_assign_on_sub_entry_beats_later_detect() -> None:
    entries = [(SPLIT_ENTRY, "mic")]
    ops = [
        _op("s", op="split", entry_id=SPLIT_ENTRY, at_words=[2, 4]),
        _op(
            "a",
            op="assign",
            entry_id="line_3~2",
            speaker_id="ls:9",
            scope="turn",
        ),
        _op(
            "d",
            op="detect",
            entry_id="line_3~2",
            speaker_id="ls:8",
            confidence=0.9,
        ),
    ]
    state = fold(ops, entries)
    assert state.assignments["line_3~1"] == "ls:mic"
    assert state.assignments["line_3~2"] == "ls:9"
    assert state.assignments["line_3~3"] == "ls:mic"


def test_later_parent_ops_apply_to_every_sub_entry() -> None:
    ops = [
        _op("s", op="split", entry_id=SPLIT_ENTRY, at_words=[2, 4]),
        _op(
            "d",
            op="detect",
            entry_id=SPLIT_ENTRY,
            speaker_id="ls:7",
            confidence=0.9,
        ),
        _op(
            "a",
            op="assign",
            entry_id=SPLIT_ENTRY,
            speaker_id="ls:8",
            scope="turn",
        ),
    ]
    state = fold(ops, [(SPLIT_ENTRY, "mic")])
    assert state.assignments == {
        "line_3~1": "ls:8",
        "line_3~2": "ls:8",
        "line_3~3": "ls:8",
    }


def test_split_after_human_assign_on_parent_is_ignored() -> None:
    ops = [
        _op(
            "a",
            op="assign",
            entry_id=SPLIT_ENTRY,
            speaker_id="ls:2",
            scope="turn",
        ),
        _op("s", op="split", entry_id=SPLIT_ENTRY, at_words=[2]),
    ]
    state = fold(ops, [(SPLIT_ENTRY, "mic")])
    assert state.splits == {}
    assert state.assignments == {SPLIT_ENTRY: "ls:2"}


def test_split_on_following_anchor_is_ignored_after_or_before() -> None:
    entries = [(SPLIT_ENTRY, "mic"), ("line_4", "mic")]
    following = _op(
        "a",
        op="assign",
        entry_id=SPLIT_ENTRY,
        speaker_id="ls:2",
        scope="following",
    )
    split = _op("s", op="split", entry_id=SPLIT_ENTRY, at_words=[2])
    for ops in ([split, following], [following, split]):
        state = fold(ops, entries)
        assert state.splits == {}
        assert state.assignments[SPLIT_ENTRY] == "ls:2"
        assert state.assignments["line_4"] == "ls:2"


def test_split_on_human_labeled_speaker_is_ignored() -> None:
    ops = [
        _op("d", op="detect", entry_id=SPLIT_ENTRY, speaker_id="ls:1", confidence=1),
        _op("l", op="label", speaker_id="ls:1", name="Alice"),
        _op("s", op="split", entry_id=SPLIT_ENTRY, at_words=[2]),
    ]
    state = fold(ops, [(SPLIT_ENTRY, "mic")])
    assert state.splits == {}
    assert state.assignments == {SPLIT_ENTRY: "ls:1"}


def test_split_after_label_of_other_speaker_still_applies() -> None:
    ops = [
        _op("l", op="label", speaker_id="ls:sys", name="Bob"),
        _op("s", op="split", entry_id=SPLIT_ENTRY, at_words=[2]),
    ]
    state = fold(ops, [(SPLIT_ENTRY, "mic")])
    assert state.splits == {SPLIT_ENTRY: (2,)}


def test_unsplit_restores_one_entry_and_blocks_later_split() -> None:
    entries = [(SPLIT_ENTRY, "mic")]
    split = _op("s", op="split", entry_id=SPLIT_ENTRY, at_words=[2])
    unsplit = _op("u", op="unsplit", entry_id=SPLIT_ENTRY)
    for ops in ([split, unsplit], [unsplit, split]):
        state = fold(ops, entries)
        assert state.splits == {}
        assert state.assignments == {SPLIT_ENTRY: "ls:mic"}


def test_undone_split_never_takes_effect() -> None:
    ops = [
        _op("s", op="split", entry_id=SPLIT_ENTRY, at_words=[2]),
        _op("u", op="undo", target_op_id="s"),
    ]
    state = fold(ops, [(SPLIT_ENTRY, "mic")])
    assert state.splits == {}
    assert state.assignments == {SPLIT_ENTRY: "ls:mic"}


def test_following_assign_on_sub_entry_tracks_expanded_list() -> None:
    entries = [(SPLIT_ENTRY, "mic"), ("line_4", "mic")]
    ops = [
        _op("s", op="split", entry_id=SPLIT_ENTRY, at_words=[2]),
        _op(
            "a",
            op="assign",
            entry_id="line_3~1",
            speaker_id="ls:5",
            scope="following",
        ),
    ]
    state = fold(ops, entries)
    assert state.assignments["line_3~1"] == "ls:5"
    assert state.assignments["line_3~2"] == "ls:5"
    assert state.assignments["line_4"] == "ls:5"


def test_merge_rewrites_sub_entry_speakers() -> None:
    ops = [
        _op("s", op="split", entry_id=SPLIT_ENTRY, at_words=[2]),
        _op(
            "d",
            op="detect",
            entry_id="line_3~2",
            speaker_id="ls:4",
            confidence=0.9,
        ),
        _op("m", op="merge", from_speaker_id="ls:4", into_speaker_id="ls:mic"),
    ]
    state = fold(ops, [(SPLIT_ENTRY, "mic")])
    assert state.assignments["line_3~2"] == "ls:mic"
    assert state.splits == {SPLIT_ENTRY: (2,)}


@pytest.mark.parametrize(
    "at_words",
    [
        [],
        None,
        [0],
        [-1],
        [2, 2],
        [3, 2],
        [1, 2, 3, 4],
        [True],
        [1, False],
        [1.5],
        "2",
    ],
)
def test_invalid_at_words_are_rejected(at_words: object) -> None:
    with pytest.raises(ValueError):
        validate_op({"op": "split", "entry_id": SPLIT_ENTRY, "at_words": at_words})


def test_split_and_unsplit_validate() -> None:
    split = validate_op({"op": "split", "entry_id": SPLIT_ENTRY, "at_words": [2, 5]})
    assert split["at_words"] == [2, 5]
    assert validate_op({"op": "unsplit", "entry_id": SPLIT_ENTRY})["op"] == "unsplit"
    with pytest.raises(ValueError):
        validate_op({"op": "split", "entry_id": "line_3~1", "at_words": [1]})
    with pytest.raises(ValueError):
        validate_op({"op": "unsplit", "entry_id": "line_3~1"})


def test_sub_entry_ids_validate_for_detect_and_assign() -> None:
    detect = validate_op(
        {
            "op": "detect",
            "entry_id": "line_3~2",
            "speaker_id": "ls:1",
            "confidence": 0.5,
        }
    )
    assert detect["entry_id"] == "line_3~2"
    assign = validate_op(
        {
            "op": "assign",
            "entry_id": "line_3~2",
            "speaker_id": "ls:1",
            "scope": "turn",
        }
    )
    assert assign["entry_id"] == "line_3~2"


def test_split_parent_parses_only_bounded_sub_entry_ids() -> None:
    assert split_parent("line_3~1") == "line_3"
    assert split_parent("line_3~4") == "line_3"
    assert split_parent("line_3") is None
    assert split_parent("line_3~0") is None
    assert split_parent("line_3~5") is None
    assert split_parent("line_3~x") is None
    assert split_parent("~1") is None


def test_snapshot_carries_splits_and_truncation_keeps_them() -> None:
    empty = snapshot(LiveSpeakerState(speakers={}, assignments={}))
    assert empty["splits"] == {}

    state = LiveSpeakerState(
        speakers={"ls:1": {"name": "Speaker 1", "human": False, "color_index": 0}},
        assignments={f"line_{i}": "ls:1" for i in range(100)},
        splits={SPLIT_ENTRY: (2,)},
    )
    snap = snapshot(state, max_bytes=300)
    assert snap.get("truncated") is True
    assert snap["splits"] == {SPLIT_ENTRY: [2]}


def test_live_split_env_flag_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCARECROW_LIVE_SPLIT", raising=False)
    assert Config().LIVE_SPLIT_ENABLED is True
    for value in ("0", "false", "no", "off"):
        monkeypatch.setenv("SCARECROW_LIVE_SPLIT", value)
        assert Config().LIVE_SPLIT_ENABLED is False
    monkeypatch.setenv("SCARECROW_LIVE_SPLIT", "1")
    assert Config().LIVE_SPLIT_ENABLED is True


class _FakeLiveCapture:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.session_started_at = 1000.0

    def stop(self) -> str:
        return "closed"


def _setup_live_session(
    tmp_path: Path, entry_count: int = 5
) -> tuple[Path, RuntimeCoordinator]:
    session_dir = tmp_path / "split_session"
    session_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        {
            "type": "transcript",
            "text": f"Live transcript turn {i}.",
            "words": [
                [float(j), float(j + 1), word]
                for j, word in enumerate(f"Live transcript turn {i}.".split())
            ],
            "elapsed": float(i),
            "source": "mic" if i % 2 == 0 else "sys",
        }
        for i in range(entry_count)
    ]
    (session_dir / "transcript.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8"
    )
    (session_dir / ".active").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "create_time": psutil.Process().create_time(),
            }
        ),
        encoding="utf-8",
    )
    coordinator = RuntimeCoordinator(
        capture=_FakeLiveCapture(str(session_dir)), recordings_root=tmp_path
    )
    coordinator._state = RuntimeState.RECORDING
    return session_dir, coordinator


def test_runtime_accepts_sub_entry_and_rejects_unknown_parent(tmp_path: Path) -> None:
    _session_dir, coordinator = _setup_live_session(tmp_path)
    try:
        coordinator.drain_events()
        split = RuntimeCommand(
            name=CommandName.LIVE_SPEAKER_OP,
            request_id="req_split",
            payload={"op": "split", "entry_id": SPLIT_ENTRY, "at_words": [2]},
        )
        resp_split = coordinator.dispatch(split)
        assert resp_split.ok is True
        assert resp_split.payload["splits"] == {SPLIT_ENTRY: [2]}
        assert "line_3~2" in resp_split.payload["assignments"]

        assign = RuntimeCommand(
            name=CommandName.LIVE_SPEAKER_OP,
            request_id="req_sub",
            payload={
                "op": "assign",
                "entry_id": "line_3~2",
                "create_new": True,
                "scope": "turn",
            },
        )
        resp_assign = coordinator.dispatch(assign)
        assert resp_assign.ok is True
        target = resp_assign.payload["assignments"]["line_3~2"]
        assert target == "ls:1"
        assert any(
            speaker["id"] == target for speaker in resp_assign.payload["speakers"]
        )

        unknown = RuntimeCommand(
            name=CommandName.LIVE_SPEAKER_OP,
            request_id="req_unknown",
            payload={
                "op": "assign",
                "entry_id": "line_9~1",
                "speaker_id": target,
                "scope": "turn",
            },
        )
        resp_unknown = coordinator.dispatch(unknown)
        assert resp_unknown.ok is False
        assert resp_unknown.error_code == RuntimeErrorCode.INVALID_COMMAND
        assert "unknown entry_id" in resp_unknown.error

        events = [
            e for e in coordinator.drain_events() if e.name is EventName.LIVE_SPEAKERS
        ]
        assert len(events) == 2
        assert events[-1].payload["splits"] == {SPLIT_ENTRY: [2]}
    finally:
        coordinator.shutdown()


def _dispatch_exclude(coordinator: RuntimeCoordinator, entry_id: str, request_id: str):
    return coordinator.dispatch(
        RuntimeCommand(
            name=CommandName.LIVE_SPEAKER_OP,
            request_id=request_id,
            payload={"op": "exclude", "entry_id": entry_id},
        )
    )


def test_exclude_refuses_a_split_part_and_the_parent_hides_every_part(
    tmp_path: Path,
) -> None:
    session_dir, coordinator = _setup_live_session(tmp_path)
    try:
        split = RuntimeCommand(
            name=CommandName.LIVE_SPEAKER_OP,
            request_id="req_split",
            payload={"op": "split", "entry_id": SPLIT_ENTRY, "at_words": [2]},
        )
        assert coordinator.dispatch(split).ok is True
        coordinator.drain_events()

        for part in ("line_3~1", "line_3~2"):
            refused = _dispatch_exclude(coordinator, part, f"req_{part}")
            assert refused.ok is False
            assert refused.error_code == RuntimeErrorCode.INVALID_COMMAND
            assert "Rejoin the line to remove it" in refused.error
        journal = [
            json.loads(line)
            for line in (session_dir / "speaker_ops.jsonl").read_text().splitlines()
        ]
        assert [op["op"] for op in journal] == ["split"]
        assert not [
            e for e in coordinator.drain_events() if e.name is EventName.LIVE_SPEAKERS
        ]

        removed = _dispatch_exclude(coordinator, SPLIT_ENTRY, "req_parent")
        assert removed.ok is True
        assert removed.payload["excluded"] == [SPLIT_ENTRY, "line_3~1", "line_3~2"]
    finally:
        coordinator.shutdown()


def test_a_journaled_split_part_exclude_still_reads_and_folds(tmp_path: Path) -> None:
    """Admission refuses new child excludes; an older journal stays readable."""
    (tmp_path / "speaker_ops.jsonl").write_text(
        "".join(
            json.dumps(op) + "\n"
            for op in (
                _op("s", op="split", entry_id=SPLIT_ENTRY, at_words=[2]),
                _op("x", op="exclude", entry_id="line_3~2"),
            )
        ),
        encoding="utf-8",
    )
    ops, skipped = read_ops(tmp_path)
    assert (len(ops), skipped) == (2, 0)
    state = fold(ops, [(SPLIT_ENTRY, "mic")])
    assert state.excluded == ("line_3~2",)
    with pytest.raises(ValueError, match="Rejoin the line to remove it"):
        check_admission({"op": "exclude", "entry_id": "line_3~2"}, state, ops)
    check_admission({"op": "exclude", "entry_id": SPLIT_ENTRY}, state, ops)

"""Shared chronological speaker authority and undo name-resolution regressions."""

from scarecrow.live_speaker_changes import active_ops, canonicalizer
from scarecrow.live_speaker_labels import fold


def operations():
    return [
        {
            "op": "assign",
            "op_id": str(n),
            "entry_id": f"line_{n}",
            "speaker_id": f"ls:{n}",
            "scope": "turn",
        }
        for n in range(1, 4)
    ]


def test_stale_merge_does_not_move_target_turns_and_undo_does_not_reactivate_it():
    base = operations()
    merge = {
        "op": "merge",
        "op_id": "m",
        "from_speaker_id": "ls:1",
        "into_speaker_id": "ls:2",
    }
    stale = {
        "op": "merge",
        "op_id": "bad",
        "from_speaker_id": "ls:1",
        "into_speaker_id": "ls:3",
    }
    ops = [*base, merge, stale]
    entries = [(f"line_{n}", "mic") for n in range(1, 4)]
    assert canonicalizer(active_ops(ops))("ls:1") == "ls:2"
    assert fold(ops, entries).assignments == {
        "line_1": "ls:2",
        "line_2": "ls:2",
        "line_3": "ls:3",
    }
    undone = [*ops, {"op": "undo", "op_id": "u", "target_op_id": "m"}]
    assert canonicalizer(active_ops(undone))("ls:1") == "ls:1"
    assert fold(undone, entries).assignments["line_3"] == "ls:3"
    assert fold(undone, entries).assignments["line_1"] == "ls:1"


def test_forward_undo_is_ignored_and_undo_of_undo_restores_agreement():
    base = operations()
    merge = {
        "op": "merge",
        "op_id": "m",
        "from_speaker_id": "ls:1",
        "into_speaker_id": "ls:2",
    }
    forward = {"op": "undo", "op_id": "f", "target_op_id": "m"}
    undo = {"op": "undo", "op_id": "u", "target_op_id": "m"}
    restore = {"op": "undo", "op_id": "r", "target_op_id": "u"}
    entries = [(f"line_{n}", "mic") for n in range(1, 4)]
    for ops in ([*base, forward, merge], [*base, merge, undo, restore]):
        canon = canonicalizer(active_ops(ops))
        assert canon("ls:1") == "ls:2"
        assert fold(ops, entries).assignments["line_1"] == canon("ls:1")


def test_missing_and_cycle_edges_never_mint_or_move_identity():
    ops = [
        *operations(),
        {
            "op": "merge",
            "op_id": "missing",
            "from_speaker_id": "missing",
            "into_speaker_id": "ls:2",
        },
        {
            "op": "merge",
            "op_id": "m",
            "from_speaker_id": "ls:1",
            "into_speaker_id": "ls:2",
        },
        {
            "op": "merge",
            "op_id": "cycle",
            "from_speaker_id": "ls:2",
            "into_speaker_id": "ls:1",
        },
    ]
    canon = canonicalizer(ops)
    assert canon("ls:1") == "ls:2"
    assert canon("ls:2") == "ls:2"
    assert "missing" not in fold(ops, [("line_1", "mic")]).speakers


def test_summary_name_index_uses_same_forward_undo_and_restore_authority():
    from scarecrow.live_summary import LiveSummaryScheduler

    entries = [(f"line_{n}", "mic") for n in range(1, 4)]
    merge = {
        "op": "merge",
        "op_id": "m",
        "from_speaker_id": "ls:1",
        "into_speaker_id": "ls:2",
    }
    label = {"op": "label", "op_id": "l", "speaker_id": "ls:2", "name": "Leo"}
    forward = {"op": "undo", "op_id": "f", "target_op_id": "m"}
    undo = {"op": "undo", "op_id": "u", "target_op_id": "m"}
    restore = {"op": "undo", "op_id": "r", "target_op_id": "u"}
    scheduler = LiveSummaryScheduler(gguf_path="synthetic-unused.gguf")
    scheduler._entries = entries
    for tail in ([forward, merge, label], [merge, label, undo, restore]):
        scheduler._speaker_ops = [*operations(), *tail]
        names, canon = scheduler._name_index()
        state = fold(scheduler._speaker_ops, entries)
        assert canon("ls:1") == state.assignments["line_1"] == "ls:2"
        assert names[canon("ls:1")] == state.speakers["ls:2"]["name"] == "Leo"

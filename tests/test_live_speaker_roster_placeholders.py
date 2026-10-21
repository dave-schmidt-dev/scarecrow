"""Unmatched voices in a roster use bounded, reversible placeholders.

All identities and unit vectors are synthetic.
"""

from __future__ import annotations

import numpy as np

from scarecrow.live_speaker_labels import append_op, snapshot
from scarecrow.live_speaker_roster import (
    is_placeholder_id,
    placeholder_id,
    roster_op_from_names,
)
from scarecrow.live_speaker_roster_detection import MAX_PLACEHOLDERS
from tests.test_live_speaker_roster_detection import Item, Rig, tone, unit, words


def _item(entry_id: str, vector, *, word_count: int = 6) -> Item:
    return Item(
        entry_id,
        "sys",
        "synthetic",
        "normal",
        tone(2),
        words(word_count),
        vector,
    )


def _rig(tmp_path, vectors, *, roster=(("A", "sys"), ("B", "sys"))):
    tmp_path.mkdir(parents=True, exist_ok=True)
    items = [
        _item(f"line_{index}", vector, word_count=count)
        for index, (vector, count) in enumerate(vectors)
    ]
    rig = Rig(tmp_path, items, roster=False)
    rig.set_roster(list(roster))
    return rig


def test_capacity_opens_unbound_placeholder_and_snapshot_keeps_metadata(tmp_path):
    rig = _rig(tmp_path, [(unit(1), 6), (unit(2), 6), (unit(3), 6)])
    try:
        rig.feed()
        detected = rig.detects()[-1]
        sid = placeholder_id("sys", 3)
        assert detected["cluster"] == "c:sys:3"
        assert detected["speaker_id"] == sid
        assert not [
            op
            for op in rig.ops()
            if op.get("op") == "bind" and op.get("cluster") == "c:sys:3"
        ]
        state = rig.fold()
        assert state.assignments["line_2"] == sid
        assert state.speakers[sid] == {
            "name": "Speaker 1",
            "human": False,
            "color_index": 2,
            "default": True,
            "provisional": False,
            "roster": False,
            "placeholder": True,
        }
        assert state.roster == tuple(
            {"id": f"ls:{index}", "name": name, "home": "sys", "color_index": index - 1}
            for index, name in ((1, "A"), (2, "B"))
        )
        assert {entry["id"]: entry for entry in snapshot(state)["speakers"]}[sid][
            "placeholder"
        ]
    finally:
        rig.close()


def test_threshold_capacity_and_complete_roster_behavior(tmp_path):
    probe = 0.35 * unit(1) + np.sqrt(1 - 0.35**2) * unit(50)
    forced = _rig(tmp_path / "forced", [(unit(1), 6), (unit(2), 6), (probe, 6)])
    try:
        forced.feed()
        assert forced.detects()[-1]["cluster"] == "c:sys:1"
        assert forced.detects()[-1]["confidence"] == 0.35
        assert (
            len([c for c in forced.state.roster.clusters["sys"] if c.placeholder]) == 0
        )
    finally:
        forced.close()

    boundary = 0.30 * unit(1) + np.sqrt(1 - 0.30**2) * unit(50)
    exact = _rig(tmp_path / "exact", [(unit(1), 6), (unit(2), 6), (boundary, 6)])
    try:
        exact.feed()
        assert exact.detects()[-1]["cluster"] == "c:sys:1"
        assert exact.detects()[-1]["confidence"] == 0.30
    finally:
        exact.close()

    full = _rig(
        tmp_path / "full",
        [(unit(1), 6), (unit(2), 6), (unit(3), 6)],
        roster=(("A", "sys"), ("B", "sys"), ("C", "sys")),
    )
    try:
        full.feed()
        assert all(
            not cluster.placeholder for cluster in full.state.roster.clusters["sys"]
        )
        assert not any(is_placeholder_id(op.get("speaker_id")) for op in full.detects())
    finally:
        full.close()


def test_below_capacity_opens_member_cluster_and_placeholder_lines_inherit(tmp_path):
    rig = _rig(
        tmp_path,
        [(unit(1), 6), (unit(2), 6), (unit(3), 6), (unit(3), 6), (unit(50), 1)],
    )
    try:
        rig.feed(1)
        # With one of two member slots used, even a wholly new vector opens a member.
        rig.feed(2)
        assert rig.detects()[-1]["cluster"] == "c:sys:2"
        assert rig.ops()[-2]["op"] == "bind" and rig.ops()[-2]["by"] == "auto"
        rig.feed()
        detects = rig.detects()
        placeholder = placeholder_id("sys", 3)
        assert [op["cluster"] for op in detects[2:]] == ["c:sys:3"] * 3
        assert [op["speaker_id"] for op in detects[2:]] == [placeholder] * 3
    finally:
        rig.close()


def test_pick_names_placeholder_without_renumbering_and_undo_restores_it(tmp_path):
    rig = _rig(
        tmp_path,
        [(unit(1), 6), (unit(2), 6), (unit(3), 6), (unit(3), 6), (unit(4), 6)],
    )
    try:
        rig.feed()
        picked = rig.pick("line_2", "ls:2")
        assert picked["op"] == "bind" and picked["by"] == "human"
        state = rig.fold()
        assert state.assignments["line_2"] == "ls:2"
        assert state.assignments["line_3"] == "ls:2"
        assert state.speakers[placeholder_id("sys", 4)]["name"] == "Speaker 2"
        assert placeholder_id("sys", 3) not in state.speakers
        append_op(
            tmp_path,
            {"op": "undo", "target_op_id": picked["op_id"]},
            entries=rig.entries,
        )
        undone = rig.fold()
        assert undone.speakers[placeholder_id("sys", 3)]["name"] == "Speaker 1"
        assert undone.speakers[placeholder_id("sys", 4)]["name"] == "Speaker 2"
    finally:
        rig.close()


def test_placeholder_cap_falls_back_to_forced_nearest(tmp_path):
    vectors = [(unit(index), 6) for index in range(1, 3 + MAX_PLACEHOLDERS + 1)]
    rig = _rig(tmp_path, vectors)
    try:
        rig.feed()
        placeholders = [c for c in rig.state.roster.clusters["sys"] if c.placeholder]
        assert len(placeholders) == MAX_PLACEHOLDERS
        assert rig.detects()[-1]["cluster"] == "c:sys:1"
        placeholder_keys = {c.key for c in placeholders}
        binds = [op["cluster"] for op in rig.ops() if op["op"] == "bind"]
        assert not placeholder_keys.intersection(binds)
    finally:
        rig.close()


def test_adding_member_reopens_capacity_and_ids_cannot_collide(tmp_path):
    rig = _rig(tmp_path, [(unit(1), 6), (unit(2), 6), (unit(3), 6), (unit(4), 6)])
    try:
        rig.feed(3)
        rig.set_roster([("A", "sys"), ("B", "sys"), ("C", "sys")])
        rig.feed()
        op = rig.detects()[-1]
        assert op["cluster"] == "c:sys:4" and op["speaker_id"] == "ls:5"
        assert rig.ops()[-2]["op"] == "bind" and rig.ops()[-2]["member"] == "ls:5"
        assert placeholder_id("sys", 3) == "ls:voice:sys:3"
        assert is_placeholder_id(placeholder_id("sys", 3))
        assert not is_placeholder_id("ls:3")
        fresh = roster_op_from_names([("New", "sys")], rig.ops())
        assert fresh["members"][0]["id"] == "ls:6"
    finally:
        rig.close()


def test_placeholder_that_loses_its_named_member_stays_unbound(tmp_path):
    rig = _rig(tmp_path, [(unit(1), 6), (unit(2), 6), (unit(3), 6), (unit(3), 6)])
    try:
        rig.feed(3)
        picked = rig.pick("line_2", "ls:2")
        assert picked["op"] == "bind"
        rig.set_roster([("A", "sys"), ("C", "sys")])
        rig.feed()
        placeholder = placeholder_id("sys", 3)
        assert rig.detects()[-1]["speaker_id"] == placeholder
        assert not [
            op
            for op in rig.ops()
            if op.get("op") == "bind"
            and op.get("by") == "auto"
            and op.get("cluster") == "c:sys:3"
        ]
    finally:
        rig.close()


def test_live_summary_marker_renders_and_tracks_placeholder_bind_undo(tmp_path):
    from tests.test_live_summary import (
        FakeChild,
        append_event,
        make_session,
        scheduler_for,
        sidecar,
        transcript_event,
        wait_for,
    )
    from tests.test_live_summary import (
        words as summary_words,
    )

    directory = make_session(tmp_path)
    append_event(directory, transcript_event(summary_words(6), "sys"))
    append_event(directory, transcript_event(summary_words(6), "sys"))
    entries = [("line_0", "sys"), ("line_1", "sys")]
    append_op(
        directory,
        {
            "op": "roster",
            "members": [
                {"id": "ls:1", "name": "Avery", "home": "sys"},
                {"id": "ls:2", "name": "Blake", "home": "sys"},
            ],
        },
        entries=entries,
    )
    placeholder = placeholder_id("sys", 3)
    for entry_id in ("line_0", "line_1"):
        append_op(
            directory,
            {
                "op": "detect",
                "entry_id": entry_id,
                "speaker_id": placeholder,
                "cluster": "c:sys:3",
                "confidence": 1.0,
            },
            entries=entries,
        )
    scheduler, _ = scheduler_for(FakeChild(), refresh_interval=3600)
    scheduler.begin(directory)
    sections = {
        "overview": f"[S:{placeholder}]: Panelists compare options",
        "key_points": [],
        "decisions": [f"[S:{placeholder}]: Follow up tomorrow"],
        "action_items": [],
        "open_questions": [],
    }
    try:
        wait_for(lambda: len(scheduler._entries) == 2)

        def rendered(speaker_name):
            scheduler._publish(sections, sections, "ok")
            document = sidecar(directory)
            assert document["stored_state"] == sections
            assert document["sections"]["decisions"] == [
                f"{speaker_name}: Follow up tomorrow"
            ]
            return document["sections"]["overview"]

        names, canonical = scheduler._name_index()
        assert names[placeholder] == "Speaker 1"
        assert canonical(placeholder) == placeholder
        assert rendered("Speaker 1") == "Panelists compare options"
        bound = append_op(
            directory,
            {
                "op": "bind",
                "source": "sys",
                "cluster": "c:sys:3",
                "member": "ls:2",
                "by": "human",
                "entry_id": "line_0",
            },
            entries=entries,
        )
        scheduler._seed_speaker_ops(directory)
        names, canonical = scheduler._name_index()
        assert names["ls:2"] == "Blake" and canonical(placeholder) == "ls:2"
        assert rendered("Blake") == "Panelists compare options"

        append_op(
            directory,
            {"op": "undo", "target_op_id": bound["op_id"]},
            entries=entries,
        )
        scheduler._seed_speaker_ops(directory)
        names, canonical = scheduler._name_index()
        assert (
            names[placeholder] == "Speaker 1" and canonical(placeholder) == placeholder
        )
        assert rendered("Speaker 1") == "Panelists compare options"

        append_op(
            directory,
            {
                "op": "assign",
                "entry_id": "line_0",
                "speaker_id": "ls:1",
                "scope": "turn",
            },
            entries=entries,
        )
        scheduler._seed_speaker_ops(directory)
        names, canonical = scheduler._name_index()
        assert (
            names[placeholder] == "Speaker 1" and canonical(placeholder) == placeholder
        )
        assert rendered("Speaker 1") == "Panelists compare options"
    finally:
        scheduler.end()

"""Synthetic roster corrections, exclusion, and undo behavior."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np

from scarecrow.live_speaker_labels import append_op, read_ops
from scarecrow.live_speaker_roster import current_members
from scarecrow.native_runtime.live_speakers import handle_live_speaker_op
from tests._live_speaker_roster_rig import (
    MEMBER,
    MIXED,
    A,
    B,
    C,
    Item,
    Rig,
    _make_rig,  # noqa: F401 - registers the shared pytest fixture
    build_script,
    stray_lines,
    truth_ok,
    words,
)
from tests.test_live_speaker_detection import (
    RATE,
    FakeEmbedder,
    detector,
    tone,
    unit,
    wait_for,
)
from tests.test_native_runtime_live_speakers import _setup_live_session


def test_one_pick_flips_a_swapped_voice_earlier_and_later(tmp_path, make_rig):
    items = build_script(370)
    r = make_rig(items)
    r.feed(330)
    before = truth_ok(r, items[:330])
    assert len({i.voice for i in items[:330] if i.source == "sys"}) == 2
    assert before  # swapped: B and C lines are mislabeled
    first_c = next(i for i in items if i.voice == "C")
    written = r.pick(first_c.entry_id, C)
    assert written["op"] == "bind" and written["by"] == "human"
    assert written["entry_id"] == first_c.entry_id and written["member"] == C
    assert truth_ok(r, items[:330]) == []  # every earlier line of both voices
    state = r.fold()
    assert state.human_entries == {first_c.entry_id}
    autos = [o for o in r.ops() if o["op"] == "bind" and o["by"] == "auto"]
    assert (
        len(autos) == 3
    )  # the displaced voice is rebound by the fold, not a rebind op
    assert r.fold().assignments[next(i for i in items if i.voice == "B").entry_id] == B
    r.feed()
    assert truth_ok(r, items) == []  # and every later line
    fresh = [o for o in r.detects() if o["entry_id"] > items[329].entry_id]
    by_id = {i.entry_id: i for i in items}
    assert all(
        o["speaker_id"] == MEMBER[by_id[o["entry_id"]].voice]
        for o in fresh
        if by_id[o["entry_id"]].kind == "normal"
    )
    assert r.fold().human_entries == {first_c.entry_id}


def test_line_only_pick_seeds_a_pinned_cluster_from_its_vector(tmp_path, make_rig):
    items = build_script(40)
    r = make_rig(items + stray_lines())
    r.feed(40)
    r.feed(41)  # line_500: at capacity, forced into the nearest sys cluster
    forced = r.detects()[-1]
    assert forced["entry_id"] == "line_500"
    assert forced["cluster"] in {"c:sys:1", "c:sys:2"}
    assert len([c for c in r.state.roster.clusters["sys"] if c.pin is None]) == 2
    written = r.pick("line_500", B)  # cos to its cluster is 0: line only
    assert written["op"] == "assign" and written["scope"] == "turn"
    assert not [o for o in r.ops() if o["op"] == "bind" and o["by"] == "human"]
    r.feed(42)  # line_501 joins the pinned cluster seeded from line_500
    pinned = r.detects()[-1]
    assert pinned["cluster"] == "sys:pin:line_500" and pinned["speaker_id"] == B
    state = r.fold()
    assert state.assignments["line_500"] == B and state.assignments["line_501"] == B
    assert state.human_entries == {"line_500"}  # only the picked line is human
    undo = {"op": "undo", "target_op_id": written["op_id"]}
    append_op(tmp_path, undo, entries=r.entries)
    r.feed(43)  # the pin goes with the assign: line_502 is a forced join again
    assert r.detects()[-1]["cluster"] in {"c:sys:1", "c:sys:2"}
    assert not [c for c in r.state.roster.clusters["sys"] if c.pin]


def test_picks_on_inherited_lines_stay_line_only(tmp_path, make_rig):
    items = build_script(40)
    one_word = Item("line_600", "sys", "C", "one_word", tone(2), words(1), unit(2))
    mixed = Item("line_601", "sys", "C", "mixed", tone(2), words(6), MIXED)
    r = make_rig([*items, one_word, mixed])
    r.feed(40)
    r.feed(42)
    cache = r.state.roster.vectors
    assert not cache["line_600"].reliable and not cache["line_601"].reliable
    for entry_id in ("line_600", "line_601"):
        written = r.pick(entry_id, B)
        assert written["op"] == "assign"  # no voice-wide bind from a guessed cluster
    r.feed(42)
    assert not [o for o in r.ops() if o["op"] == "bind" and o["by"] == "human"]
    assert not [c for c in r.state.roster.clusters["sys"] if c.pin]


def test_learning_ignores_auto_binds_and_detects(tmp_path, make_rig):
    items = build_script(80)
    r = make_rig(items)
    r.feed(40)
    sys_lines = [i for i in items[:40] if i.source == "sys" and i.kind == "normal"]
    target, control = sys_lines[-1], sys_lines[-2]
    cached = r.state.roster.vectors[target.entry_id]
    # Journal evidence that is not human: an auto bind carrying the entry, and a
    # detect naming another member. Neither may seed or move a cluster.
    for op in (
        {"op": "bind", "source": "sys", "cluster": cached.cluster, "member": A,
         "by": "auto", "entry_id": target.entry_id},
        {"op": "detect", "entry_id": target.entry_id, "speaker_id": A,
         "confidence": 0.99, "cluster": cached.cluster},
    ):  # fmt: skip
        append_op(tmp_path, op, entries=r.entries)
    assert r.fold().human_entries == frozenset()
    centroids = {c.key: c.centroid.copy() for c in r.state.roster.clusters["sys"]}
    r.feed(50)
    assert [c.key for c in r.state.roster.clusters["sys"]] == list(centroids)
    # Centroids adapt to the vectors themselves; a twin fed the same lines without
    # the injected ops must end on identical centroids.
    twin_dir = tmp_path / "twin"
    twin_dir.mkdir()
    twin = Rig(twin_dir, items)
    try:
        twin.feed(50)
        moved = []
        for c in r.state.roster.clusters["sys"]:
            other = next(t for t in twin.state.roster.clusters["sys"] if t.key == c.key)
            assert np.allclose(c.centroid, other.centroid) and c.count == other.count
            moved.append(not np.allclose(c.centroid, centroids[c.key]))
        assert any(moved)  # the comparison is not vacuous: lines 40-50 did adapt
    finally:
        twin.close()
    # control: a human line-only assign on another cached line does seed a pin
    append_op(
        tmp_path,
        {
            "op": "assign",
            "entry_id": control.entry_id,
            "speaker_id": B,
            "scope": "turn",
        },
        entries=r.entries,
    )
    r.feed(60)
    pins = [c.key for c in r.state.roster.clusters["sys"] if c.pin]
    assert pins == [f"sys:pin:{control.entry_id}"]


def test_roster_edit_rebinds_the_voices_of_a_removed_member(tmp_path, make_rig):
    items = build_script(80)
    r = make_rig(items)
    r.feed(60)
    old = r.fold().assignments
    r.set_roster([("A", "mic"), ("B", "sys"), ("D", "sys")])  # C leaves, D joins
    ids = {m["name"]: m["id"] for m in current_members(r.ops())}
    assert ids["A"] not in {A, B, C}
    r.feed()
    state = r.fold()
    assert set(state.assignments.values()) <= set(ids.values())
    assert list(state.speakers) == list(ids.values())
    rebinds = [o for o in r.ops() if o["op"] == "bind" and o["member"] == ids["D"]]
    assert rebinds, "the voice bound to C was rebound to the new member"
    later = [o for o in r.detects() if o["entry_id"] >= items[60].entry_id]
    assert later and {o["speaker_id"] for o in later} <= set(ids.values())
    renamed = {e: s for e, s in old.items() if s in {A, B}}
    assert all(
        state.assignments[e] == ids["A" if s == A else "B"] for e, s in renamed.items()
    )


def test_runtime_pick_swaps_two_voices_and_undo_restores_both(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=12)
    items = [
        Item(
            f"line_{i}",
            "mic" if i % 2 == 0 else "sys",
            "A" if i % 2 == 0 else "C",
            "normal",
            tone(2),
            words(6),
            unit(0 if i % 2 == 0 else (2, 1)[i % 4 // 2]),
        )
        for i in range(12)
    ]  # two sys voices: lines 1, 5, 9 and lines 3, 7, 11
    det = detector(FakeEmbedder([i.vector for i in items]), queue_size=16)
    coordinator.capture.live_turn_sink = SimpleNamespace(detector=det)
    try:
        members = [
            {"id": A, "name": "A", "home": "mic"},
            {"id": B, "name": "B", "home": "sys"},
            {"id": C, "name": "C", "home": "sys"},
        ]
        handle_live_speaker_op(coordinator, {"op": "roster", "members": members})
        det.begin(session_dir)
        for item in items:
            det.submit(item.entry_id, item.source, item.pcm, RATE, item.words)
        wait_for(
            lambda: (
                len([o for o in read_ops(session_dir)[0] if o["op"] == "detect"]) == 12
            )
        )
        wait_for(lambda: not det.busy())
        before = handle_live_speaker_op(coordinator, {"op": "snapshot"})
        first, second = (1, 5, 9), (3, 7, 11)
        assert [before["assignments"][f"line_{i}"] for i in first] == [B, B, B]
        assert [before["assignments"][f"line_{i}"] for i in second] == [C, C, C]
        picked = handle_live_speaker_op(
            coordinator,
            {"op": "assign", "entry_id": "line_1", "speaker_id": C, "scope": "turn"},
        )
        ops = read_ops(session_dir)[0]
        assert [o["op"] for o in ops if o["op"] in {"assign", "bind"}].count(
            "assign"
        ) == 0
        human = [o for o in ops if o["op"] == "bind" and o["by"] == "human"]
        assert [o["op_id"] for o in human] == [picked["op_id"]]
        assert [picked["assignments"][f"line_{i}"] for i in first] == [C, C, C]
        assert [picked["assignments"][f"line_{i}"] for i in second] == [B, B, B]
        undone = handle_live_speaker_op(
            coordinator, {"op": "undo", "target_op_id": picked["op_id"]}
        )
        assert undone["assignments"] == before["assignments"]  # both voices restored
        # without a detector the same pick is the plain line-only assign
        coordinator.capture.live_turn_sink = None
        handle_live_speaker_op(
            coordinator,
            {"op": "assign", "entry_id": "line_0", "speaker_id": B, "scope": "turn"},
        )
        assert read_ops(session_dir)[0][-1]["op"] == "assign"
    finally:
        det.end()
        coordinator.shutdown()


def sys_voices(items):
    """Entry ids of the first sys voice (C) and of the second (B), clean lines only."""
    pick = lambda name: [  # noqa: E731
        i.entry_id for i in items if i.voice == name and i.kind == "normal"
    ]
    return pick("C"), pick("B")


def test_undoing_a_swap_pick_restores_both_displaced_voices(tmp_path, make_rig):
    items = build_script(90)
    r = make_rig(items)
    r.feed()
    voice_x, voice_y = sys_voices(items)
    assert len(voice_x) >= 3 and len(voice_y) >= 3
    before = r.fold().assignments
    # C spoke first with no library evidence: its voice took B, the other took C
    assert {before[e] for e in voice_x} == {B} and {before[e] for e in voice_y} == {C}
    count = len(r.ops())
    written = r.pick(voice_x[0], C)
    assert written["op"] == "bind" and len(r.ops()) == count + 1  # one human op
    swapped = r.fold().assignments
    assert {swapped[e] for e in voice_x} == {C} and {swapped[e] for e in voice_y} == {B}
    undo = append_op(
        tmp_path, {"op": "undo", "target_op_id": written["op_id"]}, entries=r.entries
    )
    restored = r.fold()
    assert restored.assignments == before  # every entry of both voices, X and Y
    assert restored.human_entries == frozenset()
    redo = append_op(  # undo of the undo brings the pick and its swap back
        tmp_path, {"op": "undo", "target_op_id": undo["op_id"]}, entries=r.entries
    )
    assert redo["op"] == "undo" and r.fold().assignments == swapped


def test_undo_then_pick_again_and_repicking_a_line_leave_nothing_stale(
    tmp_path, make_rig
):
    items = build_script(90)
    r = make_rig(items)
    r.feed()
    voice_x, voice_y = sys_voices(items)
    before = r.fold().assignments
    first = r.pick(voice_x[0], C)
    swapped = r.fold().assignments
    append_op(
        tmp_path, {"op": "undo", "target_op_id": first["op_id"]}, entries=r.entries
    )
    assert r.fold().assignments == before
    again = r.pick(voice_x[1], C)  # redo the pick from another line of the voice
    assert again["op_id"] != first["op_id"] and r.fold().assignments == swapped
    # picking the first line's voice back to B swaps the pair back, no stale rebind
    back = r.pick(voice_x[0], B)
    assert r.fold().assignments == before
    append_op(
        tmp_path, {"op": "undo", "target_op_id": back["op_id"]}, entries=r.entries
    )
    assert r.fold().assignments == swapped
    append_op(
        tmp_path, {"op": "undo", "target_op_id": again["op_id"]}, entries=r.entries
    )
    assert r.fold().assignments == before
    assert {before[e] for e in voice_x} == {B} and {before[e] for e in voice_y} == {C}


def test_removed_lines_seed_no_pin_and_return_when_the_exclude_is_undone(
    tmp_path, make_rig
):
    r = make_rig(build_script(40) + stray_lines())
    r.feed(41)
    r.pick("line_500", B)  # line-only: the stray vector does not match its cluster
    gone = append_op(
        tmp_path, {"op": "exclude", "entry_id": "line_500"}, entries=r.entries
    )
    regular = {c.key: c.centroid.copy() for c in r.state.roster.clusters["sys"]}
    r.feed(42)  # line_501 would join a pin seeded from line_500
    assert not [c for c in r.state.roster.clusters["sys"] if c.pin]
    assert r.detects()[-1]["cluster"] in regular
    for cluster in r.state.roster.clusters["sys"]:
        assert np.array_equal(cluster.centroid, regular[cluster.key])
    append_op(
        tmp_path, {"op": "undo", "target_op_id": gone["op_id"]}, entries=r.entries
    )
    r.feed(43)  # the exclude is undone: line_500 teaches again, line_502 joins its pin
    assert r.detects()[-1]["cluster"] == "sys:pin:line_500"
    assert r.fold().assignments["line_502"] == B


def test_a_line_that_arrives_removed_opens_no_cluster_and_moves_no_centroid(
    tmp_path, make_rig
):
    voice = lambda n: Item(  # noqa: E731
        f"line_{n}", "sys", "C", "normal", tone(2), words(6), unit(2)
    )
    r = make_rig([*build_script(40), voice(700), voice(701)])
    r.feed(40)
    append_op(tmp_path, {"op": "exclude", "entry_id": "line_700"}, entries=r.entries)
    clusters = r.state.roster.clusters["sys"]
    counts = {c.key: c.count for c in clusters}
    centroids = {c.key: c.centroid.copy() for c in clusters}
    r.feed(41)  # line_700 arrives removed: no detect, no cache entry, no learning
    assert "line_700" not in {o["entry_id"] for o in r.detects()}
    assert "line_700" not in r.state.roster.vectors
    assert {c.key: c.count for c in clusters} == counts
    assert all(np.array_equal(c.centroid, centroids[c.key]) for c in clusters)
    r.feed(42)  # control: the same voice, not removed, adapts its cluster
    assert sum(c.count for c in clusters) == sum(counts.values()) + 1
    assert r.fold().assignments["line_700"] in {A, B, C}

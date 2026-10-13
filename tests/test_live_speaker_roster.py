"""Closed-set roster: journal ops, fold resolution, admission and snapshot.

Members are synthetic: A (mic), B and C (sys). Cluster keys such as
``c:sys:1`` are opaque, exactly as the journal treats them.
"""

from __future__ import annotations

import json
import random
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import scarecrow.live_speaker_labels as labels
from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.live_speaker_labels import (
    LiveSpeakerState,
    append_op,
    fold,
    next_speaker_id,
    read_ops,
    snapshot,
    validate_op,
)
from scarecrow.live_speaker_roster import (
    PROCESSING_REFUSAL,
    check_admission,
    current_members,
    roster_op_from_names,
)
from scarecrow.live_speaker_split import sub_entry_ids
from scarecrow.native_runtime.live_speakers import handle_live_speaker_op
from scarecrow.runtime_protocol import (
    CommandName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeState,
)
from tests.test_native_runtime_live_speakers import _setup_live_session

A, B, C = "ls:1", "ls:2", "ls:3"
MEMBERS = [
    {"id": A, "name": "A", "home": "mic"},
    {"id": B, "name": "B", "home": "sys"},
    {"id": C, "name": "C", "home": "sys"},
]
FIXTURE = Path("tests/fixtures/live_speaker_roster_ops.json")


def roster(members=MEMBERS, op_id="r1"):
    return {"op": "roster", "op_id": op_id, "members": members}


def detect(eid, sid, op_id, cluster=None, name=None):
    op = {
        "op": "detect",
        "op_id": op_id,
        "entry_id": eid,
        "speaker_id": sid,
        "confidence": 0.9,
    }
    if cluster is not None:
        op["cluster"] = cluster
    if name is not None:
        op["name"] = name
    return op


def bind(source, cluster, member, by, op_id, entry_id=None):
    op = {
        "op": "bind",
        "op_id": op_id,
        "source": source,
        "cluster": cluster,
        "member": member,
        "by": by,
    }
    if entry_id is not None:
        op["entry_id"] = entry_id
    return op


def assign(eid, sid, op_id, scope="turn"):
    return {
        "op": "assign",
        "op_id": op_id,
        "entry_id": eid,
        "speaker_id": sid,
        "scope": scope,
    }


def exclude(eid, op_id):
    return {"op": "exclude", "op_id": op_id, "entry_id": eid}


def undo(target, op_id):
    return {"op": "undo", "op_id": op_id, "target_op_id": target}


def label(sid, name, op_id):
    return {"op": "label", "op_id": op_id, "speaker_id": sid, "name": name}


def who(ops, entries):
    return fold(ops, entries).assignments


# ---------------------------------------------------------------- op shapes


def test_fixture_ops_validate_and_keep_their_shape() -> None:
    for raw in json.loads(FIXTURE.read_text(encoding="utf-8")):
        assert validate_op(raw) == raw


@pytest.mark.parametrize(
    "bad",
    [
        {
            "op": "roster",
            "members": [
                {"id": f"ls:{i}", "name": f"N{i}", "home": "any"} for i in range(1, 14)
            ],
        },
        {"op": "roster", "members": [MEMBERS[0], {**MEMBERS[1], "name": "a"}]},
        {"op": "roster", "members": [MEMBERS[0], {**MEMBERS[1], "id": A}]},
        {"op": "roster", "members": [{**MEMBERS[0], "home": "room"}]},
        {"op": "roster", "members": [{**MEMBERS[0], "id": "ls:mic"}]},
        {"op": "roster", "members": [{**MEMBERS[0], "id": "ls:unknown:1"}]},
        {"op": "roster", "members": [{"id": A, "name": "A"}]},
        {"op": "roster", "members": "A"},
        {"op": "roster"},
        {"op": "bind", "source": "sys", "cluster": "c", "member": B, "by": "human"},
        {"op": "bind", "source": "mac", "cluster": "c", "member": B, "by": "auto"},
        {"op": "bind", "source": "sys", "cluster": "c", "member": B, "by": "robot"},
        {"op": "bind", "source": "sys", "cluster": "", "member": B, "by": "auto"},
        {
            "op": "bind",
            "source": "sys",
            "cluster": "c",
            "member": "ls:sys",
            "by": "auto",
        },
        {
            "op": "bind",
            "source": "sys",
            "cluster": "c",
            "member": B,
            "by": "auto",
            "x": 1,
        },
        {"op": "exclude"},
        {"op": "exclude", "entry_id": "e1", "speaker_id": A},
        {
            "op": "detect",
            "entry_id": "e",
            "speaker_id": A,
            "confidence": 1,
            "cluster": "",
        },
    ],
)
def test_malformed_roster_ops_are_rejected(bad) -> None:
    with pytest.raises(ValueError):
        validate_op(bad)


def test_roster_may_be_empty_and_names_are_stripped() -> None:
    assert validate_op({"op": "roster", "members": []})["members"] == []
    op = validate_op(
        {"op": "roster", "members": [{"id": A, "name": "  A ", "home": "mic"}]}
    )
    assert op["members"] == [{"id": A, "name": "A", "home": "mic"}]


def test_roster_op_from_names_allocates_fresh_ids_after_every_named_id() -> None:
    ops = [
        label("ls:4", "B", "l1"),  # a labeled speaker with a roster-equal name
        roster([{"id": "ls:7", "name": "Old", "home": "any"}], "r0"),
        bind("sys", "c", "ls:9", "auto", "b0"),
    ]
    assert next_speaker_id(ops) == "ls:10"
    op = roster_op_from_names([("A", "mic"), ("B", "sys"), ("C", "any")], ops)
    assert op["members"] == [
        {"id": "ls:10", "name": "A", "home": "mic"},
        {"id": "ls:11", "name": "B", "home": "sys"},
        {"id": "ls:12", "name": "C", "home": "any"},
    ]
    assert roster_op_from_names([], ops) == {"op": "roster", "members": []}
    with pytest.raises(ValueError):
        roster_op_from_names([("A", "mic"), ("a", "sys")], ops)


# ------------------------------------------------------------ fold: ladder


def test_resolution_ladder_each_rung_beats_the_one_below() -> None:
    entries = [("x", "sys")]
    pre = detect("x", "ls:9", "d0", name="C")  # pre-roster library name
    assert who([roster()], entries)["x"] == B  # source prior: first sys member
    assert who([pre, roster()], entries)["x"] == C  # name match
    base = [pre, roster(), detect("x", A, "d1", cluster="c")]
    auto = [*base, bind("sys", "c", B, "auto", "b1")]
    human = [*auto, bind("sys", "c", C, "human", "b2", "x")]
    later_auto = [*human, bind("sys", "c", A, "auto", "b3")]
    pinned = [*later_auto, assign("x", A, "a1")]
    cases = [(base, A), (auto, B), (human, C), (later_auto, C), (pinned, A)]
    for ops, expected in cases:
        assert who(ops, entries)["x"] == expected


def test_latest_bind_of_a_kind_wins_and_stale_members_are_ignored() -> None:
    entries = [("x", "sys")]
    ops = [
        roster(),
        detect("x", A, "d1", cluster="c"),
        bind("sys", "c", B, "auto", "b1"),
        bind("sys", "c", C, "auto", "b2"),
        bind("sys", "c", "ls:99", "auto", "b3"),
    ]
    assert who(ops, entries)["x"] == C
    # a bind keyed to another source never applies to this entry
    ops = [
        roster(),
        detect("x", A, "d1", cluster="c"),
        bind("mic", "c", B, "auto", "b"),
    ]
    assert who(ops, entries)["x"] == A


def test_unattributable_lines_inherit_then_fall_back_to_the_source_prior() -> None:
    entries = [
        ("m0", "mic"),
        ("s0", "sys"),
        ("s1", "sys"),
        ("m1", "mic"),
        ("s2", "sys"),
    ]
    ops = [roster(), detect("s0", C, "d1")]
    got = who(ops, entries)
    assert got == {"m0": A, "s0": C, "s1": C, "m1": A, "s2": C}
    assert who([roster()], entries) == {"m0": A, "s0": B, "s1": B, "m1": A, "s2": B}


@pytest.mark.parametrize(
    ("members", "mic", "sys"),
    [
        ([("A", "any"), ("B", "any")], "ls:1", "ls:2"),
        ([("A", "sys"), ("B", "mic")], "ls:2", "ls:1"),
        ([("A", "any"), ("B", "sys"), ("C", "mic")], "ls:3", "ls:2"),
        ([("A", "mic")], "ls:1", "ls:1"),
    ],
)
def test_source_priors(members, mic, sys) -> None:
    op = roster_op_from_names(members, [])
    entries = [("m", "mic"), ("s", "sys")]
    state = fold([op], entries)
    assert state.roster_prior == {"mic": mic, "sys": sys}
    assert state.assignments == {"m": mic, "s": sys}


def test_roster_detect_bypasses_the_open_set_confirmation_gate() -> None:
    entries = [("e1", "sys"), ("e2", "sys")]
    pre = [
        detect("e1", "ls:9", "d0"),
        label("ls:9", "Zed", "l1"),
        detect("e1", B, "d1"),
    ]
    # open-set: a line detected before its speaker was named keeps that speaker
    assert who(pre, entries)["e1"] == "ls:9"
    got = who([*pre, roster()], entries)
    assert got["e1"] == B
    assert got["e2"] == B  # nothing else known: inherits, then source prior


def test_pre_roster_speakers_map_to_members_by_casefolded_name() -> None:
    entries = [("m", "mic"), ("m2", "mic"), ("s1", "sys"), ("s3", "sys")]
    pre = [
        label("ls:sys", "c", "l1"),
        detect("m2", "ls:7", "d1", name="b"),
        assign("s3", "ls:8", "a1"),
        label("ls:8", "A", "l2"),
    ]
    state = fold([*pre, roster()], entries)
    assert state.assignments == {"m": A, "m2": B, "s1": C, "s3": A}
    assert state.human_entries == frozenset()  # display mapping, not a human pick
    assert list(state.speakers) == [A, B, C]


def test_superseded_member_ids_resolve_by_name_through_a_new_roster() -> None:
    entries = [("m", "mic"), ("s1", "sys"), ("s2", "sys")]
    new = [
        {"id": "ls:4", "name": "a", "home": "mic"},
        {"id": "ls:5", "name": "B", "home": "sys"},
        {"id": "ls:6", "name": "D", "home": "sys"},
    ]
    ops = [
        roster(),
        detect("s1", C, "d1", cluster="c:sys:1"),
        detect("s2", B, "d2", cluster="c:sys:2"),
        bind("sys", "c:sys:2", B, "auto", "b1"),
        assign("m", C, "a1"),
        roster(new, "r2"),
    ]
    # C left the roster: its evidence (detect, assign) falls through the ladder.
    assert who(ops, entries) == {"m": "ls:4", "s1": "ls:5", "s2": "ls:5"}
    # B stays addressable under its new id; undoing r2 restores the first roster
    assert who([*ops, undo("r2", "u1")], entries) == {"m": C, "s1": C, "s2": B}


# --------------------------------------------------- fold: shape and scale


def test_roster_speakers_are_exactly_the_members_in_order() -> None:
    entries = [("m", "mic"), ("s", "sys")]
    ops = [detect("s", "ls:unknown:s", "d1", name="Q"), roster()]
    state = fold(ops, entries)
    assert list(state.speakers) == [A, B, C]
    assert list(state.speakers.values()) == [
        {
            "name": m["name"],
            "human": False,
            "color_index": index,
            "default": False,
            "provisional": False,
            "roster": True,
        }
        for index, m in enumerate(MEMBERS)
    ]
    assert state.roster == tuple({**m, "color_index": i} for i, m in enumerate(MEMBERS))
    assert state.splits == {}


def test_one_bind_relabels_every_entry_of_a_cluster_at_scale() -> None:
    entries = [(f"e{i}", "mic" if i % 4 == 0 else "sys") for i in range(320)]
    clusters = {}
    ops = [roster()]
    for i, (eid, source) in enumerate(entries):
        if source == "sys":
            clusters[eid] = f"c:sys:{1 + i % 2}"
            ops.append(detect(eid, B, f"d{i}", cluster=clusters[eid]))
        if i == 150:  # the bind lands mid-journal, between the detects
            ops.append(bind("sys", "c:sys:2", C, "auto", "b1"))
    got = who(ops, entries)
    for eid, source in entries:
        expected = A if source == "mic" else (C if clusters[eid] == "c:sys:2" else B)
        assert got[eid] == expected
    pick = next(eid for eid, c in clusters.items() if c == "c:sys:2")
    ops.append(bind("sys", "c:sys:1", C, "human", "b2", pick))
    state = fold(ops, entries)
    assert {s for e, s in state.assignments.items() if clusters.get(e)} == {C}
    assert state.human_entries == frozenset()  # pick is not in cluster 1's entries
    ops.append(undo("b2", "u2"))
    assert who(ops, entries) == got


def test_split_ops_fold_while_a_roster_is_active() -> None:
    entries = [("e0", "mic"), ("e1", "mic")]
    pre = [
        {"op": "split", "op_id": "s1", "entry_id": "e0", "at_words": [2]},
        assign("e0~1", "ls:7", "a1"),
    ]
    assert fold(pre, entries).splits == {"e0": (2,)}
    active = [*pre, roster()]
    state = fold(active, entries)
    assert state.splits == {"e0": (2,)}
    assert state.assignments == {"e0~1": A, "e0~2": A, "e1": A}
    assert snapshot(state)["splits"] == {"e0": [2]}
    assert fold([*active, exclude("e0", "x")], entries).excluded == (
        "e0",
        "e0~1",
        "e0~2",
    )
    rejoined = fold(
        [*active, {"op": "unsplit", "op_id": "u1", "entry_id": "e0"}], entries
    )
    assert rejoined.splits == {} and rejoined.assignments == {"e0": A, "e1": A}
    assert fold([*active, undo("u1", "u2")], entries) == state
    assert fold([*active, undo("r1", "u")], entries) == fold(pre, entries)


# ----------------------------------------------------------- provenance


@pytest.mark.parametrize("case", ["detect", "auto_bind", "human_bind", "line_assign"])
def test_provenance_is_decided_per_entry(case) -> None:
    entries = [("e0", "mic")] + [(f"e{i}", "sys") for i in range(1, 5)]
    ops = [roster()] + [
        detect(f"e{i}", B, f"d{i}", cluster="c:sys:1") for i in range(1, 4)
    ]
    ops.append(detect("e4", B, "d4", cluster="c:sys:2"))
    if case == "auto_bind":
        ops.append(bind("sys", "c:sys:1", C, "auto", "b"))
    elif case == "human_bind":
        ops.append(bind("sys", "c:sys:1", C, "human", "b", "e2"))
    elif case == "line_assign":
        ops.append(assign("e2", C, "a"))
    state = fold(ops, entries)
    relabeled = {"detect": B, "auto_bind": C, "human_bind": C, "line_assign": B}[case]
    assert [state.assignments[f"e{i}"] for i in (1, 2, 3)] == [
        relabeled,
        C if case == "line_assign" else relabeled,
        relabeled,
    ]
    assert state.human_entries == (
        frozenset({"e2"}) if case in {"human_bind", "line_assign"} else frozenset()
    )
    assert not any(info["human"] for info in state.speakers.values())


def test_a_superseded_human_bind_entry_is_no_longer_human() -> None:
    entries = [("e1", "sys"), ("e2", "sys")]
    ops = [roster()] + [detect(e, B, f"d{e}", cluster="c") for e, _ in entries]
    ops += [
        bind("sys", "c", C, "human", "b1", "e1"),
        bind("sys", "c", A, "human", "b2", "e2"),
    ]
    state = fold(ops, entries)
    assert state.assignments == {"e1": A, "e2": A}
    assert state.human_entries == frozenset({"e2"})
    # a line-only pick on the same entry stays human and wins over the cluster
    state = fold([*ops, assign("e1", B, "a1")], entries)
    assert state.assignments == {"e1": B, "e2": A}
    assert state.human_entries == frozenset({"e1", "e2"})


def test_open_set_fold_has_no_roster_state() -> None:
    entries = [("e1", "sys")]
    state = fold([assign("e1", "ls:7", "a1")], entries)
    assert (state.roster, state.roster_prior, state.human_entries) == (
        (),
        {},
        frozenset(),
    )


# ------------------------------------------------------ exclude and undo


def test_exclude_hides_a_line_and_undo_reverses_it_in_both_modes() -> None:
    entries = [("e1", "sys"), ("e2", "sys")]
    for pre in ([], [roster()]):
        ops = [*pre, exclude("e1", "x1"), exclude("e2", "x2")]
        assert fold(ops, entries).excluded == ("e1", "e2")
        assert fold([*ops, undo("x1", "u1")], entries).excluded == ("e2",)
        assert fold([*ops, undo("x1", "u1"), undo("u1", "u2")], entries).excluded == (
            "e1",
            "e2",
        )
        assert snapshot(fold(ops, entries))["excluded"] == ["e1", "e2"]
    assert "excluded" not in snapshot(fold([], entries))


def test_exclude_covers_split_children_in_open_set() -> None:
    entries = [("e1", "mic")]
    ops = [
        {"op": "split", "op_id": "s1", "entry_id": "e1", "at_words": [2]},
        exclude("e1", "x1"),
    ]
    assert fold(ops, entries).excluded == ("e1", "e1~1", "e1~2")


def test_an_excluded_line_does_not_feed_inheritance() -> None:
    entries = [("s1", "sys"), ("s2", "sys")]
    ops = [roster(), detect("s1", C, "d1")]
    assert who(ops, entries) == {"s1": C, "s2": C}
    got = who([*ops, exclude("s1", "x1")], entries)
    assert got == {"s1": C, "s2": B}  # hidden, still resolved, but s2 uses the prior


# ----------------------------------------------- undo is inert and exact


def test_undoing_the_roster_matches_a_journal_without_it() -> None:
    entries = [(f"e{i}", "mic" if i % 3 == 0 else "sys") for i in range(30)]
    base = [
        label("ls:sys", "Zed", "l0"),
        detect("e1", "ls:5", "d0", name="B"),
        detect("e2", B, "d1", cluster="c:sys:1"),
        bind("sys", "c:sys:1", C, "auto", "b0"),
        exclude("e4", "x0"),
    ]
    with_roster = [*base[:2], roster(), *base[2:], undo("r1", "u1")]
    assert fold(with_roster, entries) == fold(base, entries)
    assert snapshot(fold(with_roster, entries)) == snapshot(fold(base, entries))
    empty = [*base[:2], {"op": "roster", "op_id": "r1", "members": []}, *base[2:]]
    assert fold(empty, entries) == fold(base, entries)
    assert current_members(with_roster) == []


# ------------------------------------------------------- property test


def random_journal(seed):
    rng = random.Random(seed)
    entries = [(f"e{i}", rng.choice(("mic", "sys"))) for i in range(rng.randint(5, 60))]
    fresh = iter(range(20, 1000))
    seen_members = list(range(1, 5))
    names = ["A", "B", "C", "D"]

    def new_roster(op_id):
        count = rng.choice([0, 1, 2, 3, 3, 4])
        ids = [f"ls:{next(fresh)}" for _ in range(count)]
        seen_members.extend(int(i[3:]) for i in ids)
        picked = rng.sample(names, count)
        homes = [rng.choice(("mic", "sys", "any")) for _ in ids]
        members = [
            {"id": i, "name": n, "home": h}
            for i, n, h in zip(ids, picked, homes, strict=True)
        ]
        return {"op": "roster", "op_id": op_id, "members": members}

    def speaker():
        return rng.choice([f"ls:{n}" for n in seen_members] + ["ls:mic", "ls:sys"])

    ops: list[dict] = []
    for n in range(rng.randint(3, 50)):
        op_id, kind = f"o{n}", rng.random()
        eid = rng.choice([e for e, _ in entries] + ["ghost"])
        source = rng.choice(("mic", "sys"))
        cluster = f"c:{source}:{rng.randint(1, 3)}"
        if kind < 0.3:
            op = detect(
                eid,
                speaker(),
                op_id,
                rng.choice([None, cluster]),
                rng.choice([None, "A", "b"]),
            )
        elif kind < 0.45:
            by = rng.choice(("auto", "human"))
            op = bind(
                source, cluster, speaker(), by, op_id, eid if by == "human" else None
            )
        elif kind < 0.6:
            op = assign(eid, speaker(), op_id, rng.choice(("turn", "following")))
        elif kind < 0.7:
            op = exclude(eid, op_id)
        elif kind < 0.8 and ops:
            op = undo(rng.choice(ops)["op_id"], op_id)
        elif kind < 0.85:
            op = label(
                rng.choice(("ls:sys", "ls:mic", speaker())),
                rng.choice([*names, "Zed"]),
                op_id,
            )
        elif kind < 0.9:
            op = new_roster(op_id)
        else:
            op = {"op": "split", "op_id": op_id, "entry_id": eid, "at_words": [2]}
        ops.append(op)
    ops.insert(rng.randint(0, len(ops)), new_roster("first"))
    return ops, entries


@pytest.mark.parametrize("seed", range(250))
def test_every_entry_resolves_to_a_member_under_random_journals(seed) -> None:
    ops, entries = random_journal(seed)
    state = fold(ops, entries)
    assert fold(ops, entries) == state
    members = current_members(ops)
    snap = snapshot(state)
    json.dumps(snap)
    if not members:
        assert state.roster == () and state.human_entries == frozenset()
        return
    ids = [m["id"] for m in members]
    expected_entries = {
        child
        for entry_id, _ in entries
        if entry_id in state.splits
        for child in sub_entry_ids(entry_id, state.splits[entry_id])
    }
    expected_entries.update(
        entry_id for entry_id, _ in entries if entry_id not in state.splits
    )
    assert set(state.assignments) == expected_entries
    assert set(state.assignments.values()) <= set(ids)
    assert list(state.speakers) == ids
    assert all(info["roster"] for info in state.speakers.values())
    assert state.human_entries <= set(state.assignments)
    assert snap["splits"] == {
        entry_id: list(indexes) for entry_id, indexes in state.splits.items()
    }
    assert [m["id"] for m in snap["roster"]] == ids
    assert snap["roster_prior"] == state.roster_prior


@pytest.mark.parametrize("seed", range(60))
def test_roster_then_undo_is_inert_under_random_journals(seed) -> None:
    ops, entries = random_journal(seed)
    bare = [op for op in ops if op["op_id"] != "first"]
    at = random.Random(seed).randint(0, len(bare))
    first = next(op for op in ops if op["op_id"] == "first")
    wrapped = [*bare[:at], first, *bare[at:], undo("first", "undo-first")]
    assert fold(wrapped, entries) == fold(bare, entries)


# ----------------------------------------------------------- admission


def _journal(tmp_path):
    return (tmp_path / labels.JOURNAL_FILENAME).read_bytes()


def test_closed_set_admission(tmp_path) -> None:
    entries = [("line_0", "mic"), ("line_1", "sys"), ("line_2", "sys")]
    first = append_op(
        tmp_path,
        roster_op_from_names([("A", "mic"), ("B", "sys")], []),
        entries=entries,
    )
    assert [m["id"] for m in first["members"]] == ["ls:1", "ls:2"]
    before = _journal(tmp_path)
    bad_ops = [
        {"op": "label", "speaker_id": "ls:1", "name": "Zed"},
        {"op": "merge", "from_speaker_id": "ls:1", "into_speaker_id": "ls:2"},
        {"op": "unsplit", "entry_id": "line_1"},
        {"op": "assign", "entry_id": "line_0", "speaker_id": "ls:mic", "scope": "turn"},
        {"op": "assign", "entry_id": "line_0", "speaker_id": "ls:7", "scope": "turn"},
        {"op": "bind", "source": "sys", "cluster": "c", "member": "ls:7", "by": "auto"},
        {"op": "bind", "source": "sys", "cluster": "c", "member": B, "by": "human"},
        {
            "op": "bind",
            "source": "sys",
            "cluster": "c",
            "member": B,
            "by": "human",
            "entry_id": "nope",
        },
        {"op": "exclude", "entry_id": "nope"},
        roster_op_from_names([("A", "mic")], []),  # ls:1 is not fresh
    ]
    for op in bad_ops:
        with pytest.raises(ValueError):
            append_op(tmp_path, op, entries=entries)
        assert _journal(tmp_path) == before
    for create in (
        {"op": "assign", "entry_id": "line_0", "scope": "turn"},
        {"op": "detect", "entry_id": "line_0", "confidence": 1.0},
    ):
        with pytest.raises(ValueError, match="roster is active"):
            append_op(tmp_path, create, entries=entries, create_new=True)
    assert _journal(tmp_path) == before

    good_ops = [
        {"op": "split", "entry_id": "line_1", "at_words": [2]},
        {"op": "unsplit", "entry_id": "line_1"},
        {"op": "assign", "entry_id": "line_0", "speaker_id": B, "scope": "following"},
        {
            "op": "detect",
            "entry_id": "line_1",
            "speaker_id": B,
            "confidence": 0.8,
            "cluster": "c:sys:1",
        },
        {
            "op": "bind",
            "source": "sys",
            "cluster": "c:sys:1",
            "member": A,
            "by": "auto",
        },
        {
            "op": "bind",
            "source": "sys",
            "cluster": "c:sys:1",
            "member": B,
            "by": "human",
            "entry_id": "line_1",
        },
        {"op": "exclude", "entry_id": "line_2"},
    ]
    for op in good_ops:
        append_op(tmp_path, op, entries=entries)
    ops, skipped = read_ops(tmp_path)
    assert skipped == 0
    state = fold(ops, entries)
    assert state.assignments == {"line_0": B, "line_1": B, "line_2": B}
    assert state.excluded == ("line_2",)
    assert state.human_entries == frozenset({"line_0", "line_1"})


def test_roster_replacement_and_return_to_open_set(tmp_path) -> None:
    entries = [("line_0", "mic"), ("line_1", "sys")]
    first = append_op(
        tmp_path,
        roster_op_from_names([("A", "mic"), ("B", "sys")], []),
        entries=entries,
    )
    ops, _ = read_ops(tmp_path)
    second = append_op(
        tmp_path,
        roster_op_from_names([("B", "sys"), ("C", "any")], ops),
        entries=entries,
    )
    assert [m["id"] for m in second["members"]] == ["ls:3", "ls:4"]
    with pytest.raises(ValueError, match="current roster member"):
        stale = {"op": "bind", "source": "sys", "cluster": "c", "member": "ls:2"}
        append_op(tmp_path, {**stale, "by": "auto"}, entries=entries)
    append_op(
        tmp_path,
        {"op": "bind", "source": "sys", "cluster": "c", "member": "ls:3", "by": "auto"},
        entries=entries,
    )
    append_op(
        tmp_path, {"op": "undo", "target_op_id": second["op_id"]}, entries=entries
    )
    append_op(tmp_path, {"op": "undo", "target_op_id": first["op_id"]}, entries=entries)
    assert current_members(read_ops(tmp_path)[0]) == []
    append_op(
        tmp_path,
        {"op": "label", "speaker_id": "ls:mic", "name": "Zed"},
        entries=entries,
    )
    ops, _ = read_ops(tmp_path)
    state = fold(ops, entries)
    assert state.speakers["ls:mic"]["name"] == "Zed" and state.roster == ()
    empty = append_op(tmp_path, {"op": "roster", "members": []}, entries=entries)
    assert empty["members"] == []


# ------------------------------------------------------------ snapshot


def test_snapshot_carries_untruncated_roster_facts() -> None:
    entries = [(f"e{i}", "mic" if i % 2 == 0 else "sys") for i in range(400)]
    ops = [roster(), exclude("e3", "x1"), exclude("e9", "x2")]
    state = fold(ops, entries)
    full = snapshot(state)
    assert full["roster"] == [
        {"id": A, "name": "A", "home": "mic", "color_index": 0},
        {"id": B, "name": "B", "home": "sys", "color_index": 1},
        {"id": C, "name": "C", "home": "sys", "color_index": 2},
    ]
    assert full["roster_prior"] == {"mic": A, "sys": B}
    assert full["excluded"] == ["e3", "e9"]
    assert all(s["roster"] is True for s in full["speakers"])
    tight = snapshot(state, max_bytes=2000)
    assert tight["truncated"] is True and 0 < len(tight["assignments"]) < 400
    assert len(json.dumps(tight, separators=(",", ":")).encode()) <= 2000
    for key in ("roster", "roster_prior", "excluded"):
        assert tight[key] == full[key]
    plain = snapshot(fold([], entries))
    assert not {"roster", "roster_prior", "excluded"} & set(plain)


def test_runtime_snapshot_keeps_roster_state_when_the_journal_has_a_bad_line(
    tmp_path,
) -> None:
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=4)
    try:
        (session_dir / labels.JOURNAL_FILENAME).write_text('{"op":"detect", "x"\n')
        members = MEMBERS[:2]
        payload = handle_live_speaker_op(
            coordinator, {"op": "roster", "members": members}
        )
        assert payload["notices"] == 1
        assert [m["id"] for m in payload["roster"]] == [A, B]
        assert [s["id"] for s in payload["speakers"]] == [A, B]
        done = handle_live_speaker_op(
            coordinator, {"op": "exclude", "entry_id": "line_1"}
        )
        assert done["excluded"] == ["line_1"] and done["roster_prior"] == {
            "mic": A,
            "sys": B,
        }
        rejected = coordinator.dispatch(
            RuntimeCommand(
                name=CommandName.LIVE_SPEAKER_OP,
                request_id="r",
                payload={"op": "label", "speaker_id": A, "name": "Zed"},
            )
        )
        assert rejected.ok is False and "roster is active" in rejected.error
    finally:
        coordinator.shutdown()


def test_state_defaults_keep_existing_constructors_valid() -> None:
    state = LiveSpeakerState(speakers={}, assignments={})
    assert state.roster == () and state.excluded == () and state.roster_prior == {}


@pytest.mark.parametrize(
    "op",
    [roster(), {"op": "exclude", "entry_id": "line_1"}, {"op": "label", "name": "Z"}],
)
def test_speaker_ops_during_processing_are_refused_by_admission(op) -> None:
    with pytest.raises(ValueError) as refused:
        check_admission(op, fold([], []), [], processing=True)
    processing = SimpleNamespace(_lock=threading.Lock(), _state=RuntimeState.PROCESSING)
    with pytest.raises(RuntimeCommandError) as error:
        handle_live_speaker_op(processing, op)
    assert str(refused.value) == str(error.value) == PROCESSING_REFUSAL
    assert error.value.code is RuntimeErrorCode.INVALID_STATE

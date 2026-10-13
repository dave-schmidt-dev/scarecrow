"""Model-free bounded split novelty and protected promotion regressions."""

import queue

import numpy as np

from scarecrow.live_speaker_detection import (
    MAX_CLUSTERS_PER_SOURCE,
    LiveSpeakerDetector,
    _Cluster,
    _Session,
)
from scarecrow.live_speaker_labels import append_op, fold, read_ops
from scarecrow.live_speaker_provisional import (
    MAX_PROVISIONAL_PER_SOURCE,
    ProvisionalPool,
)


def vector(n):
    return np.eye(32)[n]


def setup(tmp_path):
    state = _Session(tmp_path, queue.Queue())
    state.entry_sources = {"a": "mic", "b": "mic", "c": "mic"}
    detector = LiveSpeakerDetector(library_loader=lambda: None)
    detector._session = state
    for parent in ["a", "b", "c"]:
        append_op(
            tmp_path,
            {"op": "split", "entry_id": parent, "at_words": [1]},
            entries=list(state.entry_sources.items()),
        )
    return detector, state


def test_same_parent_fragments_do_not_corroborate_and_pending_promotes_at_three(
    tmp_path,
):
    detector, state = setup(tmp_path)
    detector._emit_detect(state, "a~1", "mic", vector(0), parent="a")
    detector._emit_detect(state, "a~2", "mic", vector(0), parent="a")
    ops = read_ops(tmp_path)[0]
    detected = [o for o in ops if o["op"] == "detect"]
    assert len({o["speaker_id"] for o in detected}) == 2
    assert all(o["speaker_id"].startswith("ls:unknown:") for o in detected)
    unidentified = fold(ops, [(p, "mic") for p in ["a", "b", "c"]])
    assert all(o["speaker_id"] not in unidentified.speakers for o in detected)
    assert not state.clusters["mic"]
    detector._emit_detect(state, "b~1", "mic", vector(0), parent="b")
    pending_ops = read_ops(tmp_path)[0]
    pending = fold(pending_ops, [(p, "mic") for p in ["a", "b", "c"]])
    sid = pending.assignments["a~1"]
    assert pending.assignments["a~2"] == pending.assignments["b~1"] == sid
    assert pending.speakers[sid]["name"] == "Speaker 1"
    assert pending.speakers[sid]["default"] is True
    assert pending.speakers[sid]["provisional"] is True
    assert not state.clusters["mic"]
    detector._emit_detect(state, "c~1", "mic", vector(0), parent="c")
    promoted = read_ops(tmp_path)[0]
    assert sum(o.get("promotion") is True for o in promoted) == 1
    assert not fold(promoted, [(p, "mic") for p in ["a", "b", "c"]]).speakers[sid][
        "provisional"
    ]
    assert len(state.clusters["mic"]) == 1
    assert not state.provisional.sources["mic"]


def test_confirmed_threshold_match_wins_and_caps_never_force_join(tmp_path):
    detector, state = setup(tmp_path)
    existing = append_op(
        tmp_path,
        {"op": "detect", "entry_id": "c~1", "confidence": 1},
        entries=list(state.entry_sources.items()),
        create_new=True,
    )["speaker_id"]
    state.clusters["mic"] = [_Cluster(vector(0), speaker_id=existing)]
    state.provisional.observe("mic", "a", "a~2", vector(0), 0.55)
    detector._emit_detect(state, "b~1", "mic", vector(0), parent="b")
    assert read_ops(tmp_path)[0][-1]["speaker_id"] == existing
    assert len(state.provisional.sources["mic"]) == 1
    state.clusters["mic"] = [
        _Cluster(vector(n)) for n in range(MAX_CLUSTERS_PER_SOURCE)
    ]
    detector._emit_detect(state, "b~2", "mic", vector(20), parent="b")
    unknown = read_ops(tmp_path)[0][-1]["speaker_id"]
    assert unknown.startswith("ls:unknown:")
    # Even after distinct persisted turns stabilize and confirm this voice, a
    # full confirmed-cluster table must leave it numbered but provisional.
    state.entry_sources["d"] = "mic"
    append_op(
        tmp_path,
        {"op": "split", "entry_id": "d", "at_words": [1]},
        entries=list(state.entry_sources.items()),
    )
    detector._emit_detect(state, "c~1", "mic", vector(20), parent="c")
    stable = read_ops(tmp_path)[0][-1]
    assert stable["speaker_id"].startswith("ls:")
    assert stable["speaker_id"] != unknown
    assert stable["provisional"] is True
    detector._emit_detect(state, "d~1", "mic", vector(20), parent="d")
    capacity_blocked = read_ops(tmp_path)[0][-1]
    assert capacity_blocked["speaker_id"] == stable["speaker_id"]
    assert capacity_blocked["provisional"] is True
    assert "promotion" not in capacity_blocked
    assert len(state.clusters["mic"]) == MAX_CLUSTERS_PER_SOURCE
    pool = ProvisionalPool()
    for n in range(MAX_PROVISIONAL_PER_SOURCE):
        assert pool.observe("mic", "a", str(n), vector(n), 0.55)[0] is not None
    assert pool.observe("mic", "other", "outlier", vector(20), 0.55)[0] is None
    assert len(pool.sources["mic"]) == MAX_PROVISIONAL_PER_SOURCE


def test_promotion_backfill_respects_following_and_label_but_allows_named_target():
    entries = [("a", "mic"), ("b", "mic"), ("c", "mic")]
    ops = [
        {
            "op": "detect",
            "op_id": "d",
            "entry_id": "a",
            "speaker_id": "ls:1",
            "confidence": 0.55,
            "provisional": True,
        },
        {
            "op": "assign",
            "op_id": "h",
            "entry_id": "a",
            "speaker_id": "ls:2",
            "scope": "following",
        },
        {"op": "label", "op_id": "l", "speaker_id": "ls:3", "name": "Leo"},
        {
            "op": "detect",
            "op_id": "p",
            "entry_id": "b",
            "speaker_id": "ls:3",
            "confidence": 1,
            "promotion": True,
        },
    ]
    state = fold(ops, entries)
    assert state.assignments["a"] == state.assignments["b"] == "ls:2"
    ordinary = fold(
        [
            *ops,
            {
                "op": "detect",
                "op_id": "o",
                "entry_id": "c",
                "speaker_id": "ls:4",
                "confidence": 1,
            },
        ],
        entries,
    )
    assert ordinary.assignments["c"] == "ls:4"
    named = fold([ops[0], ops[2], {**ops[3], "entry_id": "b"}], entries)
    assert named.assignments["b"] == "ls:3"
    assert named.assignments["c"] == "ls:1"  # Promotion is strictly entry-local.
    assert named.speakers["ls:3"]["name"] == "Leo"

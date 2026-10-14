"""Roster-mode short-reply grouping and atomic split publication tests."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import numpy as np
import pytest

import scarecrow.live_speaker_reply_detection as reply_detection
import scarecrow.live_speaker_roster_split_detection as midline_detection
from scarecrow.live_speaker_labels import append_op, append_ops, fold, read_ops
from scarecrow.live_speaker_reply_split import (
    REPLY_JOIN,
    REPLY_MARGIN,
    at_words_for,
    candidate_groups,
    reply_parts,
)
from scarecrow.live_speaker_roster import check_admission
from tests._live_speaker_roster_rig import (  # noqa: F401 - shared fixture
    B,
    C,
    Item,
    Rig,
    _make_rig,
)
from tests.test_live_speaker_detection import RATE, tone, unit


def reply_words():
    return [
        (0.2, 0.8, "edge"),
        (1.0, 1.4, "we"),
        (1.5, 1.9, "should"),
        (2.0, 2.4, "go"),
        (2.5, 2.9, "now"),
        (3.1, 3.7, "right"),
    ]


def make_items(*, placeholder=False, split_line=True):
    seed_words = [
        (0.2, 0.55, "a"),
        (0.65, 1.0, "clear"),
        (1.1, 1.45, "line"),
    ]
    plain_words = [
        (0.2, 0.55, "plain"),
        (0.65, 1.0, "single"),
        (1.1, 1.45, "voice"),
    ]
    items = [
        Item("seed_a", "sys", "B", "normal", tone(2), seed_words, unit(0)),
        Item("seed_b", "sys", "C", "normal", tone(2), seed_words, unit(1)),
    ]
    if placeholder:
        items.append(Item("seed_p", "sys", "P", "normal", tone(2), None, unit(2)))
    items.append(
        Item(
            "mixed",
            "sys",
            "B",
            "normal",
            tone(4 if split_line else 2.5),
            reply_words() if split_line else plain_words,
            unit(0),
        )
    )
    return items


def long_midline_items(*, parent_vector=None):
    items = make_items()
    line_words = [
        (index * 0.25, index * 0.25 + 0.2, f"w{index}") for index in range(32)
    ]
    items[-1] = Item("mixed", "sys", "B", "normal", tone(8), line_words, parent_vector)
    return items


def prepare_long_midline(make_rig):
    rig = make_rig(long_midline_items())
    rig.feed(upto=2)
    return rig


def test_candidate_groups_keep_edges_first_and_make_interior_boundaries():
    words = reply_words()
    groups = candidate_groups(words, 4.0)
    assert groups == [(0, 1), (5, 6), (1, 5)]
    assert at_words_for([(5, 6)], len(words)) == [5]
    assert candidate_groups(words, float("nan")) == []
    assert candidate_groups([(0.0, float("inf"), "bad")], 4.0) == []


def test_reply_rule_uses_inclusive_join_and_margin_bars():
    line = SimpleNamespace(key="line", centroid=np.array([1.0, 0.0, 0.0]))
    other = SimpleNamespace(key="other", centroid=np.array([0.0, 1.0, 0.0]))
    vector = np.array(
        [
            REPLY_JOIN - REPLY_MARGIN,
            REPLY_JOIN,
            np.sqrt(1 - (REPLY_JOIN - REPLY_MARGIN) ** 2 - REPLY_JOIN**2),
        ]
    )
    assert reply_parts({(2, 3): vector}, line, [line, other]) == [((2, 3), other)]
    below_join = np.array(
        [0.0, REPLY_JOIN - 0.01, np.sqrt(1 - (REPLY_JOIN - 0.01) ** 2)]
    )
    assert reply_parts({(2, 3): below_join}, line, [line, other]) == []
    below_margin = np.array([0.06, REPLY_JOIN, np.sqrt(1 - 0.06**2 - REPLY_JOIN**2)])
    assert reply_parts({(2, 3): below_margin}, line, [line, other]) == []


@pytest.mark.parametrize("placeholder", [False, True])
def test_roster_reply_splits_only_the_matching_group_without_learning(
    tmp_path, make_rig, placeholder
):
    rig = make_rig(make_items(placeholder=placeholder))
    seed_count = 3 if placeholder else 2
    rig.feed(upto=seed_count)
    reply_owner_vector = unit(2) if placeholder else unit(1)
    rig.embedder.vectors.clear()  # flat probes, parent vector, then reply groups
    rig.embedder.vectors.extend(
        [unit(0)] * 4 + [unit(0), unit(0), reply_owner_vector, unit(0)]
    )
    rig.feed()

    state = rig.fold()
    assert state.splits == {"mixed": (5,)}
    child = "mixed~2"
    expected_owner = "ls:voice:sys:3" if placeholder else C
    assert state.assignments[child] == expected_owner
    reply_cache = rig.state.roster.vectors[child]
    assert not reply_cache.reliable
    assert len(rig.state.roster.clusters["sys"]) == (3 if placeholder else 2)
    assert [cluster.count for cluster in rig.state.roster.clusters["sys"]] == (
        [2, 1, 1] if placeholder else [2, 1]
    )
    assert any(window == int(0.6 * RATE) for window in rig.embedder.windows)
    assert rig.state.job_ids == ["mixed~1", "mixed~2"]
    assert rig.state.covered.issuperset(rig.state.job_ids)
    assert "mixed" not in rig.state.covered
    assert set(rig.state.entry_sources) == {item.entry_id for item in rig.items}


def test_same_voice_groups_stay_whole_and_do_not_open_clusters(make_rig):
    rig = make_rig(make_items())
    rig.feed(upto=2)
    rig.embedder.vectors.clear()
    rig.embedder.vectors.extend([unit(0)] * 8)
    rig.feed()
    assert not rig.fold().splits
    assert len(rig.state.roster.clusters["sys"]) == 2


def test_long_roster_midline_new_voice_uses_closed_roster_placeholder(make_rig):
    rig = prepare_long_midline(make_rig)
    a, b = unit(0), unit(2)
    mixed = (a + b) / np.sqrt(2.0)
    rig.embedder.vectors.extend([a, a, a, a, mixed, b, b, b, b, a, b])

    rig.feed()

    state = rig.fold()
    assert state.splits["mixed"] == (15,)
    assert state.assignments["mixed~1"] == B
    assert state.assignments["mixed~2"] == "ls:voice:sys:3"
    assert set(state.assignments.values()) <= {B, C, "ls:voice:sys:3"}
    assert rig.state.job_ids == ["mixed~1", "mixed~2"]
    assert rig.state.covered.issuperset(rig.state.job_ids)
    assert "mixed" not in rig.state.covered
    assert len(rig.embedder.windows) == 13  # 2 seeds + 9 probe + 2 child CPU fakes


def test_long_same_voice_roster_line_keeps_existing_reply_fallback(make_rig):
    rig = prepare_long_midline(make_rig)
    a = unit(0)
    rig.embedder.vectors.extend([a] * 10)  # flat probe, then whole-line detection

    rig.feed()

    assert not rig.fold().splits
    assert rig.fold().assignments["mixed"] == B
    assert len(rig.embedder.windows) == 12  # 2 seeds + 9 probe + whole-line detect


def test_midline_publication_finishes_before_journal_transaction_releases(
    make_rig, monkeypatch
):
    rig = prepare_long_midline(make_rig)
    rig.state.entry_sources["mixed"] = "sys"
    a, b = unit(0), unit(2)
    rig.embedder.vectors.extend([a, b])
    transaction = midline_detection.journal_transaction
    observed = []

    @contextmanager
    def observe_on_exit(path):
        with transaction(path) as tx:
            yield tx
            ops = read_ops(path)[0]
            state = fold(ops, rig.entries)
            assert state.splits["mixed"] == (15,)
            assert rig.state.job_ids == ["mixed~1", "mixed~2"]
            assert rig.state.covered.issuperset(rig.state.job_ids)
            assert "mixed" not in rig.state.covered
            assert {"mixed~1", "mixed~2"} <= set(rig.state.roster.vectors)
            assert "mixed" not in rig.state.roster.vectors
            observed.append(True)

    monkeypatch.setattr(midline_detection, "journal_transaction", observe_on_exit)
    assert midline_detection.emit_roster_midline_split(
        rig.det,
        rig.state,
        "mixed",
        "sys",
        rig.items[-1].pcm,
        RATE,
        rig.items[-1].words,
        [15],
        rig.embedder,
    )
    assert observed == [True]


def test_midline_batch_refusal_leaves_roster_state_and_journal_unchanged(
    monkeypatch, make_rig
):
    rig = prepare_long_midline(make_rig)
    rig.state.entry_sources["mixed"] = "sys"
    before_ops = rig.ops()
    before_coverage = set(rig.state.covered)
    before_jobs = list(rig.state.job_ids)
    before_vectors = dict(rig.state.roster.vectors)
    before_clusters = {
        source: [(c.key, c.centroid.copy(), c.count) for c in clusters]
        for source, clusters in rig.state.roster.clusters.items()
    }
    rig.embedder.vectors.extend([unit(0), unit(2)])
    append_ops = midline_detection.append_ops

    def reject_batch(path, operations, **kwargs):
        invalid = {
            "op": "detect",
            "entry_id": "unknown_child",
            "speaker_id": B,
            "confidence": 0.8,
            "cluster": "c:sys:1",
        }
        return append_ops(path, [*operations, invalid], **kwargs)

    monkeypatch.setattr(midline_detection, "append_ops", reject_batch)
    assert not midline_detection.emit_roster_midline_split(
        rig.det,
        rig.state,
        "mixed",
        "sys",
        rig.items[-1].pcm,
        RATE,
        rig.items[-1].words,
        [15],
        rig.embedder,
    )
    assert rig.ops() == before_ops
    assert rig.state.covered == before_coverage
    assert rig.state.job_ids == before_jobs
    assert rig.state.roster.vectors.keys() == before_vectors.keys()
    assert all(
        rig.state.roster.vectors[key] is value for key, value in before_vectors.items()
    )
    assert all(
        [(c.key, c.count) for c in rig.state.roster.clusters[source]]
        == [(key, count) for key, _centroid, count in clusters]
        and all(
            np.array_equal(c.centroid, centroid)
            for c, (_key, centroid, _count) in zip(
                rig.state.roster.clusters[source], clusters, strict=True
            )
        )
        for source, clusters in before_clusters.items()
    )


@pytest.mark.parametrize("fence", ["assign", "rejoin"])
def test_midline_split_respects_human_assign_and_rejoin_fences(make_rig, fence):
    rig = make_rig(long_midline_items(parent_vector=unit(0)), split_enabled=False)
    rig.feed()
    if fence == "assign":
        append_op(
            rig.path,
            {"op": "assign", "entry_id": "mixed", "speaker_id": C, "scope": "turn"},
            entries=rig.entries,
        )
    else:
        append_op(
            rig.path,
            {"op": "split", "entry_id": "mixed", "at_words": [15]},
            entries=rig.entries,
        )
        append_op(rig.path, {"op": "unsplit", "entry_id": "mixed"}, entries=rig.entries)
    rig.state.entry_sources["mixed"] = "sys"
    before_ops = rig.ops()
    before_vectors = dict(rig.state.roster.vectors)
    before_embeddings = len(rig.embedder.windows)
    rig.embedder.vectors.extend([unit(0), unit(2)])

    assert not midline_detection.emit_roster_midline_split(
        rig.det,
        rig.state,
        "mixed",
        "sys",
        rig.items[-1].pcm,
        RATE,
        rig.items[-1].words,
        [15],
        rig.embedder,
    )
    assert rig.ops() == before_ops
    assert rig.state.roster.vectors.keys() == before_vectors.keys()
    assert len(rig.embedder.windows) == before_embeddings


def test_midline_split_stops_between_child_embeddings_without_publishing(make_rig):
    rig = prepare_long_midline(make_rig)
    rig.state.entry_sources["mixed"] = "sys"
    rig.embedder.vectors.extend([unit(0), unit(2)])
    before_windows = len(rig.embedder.windows)
    before_ops = rig.ops()
    before_cache = dict(rig.state.roster.vectors)
    before_covered = set(rig.state.covered)
    original_embed = rig.embedder.embed

    def stop_after_first_child(pcm, sample_rate):
        vector = original_embed(pcm, sample_rate)
        rig.state.failed = True
        return vector

    rig.embedder.embed = stop_after_first_child
    assert not midline_detection.emit_roster_midline_split(
        rig.det,
        rig.state,
        "mixed",
        "sys",
        rig.items[-1].pcm,
        RATE,
        rig.items[-1].words,
        [15],
        rig.embedder,
    )
    assert rig.ops() == before_ops
    assert rig.state.roster.vectors.keys() == before_cache.keys()
    assert all(
        rig.state.roster.vectors[key] is value for key, value in before_cache.items()
    )
    assert rig.state.covered == before_covered
    assert not rig.state.job_ids
    assert len(rig.embedder.windows) == before_windows + 1


def test_midline_split_rejects_malformed_word_timing_before_embedding(make_rig):
    rig = prepare_long_midline(make_rig)
    rig.state.entry_sources["mixed"] = "sys"
    before_ops = rig.ops()
    before_cache = dict(rig.state.roster.vectors)
    before_windows = len(rig.embedder.windows)
    assert not midline_detection.emit_roster_midline_split(
        rig.det,
        rig.state,
        "mixed",
        "sys",
        rig.items[-1].pcm,
        RATE,
        [(0.4, 0.2, "bad"), *rig.items[-1].words[1:]],
        [15],
        rig.embedder,
    )
    assert rig.ops() == before_ops
    assert rig.state.roster.vectors.keys() == before_cache.keys()
    assert len(rig.embedder.windows) == before_windows


def test_batch_refusal_leaves_journal_coverage_and_cache_unchanged(
    monkeypatch, make_rig
):
    rig = make_rig(make_items(), split_enabled=False)
    rig.feed()
    rig.state.job_ids = ["mixed"]
    rig.state.covered = {"mixed"}
    rig.embedder.vectors.extend([unit(0), unit(1), unit(0)])
    before_ops = read_ops(rig.path)[0]
    before_coverage = set(rig.state.covered)
    before_jobs = list(rig.state.job_ids)
    before_cache = dict(rig.state.roster.vectors)
    append_ops = reply_detection.append_ops

    def reject_later_child(path, operations, **kwargs):
        invalid = {
            "op": "detect",
            "entry_id": "unknown_child",
            "speaker_id": B,
            "confidence": 0.8,
            "cluster": "c:sys:1",
        }
        return append_ops(path, [*operations, invalid], **kwargs)

    monkeypatch.setattr(reply_detection, "append_ops", reject_later_child)
    item = rig.items[-1]
    assert not reply_detection.emit_roster_reply_split(
        rig.det,
        rig.state,
        item.entry_id,
        item.source,
        item.pcm,
        RATE,
        item.words,
        rig.embedder,
    )
    assert read_ops(rig.path)[0] == before_ops
    assert rig.state.covered == before_coverage
    assert rig.state.job_ids == before_jobs
    assert rig.state.roster.vectors.keys() == before_cache.keys()
    assert all(
        rig.state.roster.vectors[key] is value for key, value in before_cache.items()
    )


def test_roster_admits_split_and_unsplit_but_keeps_label_merge_closed(make_rig):
    rig = make_rig(make_items(split_line=False))
    rig.feed()
    ops = rig.ops()
    state = rig.fold()
    check_admission({"op": "split", "entry_id": "mixed", "at_words": [1]}, state, ops)
    check_admission({"op": "unsplit", "entry_id": "mixed"}, state, ops)
    for op in (
        {"op": "label", "speaker_id": B, "name": "B"},
        {"op": "merge", "from_speaker_id": B, "into_speaker_id": C},
    ):
        with pytest.raises(ValueError):
            check_admission(op, state, ops)


def test_human_bind_protects_seed_but_not_later_auto_line_and_survives_rejoin(
    make_rig,
):
    items = make_items(split_line=False)
    items[-1].entry_id = "later"
    rig = make_rig(items)
    rig.feed()
    rig.pick("seed_a", C)
    with pytest.raises(ValueError, match="protected"):
        append_op(
            rig.path,
            {"op": "split", "entry_id": "seed_a", "at_words": [1]},
            entries=rig.entries,
        )
    append_ops(
        rig.path,
        [
            {"op": "split", "entry_id": "later", "at_words": [1]},
            {
                "op": "detect",
                "entry_id": "later~1",
                "speaker_id": C,
                "confidence": 0.9,
                "cluster": "c:sys:1",
            },
            {
                "op": "detect",
                "entry_id": "later~2",
                "speaker_id": C,
                "confidence": 0.9,
                "cluster": "c:sys:1",
            },
        ],
        entries=rig.entries,
    )
    split = fold(rig.ops(), rig.entries)
    assert split.assignments["later~1"] == C
    unsplit = append_op(
        rig.path, {"op": "unsplit", "entry_id": "later"}, entries=rig.entries
    )
    assert fold(rig.ops(), rig.entries).assignments["later"] == C
    append_op(
        rig.path,
        {"op": "undo", "target_op_id": unsplit["op_id"]},
        entries=rig.entries,
    )
    restored = fold(rig.ops(), rig.entries)
    assert restored.splits["later"] == (1,)
    assert restored.assignments["later~1"] == C
    assert any(op["op"] == "bind" and op["by"] == "human" for op in rig.ops())

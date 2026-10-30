"""Labeled synthetic regressions for live mid-line speaker boundaries."""

from __future__ import annotations

import numpy as np

import scarecrow.live_speaker_roster_split_detection as roster_split
from scarecrow.live_speaker_changes import change_word_indexes
from scarecrow.live_speaker_detection import LiveSpeakerDetector
from scarecrow.live_speaker_labels import append_op, fold, read_ops
from scarecrow.live_speaker_reply_split import candidate_groups, validated_word_spans
from tests._live_speaker_roster_rig import (  # noqa: F401 - shared fixture
    B,
    C,
    Item,
    _make_rig,
)
from tests._live_speaker_roster_rig import (
    words as roster_words,
)
from tests.test_live_speaker_detection import (
    RATE,
    FakeEmbedder,
    tone,
    unit,
    wait_for,
)
from tests.test_live_speaker_detection import (
    detector as make_detector,
)


def _words(count: int, step: float = 0.3) -> list[tuple[float, float, str]]:
    return [(index * step, (index + 1) * step, f"w{index}") for index in range(count)]


def _turn_words(duration: float) -> list[tuple[float, float, str]]:
    count = int(duration / 0.3)
    step = duration / count
    return _words(count, step)


def _vectors(ids: list[int]) -> list[np.ndarray]:
    return [unit(index) for index in ids]


def _settled(detector: LiveSpeakerDetector) -> None:
    wait_for(lambda: not detector.busy())


def test_valid_two_voice_boundary_localizes_within_one_word():
    # The true join is at word gap 7 (2.1 s). A mixed 1.5 s probe window
    # already resembles the second voice, which used to pull the split to
    # word gap 5 when the earliest low-cosine point won.
    words = _words(16)
    result = change_word_indexes(_vectors([0, 0, 1, 1, 1]), words, 5.0, similarity=0.30)
    assert len(result) == 1
    assert abs(result[0] - 7) <= 1


def test_three_changes_localize_independently_within_one_word():
    # Four 2.1 s voices are represented by stable window vectors. The line is
    # inside the supported span, and each child remains long enough to embed.
    words = _words(30)
    result = change_word_indexes(
        _vectors([0, 0, 1, 1, 1, 2, 2, 2, 0, 0, 0]),
        words,
        9.0,
        similarity=0.30,
    )
    assert len(result) == 3
    assert all(
        abs(found - truth) <= 1
        for found, truth in zip(result, (7, 14, 21), strict=True)
    )


def test_single_voice_negative_does_not_split():
    base = unit(0)
    similar = [
        base,
        base,
        0.6 * base + 0.8 * unit(40),
        base,
        0.6 * base + 0.8 * unit(41),
    ]
    assert change_word_indexes(similar, _words(16), 5.0, similarity=0.30) == []


def test_near_edge_change_abstains_instead_of_clamping_to_minimum_side():
    result = change_word_indexes(
        _vectors([0, 1, 1, 1, 1, 1, 1]), _words(20), 6.0, similarity=0.30
    )
    assert result == []


def test_repeated_a_b_a_joins_both_localize_within_one_word():
    result = change_word_indexes(
        _vectors([0, 0, 1, 1, 1, 0, 0]), _words(20), 6.0, similarity=0.30
    )
    assert len(result) == 2
    assert abs(result[0] - 7) <= 1
    assert abs(result[1] - 14) <= 1


def test_malformed_embedding_vectors_abstain():
    words = _words(16)
    for vectors in (
        [unit(0), np.asarray([0.0, float("nan")])],
        [unit(0), unit(1)[:1]],
        [unit(0), np.zeros_like(unit(0))],
    ):
        assert change_word_indexes(vectors, words, 5.0, similarity=0.30) == []


def test_short_turn_below_floor_abstains_but_three_seconds_splits(tmp_path):
    cases = ((2.99, False), (3.0, True))
    for index, (duration, expected_split) in enumerate(cases):
        path = tmp_path / str(index)
        path.mkdir()
        vectors = _vectors([0, 1, 1, 0, 1]) if expected_split else _vectors([0])
        embedder = FakeEmbedder(vectors)
        live = make_detector(embedder, library=None)
        live.begin(path)
        assert live.submit(
            f"line_{index}", "sys", tone(duration), RATE, _turn_words(duration)
        )
        _settled(live)
        live.end()

        ops = read_ops(path)[0]
        splits = [op for op in ops if op["op"] == "split"]
        assert bool(splits) is expected_split
        if expected_split:
            assert abs(splits[0]["at_words"][0] - 5) <= 1
        else:
            assert [op["entry_id"] for op in ops if op["op"] == "detect"] == [
                f"line_{index}"
            ]


def test_open_set_dispatcher_publishes_refined_split(tmp_path):
    words = _words(16)
    embedder = FakeEmbedder(_vectors([0, 0, 1, 1, 1, 0, 1]))
    live = make_detector(embedder, library=None)
    live.begin(tmp_path)
    source_audio = tone(5.0)
    before = source_audio.copy()
    assert live.submit("line", "sys", source_audio, RATE, words)
    _settled(live)
    live.end()

    ops = read_ops(tmp_path)[0]
    split = next(op for op in ops if op["op"] == "split")
    assert abs(split["at_words"][0] - 7) <= 1
    child_ids = [op["entry_id"] for op in ops if op["op"] == "detect"]
    assert child_ids == ["line~1", "line~2"]
    assert source_audio.tobytes() == before.tobytes()
    assert len(embedder.windows) == 7  # five probes and two child detections


def test_open_set_manual_parent_assignment_survives_split_replay(tmp_path):
    words = _words(16)
    embedder = FakeEmbedder(_vectors([0, 0, 1, 1, 1, 0, 1, 0]))
    live = make_detector(embedder, library=None)
    live.begin(tmp_path)
    state = live._session
    entries = [("line", "mic")]
    state.entry_sources["line"] = "mic"
    append_op(
        tmp_path,
        {
            "op": "assign",
            "entry_id": "line",
            "speaker_id": "ls:mic",
            "scope": "turn",
        },
        entries=entries,
    )

    live._process(state, ("line", "mic", tone(5.0), RATE, words))
    live.end()
    ops = read_ops(tmp_path)[0]
    assert not any(op["op"] == "split" for op in ops)
    assert fold(ops, entries).assignments["line"] == "ls:mic"


def test_overlapping_or_invalid_word_geometry_abstains():
    valid = _words(6)
    overlapping = [(0.0, 0.5, "a"), (0.4, 0.8, "b"), *valid[2:]]
    reversed_span = [(0.4, 0.2, "bad"), *valid[1:]]
    nan_span = [(0.0, float("nan"), "bad"), *valid[1:]]
    outside = [*valid[:-1], (2.5, 3.2, "late")]

    for words in (overlapping, reversed_span, nan_span, outside):
        assert validated_word_spans(words, 3.0) is None
        assert (
            change_word_indexes(_vectors([0, 1, 1]), words, 3.0, similarity=0.30) == []
        )
    assert candidate_groups(overlapping, 3.0) == []
    assert validated_word_spans(valid, 3.0) == [tuple(word[:2]) for word in valid]


def test_overlapping_geometry_skips_open_set_probe_and_keeps_parent(tmp_path):
    words = _words(16)
    words[7] = (2.0, 2.5, words[7][2])  # overlaps the preceding word
    embedder = FakeEmbedder(_vectors([0]))
    live = make_detector(embedder, library=None)
    live.begin(tmp_path)
    assert live.submit("line", "mic", tone(5.0), RATE, words)
    _settled(live)
    live.end()

    ops = read_ops(tmp_path)[0]
    assert [op["op"] for op in ops] == ["detect"]
    assert ops[0]["entry_id"] == "line"
    assert len(embedder.windows) == 1


def test_roster_dispatcher_refines_three_changes_with_bounded_embeddings(
    make_rig,
):
    line_words = _words(30)
    items = [
        Item("seed_b", "sys", "B", "normal", tone(2), roster_words(6), unit(1)),
        Item("seed_c", "sys", "C", "normal", tone(2), roster_words(6), unit(2)),
        Item("mixed", "sys", "B", "normal", tone(9), line_words, unit(1)),
    ]
    rig = make_rig(items)
    rig.feed(upto=2)
    rig.embedder.vectors.clear()
    rig.embedder.vectors.extend(_vectors([1, 1, 2, 2, 2, 1, 1, 1, 2, 2, 2, 1, 2, 1, 2]))
    rig.feed()

    state = rig.fold()
    assert state.splits["mixed"] == (6, 14, 21)
    assert [state.assignments[f"mixed~{index}"] for index in range(1, 5)] == [
        B,
        C,
        B,
        C,
    ]
    assert len(rig.embedder.windows) == 17  # 11 probe windows plus 6 other calls


def test_roster_midline_split_refuses_source_mismatch_before_embedding(make_rig):
    items = [
        Item("seed_b", "sys", "B", "normal", tone(2), roster_words(6), unit(1)),
        Item("seed_c", "sys", "C", "normal", tone(2), roster_words(6), unit(2)),
        Item("mixed", "sys", "B", "normal", tone(8), roster_words(32), unit(1)),
    ]
    rig = make_rig(items)
    rig.feed(upto=2)
    rig.state.entry_sources["mixed"] = "sys"
    before_ops = rig.ops()
    before_windows = len(rig.embedder.windows)

    assert not roster_split.emit_roster_midline_split(
        rig.det,
        rig.state,
        "mixed",
        "mic",
        rig.items[-1].pcm,
        RATE,
        rig.items[-1].words,
        [15],
        rig.embedder,
    )
    assert rig.ops() == before_ops
    assert len(rig.embedder.windows) == before_windows

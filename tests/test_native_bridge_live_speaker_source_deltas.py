"""Deltas built from the fold's change log are the bytes the full diff built.

A resumed live fold stamps its assignments with the lines it changed, and the
bridge writer turns that stamp into the ``live_speakers_delta`` frame without
parsing the snapshot or diffing every line. The parse-and-diff encoder is the
oracle: fed the same frames it must write the same bytes, frame for frame.
"""

from __future__ import annotations

import json
import random
import threading

import pytest

import scarecrow.live_speaker_journal_view as journal_view
import scarecrow.live_speaker_labels as labels
from scarecrow.live_speaker_assignments import TrackedAssignments
from scarecrow.live_speaker_metadata_ops import snapshot
from scarecrow.native_bridge import encode_frame
from scarecrow.native_bridge import live_speaker_deltas as deltas
from tests.test_live_speaker_fold_carry import _Journal
from tests.test_native_bridge_live_speaker_deltas import (
    _Chain,
    _live,
    _message,
    _write,
)


@pytest.fixture(autouse=True)
def _fresh_views():
    journal_view.reset()
    yield
    journal_view.reset()


def _live_payloads(tmp_path, seed: int, lines: int, *, max_bytes=65536):
    """The handler's snapshot after each journal write of a random session."""
    journal = _Journal(seed, lines, roster=seed % 6 == 5, duplicates=False)
    ops = journal.build()
    rng = random.Random(seed)
    session, seen, out = tmp_path / "one", 0, []
    for k in range(1, len(ops) + 1):
        seen = max(seen, min(len(journal.entries), journal.at[k - 1] + 1))
        if k == len(ops) * 2 // 3:
            journal_view.reset()  # the view was evicted: a new run, same session
        if k == len(ops) - 5:
            session = tmp_path / "two"  # a session switch near the end
        state = journal_view.session_fold(session, ops[:k], journal.entries[:seen])
        budget = max_bytes if rng.random() < 0.8 else rng.randrange(300, 3_000)
        out.append({"session_id": str(session), **snapshot(state, max_bytes=budget)})
    return out


def _both(payloads):
    """Each frame as the parse-and-diff encoder and the stamped one write it."""
    oracle, stamped = deltas.DeltaEncoder(), deltas.DeltaEncoder()
    pairs = []
    for i, payload in enumerate(payloads):
        message = _message(i, payload)
        frame = encode_frame(message)
        pairs.append((oracle.encode(frame), stamped.encode(frame, message)))
    return pairs, oracle, stamped


@pytest.mark.parametrize("seed", range(12))
def test_stamped_deltas_are_the_bytes_the_full_diff_wrote(tmp_path, seed):
    payloads = _live_payloads(tmp_path, seed, 140, max_bytes=65536)
    stamped_frames = any(
        isinstance(p["assignments"], TrackedAssignments) for p in payloads
    )
    assert stamped_frames == (seed % 6 != 5)  # roster mode folds whole, unstamped
    pairs, oracle, stamped = _both(payloads)
    for expected, got in pairs:
        assert got == expected
    chain = _Chain()
    for (frame, _), payload in zip(pairs, payloads, strict=True):
        assert (
            chain.receive(json.loads(frame))
            == json.loads(encode_frame({"payload": payload}))["payload"]
        )
    if seed % 6 != 5:
        # Only frames from another fold run (refold, eviction) diff every line.
        assert stamped.full_diffs < oracle.full_diffs / 3, (
            stamped.full_diffs,
            oracle.full_diffs,
        )


def test_truncated_windows_patch_like_the_full_diff(tmp_path):
    payloads = _live_payloads(tmp_path, 4, 400, max_bytes=1_500)
    assert all(p.get("truncated") for p in payloads[200:])
    pairs, oracle, stamped = _both(payloads)
    assert [got for _, got in pairs] == [expected for expected, _ in pairs]
    assert stamped.full_diffs < oracle.full_diffs / 3


def test_a_writer_that_evicts_frames_still_rebuilds_every_written_one(tmp_path):
    payloads = _live_payloads(tmp_path, 2, 150)
    frames, _ = _write(payloads, gate=threading.Event(), capacity=8)
    live = _live(frames)
    assert len(live) < len(payloads)
    chain = _Chain()
    expected = [json.loads(encode_frame({"p": p}))["p"] for p in payloads]
    rebuilt = [chain.receive(frame) for frame in live]
    assert None not in rebuilt
    remaining = iter(expected)
    assert all(any(p == r for p in remaining) for r in rebuilt)
    assert rebuilt[-1] == expected[-1]


def test_without_the_capability_stamped_frames_are_byte_identical(tmp_path):
    payloads = _live_payloads(tmp_path, 1, 60)
    _, raw = _write(payloads, opted_in=False)
    assert raw[: len(payloads)] == [
        encode_frame(_message(i, p)) for i, p in enumerate(payloads)
    ]


def _detect_frames(tmp_path, lines: int, updates: int):
    entries = [(f"line_{i}", "mic" if i % 3 else "sys") for i in range(lines + updates)]
    ops = [
        {
            "op": "detect",
            "entry_id": eid,
            "speaker_id": f"ls:{i % 4 + 1}",
            "confidence": 0.9,
            "op_id": f"o{i}",
            "ts": float(i),
        }
        for i, (eid, _) in enumerate(entries)
    ]
    for k in range(lines, lines + updates + 1):
        state = journal_view.session_fold(tmp_path, ops[:k], entries[:k])
        yield {"session_id": "s", **snapshot(state)}


def test_stamped_delta_work_is_flat_in_the_transcript_length(tmp_path, monkeypatch):
    """No whole diff, and the same delta size, at 500, 2,000 and 4,000 lines."""
    largest = []
    original = deltas.diff

    def measured(base, payload):
        largest.append(
            max((len(v) for v in base.values() if isinstance(v, dict)), default=0)
        )
        return original(base, payload)

    monkeypatch.setattr(deltas, "diff", measured)
    sizes = {}
    for lines in (500, 2_000, 4_000):
        journal_view.reset()
        largest.clear()
        encoder = deltas.DeltaEncoder()
        written = []
        for i, payload in enumerate(_detect_frames(tmp_path / str(lines), lines, 20)):
            message = _message(i, payload)
            written.append(encoder.encode(encode_frame(message), message))
        assert encoder.full_diffs == 0
        assert max(largest) < 4, largest
        sizes[lines] = max(len(frame) for frame in written[1:])
    # Only the digits of longer line ids and speaker names grow.
    assert sizes[4_000] <= sizes[500] + 40, sizes


def test_folded_assignments_are_read_only_and_copy_plain(tmp_path):
    state = journal_view.session_fold(tmp_path, [], [("line_0", "mic")])
    state = journal_view.session_fold(
        tmp_path, [], [("line_0", "mic"), ("line_1", "sys")]
    )
    assignments = state.assignments
    assert isinstance(assignments, TrackedAssignments)
    assert (
        assignments
        == labels.fold([], [("line_0", "mic"), ("line_1", "sys")]).assignments
    )
    with pytest.raises(TypeError):
        assignments["line_0"] = "ls:9"
    with pytest.raises(TypeError):
        assignments.update({})
    assert type(assignments.copy()) is dict
    assert type(dict(assignments)) is dict

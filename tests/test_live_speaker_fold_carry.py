"""The lazy sticky carry folds exactly like the frozen eager fold, in linear time."""

from __future__ import annotations

import random

import pytest

import scarecrow.live_speaker_fold as fold_module
import scarecrow.live_speaker_labels as labels
from scarecrow.live_speaker_carry import StickyCarry
from scarecrow.live_speaker_split import sub_entry_ids
from tests._fold_reference import fold as reference_fold

MEMBERS = [
    {"id": "ls:1", "name": "A", "home": "mic"},
    {"id": "ls:2", "name": "B", "home": "sys"},
    {"id": "ls:3", "name": "C", "home": "sys"},
]


class _Journal:
    """A live-shaped random journal: mostly in-order detections plus every edit."""

    def __init__(self, seed: int, lines: int, *, roster: bool, duplicates: bool):
        self.rng = random.Random(seed)
        rng = self.rng
        self.entries = []
        source = "mic"
        for i in range(lines):
            if rng.random() < 0.3:
                source = rng.choice(["mic", "sys"])
            self.entries.append((f"line_{i}", source))
        if duplicates:
            for _ in range(3):
                self.entries.insert(
                    rng.randrange(len(self.entries)), rng.choice(self.entries)
                )
        self.ops: list[dict] = []
        # The last line transcribed when each op was journaled.
        self.frontier = 0
        self.at: list[int] = []
        self.splits: dict[str, tuple[int, ...]] = {}
        if roster:
            self.add({"op": "roster", "members": MEMBERS})

    def add(self, op: dict) -> None:
        n = len(self.ops)
        self.ops.append({**op, "op_id": f"o{n}", "ts": float(n)})
        self.at.append(self.frontier)

    def speaker(self) -> str:
        rng = self.rng
        if rng.random() < 0.05:
            return f"ls:unknown:{rng.randrange(10**6):06d}"
        return f"ls:{rng.randrange(1, 6)}"

    def target(self, upto: int) -> str:
        """A line at or before ``upto``, a split part of one, or a missing id."""
        rng = self.rng
        roll = rng.random()
        if roll < 0.02:
            return "missing"
        eid = self.entries[rng.randrange(upto + 1)][0]
        if eid in self.splits and roll < 0.5:
            return rng.choice(sub_entry_ids(eid, self.splits[eid]))
        return eid

    def detect(self, eid: str, **extra) -> None:
        op = {
            "op": "detect",
            "entry_id": eid,
            "speaker_id": self.speaker(),
            "confidence": 0.9,
        }
        if self.rng.random() < 0.05:
            op["name"] = f"Named {self.rng.randrange(3)}"
        self.add({**op, **extra})

    def build(self) -> list[dict]:
        rng = self.rng
        for frontier, (eid, _) in enumerate(self.entries):
            self.frontier = frontier
            roll = rng.random()
            if roll < 0.70:
                self.detect(eid)
            elif roll < 0.74:
                self.detect(eid, provisional=True)
            elif roll < 0.76:
                self.detect(eid, promotion=True)
            if rng.random() < 0.05:
                # Backfill: earlier lines of a voice, after the frontier line.
                for back in sorted(
                    rng.sample(range(frontier + 1), min(3, frontier + 1))
                ):
                    kind = rng.choice([{"provisional": True}, {"promotion": True}, {}])
                    self.detect(self.entries[back][0], **kind)
            edit = rng.random()
            if edit < 0.03:
                at = (1,) if rng.random() < 0.6 else (1, 2)
                parent = self.entries[rng.randrange(frontier + 1)][0]
                self.splits.setdefault(parent, at)
                self.add({"op": "split", "entry_id": parent, "at_words": list(at)})
            elif edit < 0.04:
                self.add({"op": "unsplit", "entry_id": self.target(frontier)})
            elif edit < 0.06:
                self.add(
                    {
                        "op": "assign",
                        "entry_id": self.target(frontier),
                        "speaker_id": self.speaker(),
                        "scope": rng.choice(["turn", "following"]),
                    }
                )
            elif edit < 0.07:
                self.add({"op": "label", "speaker_id": self.speaker(), "name": "Ann"})
            elif edit < 0.075:
                a, b = rng.sample(["ls:1", "ls:2", "ls:3", "ls:4", "ls:mic"], 2)
                self.add({"op": "merge", "from_speaker_id": a, "into_speaker_id": b})
            elif edit < 0.08 and self.ops:
                target = rng.choice(self.ops)["op_id"]
                self.add({"op": "undo", "target_op_id": target})
            elif edit < 0.085:
                self.add({"op": "exclude", "entry_id": self.target(frontier)})
        return self.ops


def _fold_both(ops, entries):
    try:
        expected = reference_fold(ops, entries)
    except Exception as exc:  # the fold must fail the same way
        with pytest.raises(type(exc)):
            labels.fold(ops, entries)
        return None
    got = labels.fold(ops, entries)
    assert got == expected
    assert list(got.speakers) == list(expected.speakers)
    return got


@pytest.mark.parametrize("seed", range(40))
def test_random_journals_fold_like_the_eager_reference(seed):
    journal = _Journal(seed, 160, roster=seed % 5 == 4, duplicates=seed % 7 == 6)
    ops = journal.build()
    # Every prefix is a fold the live writer performs.
    for end in range(0, len(ops) + 1, 7):
        _fold_both(ops[:end], journal.entries)
    _fold_both(ops, journal.entries)


def test_long_journal_folds_like_the_eager_reference():
    journal = _Journal(99, 2_400, roster=False, duplicates=False)
    state = _fold_both(journal.build(), journal.entries)
    assert state is not None and len(state.assignments) >= 2_400


def _in_order_journal(lines: int) -> tuple[list[dict], list[tuple[str, str]]]:
    rng = random.Random(lines)
    entries = [(f"line_{i}", rng.choice(["mic", "sys"])) for i in range(lines)]
    journal = _Journal(lines, 0, roster=False, duplicates=False)
    journal.entries = entries
    for i, (eid, _) in enumerate(entries):
        journal.detect(eid)
        if i % 25 == 24:
            journal.add({"op": "split", "entry_id": eid, "at_words": [1]})
        if i % 40 == 39:
            journal.detect(entries[i - 3][0], provisional=True)
    return journal.ops, entries


def test_carry_work_per_line_is_flat(monkeypatch):
    """A fold visits a bounded number of lines per line: linear, not quadratic."""
    carries: list[StickyCarry] = []

    class Counting(StickyCarry):
        def __init__(self, *args):
            super().__init__(*args)
            carries.append(self)

    monkeypatch.setattr(fold_module, "StickyCarry", Counting)
    per_line = {}
    for lines in (500, 2_000, 4_000):
        carries.clear()
        ops, entries = _in_order_journal(lines)
        labels.fold(ops, entries)
        per_line[lines] = carries[0].visits / lines
    assert per_line[4_000] <= per_line[500] * 1.1 + 0.1, per_line
    assert per_line[4_000] < 4, per_line

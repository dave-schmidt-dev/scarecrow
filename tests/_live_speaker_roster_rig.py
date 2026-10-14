"""Synthetic roster detector fixtures shared by focused speaker tests."""

from __future__ import annotations

import random
from dataclasses import dataclass
from types import SimpleNamespace

import numpy as np
import pytest

from scarecrow.batch_jobs.turn_clock import DETECTION_PCM_SECONDS
from scarecrow.live_speaker_changes import (
    SPLIT_HOP_SECONDS,
    SPLIT_MAX_WINDOWS,
    SPLIT_WINDOW_SECONDS,
)
from scarecrow.live_speaker_detection import SPLIT_MIN_LINE_SECONDS
from scarecrow.live_speaker_labels import append_op, fold, journal_transaction, read_ops
from scarecrow.live_speaker_roster import roster_op_from_names
from scarecrow.live_speaker_roster_detection import ROSTER_JOIN, roster_pick
from tests.test_live_speaker_detection import (
    RATE,
    FakeEmbedder,
    detector,
    tone,
    unit,
    varied_voice,
)

A, B, C = "ls:1", "ls:2", "ls:3"
EVIDENCE_NOTICE = (
    "Speaker evidence unavailable: transcript source could not be validated; "
    "recording continues."
)

MEMBER = {"A": A, "B": B, "C": C}


BASE = {"A": 0, "B": 1, "C": 2}


ROSTER = [("A", "mic"), ("B", "sys"), ("C", "sys")]


MIXED = (unit(1) + unit(2)) / np.sqrt(2.0)  # equally close to B and C


@dataclass
class Item:
    entry_id: str
    source: str
    voice: str
    kind: str
    pcm: np.ndarray
    words: list | None
    vector: np.ndarray | None


def words(count: int) -> list[tuple[float, float, str]]:
    return [(0.3 * i, 0.3 * i + 0.2, f"w{i}") for i in range(count)]


def build_script(count: int, seed: int = 7) -> list[Item]:
    """A on mic; B and C alternate on sys with C first; mixed line kinds."""
    rng = random.Random(seed)
    items, sys_voice = [], "C"
    for i in range(count):
        mic = i % 3 == 0
        if not mic and i > 1 and rng.random() < 0.35:
            sys_voice = "B" if sys_voice == "C" else "C"
        voice = "A" if mic else sys_voice
        kind = "normal"
        if i >= 12:
            if i % 17 == 5:
                kind = "one_word"
            elif i % 23 == 7:
                kind = "brief"
            elif i % 29 == 11 and not mic:
                kind = "mixed"
            elif i == 43 and not mic:
                kind = "silent"
        base = BASE[voice]
        vector = unit(base)
        if kind == "normal" and i >= 12 and rng.random() < 0.5:
            vector = varied_voice(base, 10 + rng.randrange(40))
        pcm, line_words = tone(2), words(6)
        if kind == "normal" and i % 31 == 13:
            pcm = tone(4)  # long enough that open-set detection would probe splits
        if kind == "one_word":
            line_words = words(1)
        elif kind == "brief":
            pcm, line_words = tone(1.2), (words(4) if i % 2 else None)
        elif kind == "mixed":
            vector = MIXED
        elif kind == "silent":
            pcm = np.concatenate([tone(0.8), np.zeros(2 * RATE, np.float32)])
            vector = None  # under 1 s of speech: never embedded
        items.append(
            Item(f"line_{i:03d}", "mic" if mic else "sys", voice, kind, pcm,
                 line_words, vector)
        )  # fmt: skip
    return items


class Rig:
    """A detector on a roster journal, fed synchronously."""

    def __init__(self, tmp_path, items, *, library=None, roster=True, **kw):
        self.path, self.items = tmp_path, items
        self.entries = [(item.entry_id, item.source) for item in items]
        vectors = []
        for item in items:
            if item.vector is None:
                continue
            duration = len(item.pcm) / RATE
            if (
                kw.get("split_enabled", True)
                and item.words is not None
                and len(item.words) >= 2
                and SPLIT_MIN_LINE_SECONDS <= duration < DETECTION_PCM_SECONDS
            ):
                window_count = (
                    int((duration - SPLIT_WINDOW_SECONDS) // SPLIT_HOP_SECONDS) + 1
                )
                vectors.extend([item.vector] * min(SPLIT_MAX_WINDOWS, window_count))
            vectors.append(item.vector)
        self.embedder = FakeEmbedder(vectors)
        self.det = detector(self.embedder, library=library, **kw)
        if roster:
            self.set_roster(ROSTER)
        self.det.begin(tmp_path)
        self.state = self.det._session
        self.fed = 0

    def set_roster(self, names):
        ops = read_ops(self.path)[0]
        op = roster_op_from_names(names, ops)
        append_op(self.path, op, entries=self.entries)
        return op

    def feed(self, upto=None):
        stop = len(self.items) if upto is None else upto
        for item in self.items[self.fed : stop]:
            self.state.entry_sources[item.entry_id] = item.source
            job = (item.entry_id, item.source, item.pcm, RATE, item.words)
            self.det._process(self.state, job)
        self.fed = stop

    def ops(self):
        return read_ops(self.path)[0]

    def fold(self):
        return fold(self.ops(), self.entries[: self.fed])

    def detects(self):
        return [op for op in self.ops() if op["op"] == "detect"]

    def pick(self, entry_id, member):
        """Mirror the runtime's assign handling: voice-wide bind, else line-only."""
        coordinator = SimpleNamespace(
            capture=SimpleNamespace(live_turn_sink=SimpleNamespace(detector=self.det))
        )
        op = {"op": "assign", "entry_id": entry_id, "speaker_id": member}
        op["scope"] = "turn"
        with journal_transaction(self.path) as tx:
            kwargs = {"entries": self.entries, "transaction": tx}
            written = roster_pick(coordinator, self.path, op, self.entries, tx)
            return written or append_op(self.path, op, **kwargs)

    def close(self):
        self.det.end()


def truth_ok(rig, items):
    state = rig.fold()
    return [
        item.entry_id
        for item in items
        if item.kind == "normal"
        and state.assignments[item.entry_id] != MEMBER[item.voice]
    ]


@pytest.fixture(name="make_rig")
def _make_rig(tmp_path):
    made = []

    def build(items, **kw):
        made.append(Rig(tmp_path, items, **kw))
        return made[-1]

    yield build
    for each in made:
        each.close()


def stray_lines() -> list[Item]:
    """Three sys lines 0.1 under the join bar to B's cluster."""
    near = ROSTER_JOIN - 0.1
    stray = np.zeros(256)
    stray[1], stray[60] = near, np.sqrt(1 - near**2)
    return [
        Item(f"line_{n}", "sys", "B", "normal", tone(2), words(6), stray)
        for n in (500, 501, 502)
    ]

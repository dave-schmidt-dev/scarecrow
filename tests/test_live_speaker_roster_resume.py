"""A live session's resumed roster fold equals the full fold at every write."""

from __future__ import annotations

import random

import pytest

import scarecrow.live_source_entries as source_cache
import scarecrow.live_speaker_fold as fold_module
import scarecrow.live_speaker_journal_reads as journal_reads
import scarecrow.live_speaker_journal_view as journal_view
import scarecrow.live_speaker_labels as labels
import scarecrow.live_speaker_roster_run as roster_run
from scarecrow.live_speaker_assignments import TrackedAssignments
from scarecrow.live_speaker_carry import StickyCarry
from scarecrow.live_speaker_roster import placeholder_id
from tests._fold_reference import fold as reference_fold

MEMBERS = [
    {"id": "ls:1", "name": "A", "home": "mic"},
    {"id": "ls:2", "name": "B", "home": "sys"},
    {"id": "ls:3", "name": "C", "home": "any"},
]
# No Mic or Any home: validated open-source Mic detections stay open.
SYS_ONLY = [
    {"id": "ls:1", "name": "A", "home": "sys"},
    {"id": "ls:2", "name": "B", "home": "sys"},
]


@pytest.fixture(autouse=True)
def _empty_caches():
    journal_view.reset()
    journal_reads._CACHE.clear()
    source_cache._SOURCE_CACHE.clear()
    yield
    journal_view.reset()
    journal_reads._CACHE.clear()
    source_cache._SOURCE_CACHE.clear()


class _RosterJournal:
    """A live-shaped roster journal: clustered detects plus every roster edit."""

    def __init__(self, seed: int, lines: int, *, sys_only: bool = False) -> None:
        self.rng = rng = random.Random(seed)
        self.members = SYS_ONLY if sys_only else MEMBERS
        self.sys_only = sys_only
        source, self.entries = "mic", []
        for i in range(lines):
            if rng.random() < 0.3:
                source = rng.choice(["mic", "sys"])
            self.entries.append((f"line_{i}", source))
        self.ops: list[dict] = []
        self.at: list[int] = []
        self.frontier = 0
        self.clusters: dict[str, list[str]] = {"mic": [], "sys": []}
        self.cluster_lines: dict[str, list[str]] = {}
        self.picks: list[str] = []
        self.add({"op": "roster", "members": self.members})

    def add(self, op: dict) -> None:
        n = len(self.ops)
        self.ops.append({**op, "op_id": f"o{n}", "ts": float(n)})
        self.at.append(self.frontier)

    def member(self) -> str:
        return self.rng.choice(self.members)["id"]

    def detect(self, eid: str, source: str, **extra) -> None:
        rng = self.rng
        if self.sys_only and source == "mic" and rng.random() < 0.6:
            op = {"speaker_id": f"ls:{rng.randrange(4, 7)}", "open_source": True}
        else:
            found = self.clusters[source]
            if not found or rng.random() < 0.08:
                key = f"c:{source}:{len(found) + 1}"
                found.append(key)
                if rng.random() < 0.3:  # an unmatched voice: a placeholder
                    speaker = placeholder_id(source, len(found))
                else:
                    speaker = self.member()
                    self.add(
                        {
                            "op": "bind",
                            "source": source,
                            "cluster": key,
                            "member": speaker,
                            "by": "auto",
                        }
                    )
            else:
                key = rng.choice(found)
                speaker = (
                    self.member()
                    if rng.random() < 0.8
                    else placeholder_id(source, int(key.rsplit(":", 1)[1]))
                )
            op = {"speaker_id": speaker, "cluster": key}
            self.cluster_lines.setdefault(key, []).append(eid)
        if rng.random() < 0.05:
            op["name"] = rng.choice(["A", "b", "Zed"])
        if rng.random() < 0.05:
            op["provisional"] = True
        self.add({"op": "detect", "entry_id": eid, "confidence": 0.9, **op, **extra})

    def build(self) -> list[dict]:
        rng, entries = self.rng, self.entries
        for frontier, (eid, source) in enumerate(entries):
            self.frontier = frontier
            if rng.random() < 0.9:
                self.detect(eid, source)
            if rng.random() < 0.03 and frontier + 1 < len(entries):
                ahead, ahead_source = entries[frontier + 1]  # before its line lands
                self.detect(ahead, ahead_source)
            if rng.random() < 0.05:  # re-detection of earlier lines
                for back in rng.sample(range(frontier + 1), min(2, frontier + 1)):
                    self.detect(*entries[back])
            if self.picks and rng.random() < 0.02:  # a later detect on a pick
                self.detect(rng.choice(self.picks), "mic")
            self._edit(frontier)
        return self.ops

    def _edit(self, frontier: int) -> None:
        rng = self.rng
        roll = rng.random()
        target = self.entries[rng.randrange(frontier + 1)][0]
        if roll < 0.02 and self.cluster_lines:
            key = rng.choice(sorted(self.cluster_lines))
            pick = rng.choice(self.cluster_lines[key])
            self.picks.append(pick)
            self.add(
                {
                    "op": "bind",
                    "source": key.split(":")[1],
                    "cluster": key,
                    "member": self.member(),
                    "by": "human",
                    "entry_id": pick,
                }
            )
        elif roll < 0.035:
            self.add({"op": "exclude", "entry_id": target})
        elif roll < 0.045:
            self.add({"op": "assign", "entry_id": target, "speaker_id": self.member()})
        elif roll < 0.05:
            self.add({"op": "split", "entry_id": target, "at_words": [1]})
        elif roll < 0.055 and self.ops:
            self.add({"op": "undo", "target_op_id": rng.choice(self.ops)["op_id"]})


def _live_steps(journal, seed: int):
    """``(ops, entries)`` as a live session sees them, one journal write at a time."""
    rng = random.Random(seed)
    ops, seen = journal.build(), 0
    for k in range(len(ops) + 1):
        frontier = journal.at[k - 1] + 1 if k else 0
        seen = max(seen, min(len(journal.entries), frontier + rng.randrange(3)))
        yield ops[:k], journal.entries[:seen]


def _same(got, expected) -> None:
    assert got == expected
    assert list(got.speakers) == list(expected.speakers)
    assert list(got.assignments) == list(expected.assignments)


def _counting_folds(monkeypatch) -> list[int]:
    folds: list[int] = []
    original = journal_view.JournalView._fold

    def counted(self, entries):
        folds.append(len(entries))
        return original(self, entries)

    monkeypatch.setattr(journal_view.JournalView, "_fold", counted)
    return folds


@pytest.mark.parametrize("seed", range(24))
def test_resumed_roster_fold_equals_the_full_fold_at_every_write(
    tmp_path, monkeypatch, seed
):
    journal = _RosterJournal(seed, 140, sys_only=seed % 3 == 2)
    folds = _counting_folds(monkeypatch)
    previous, steps, patched = None, 0, 0
    for step, (ops, entries) in enumerate(_live_steps(journal, seed)):
        got = journal_view.session_fold(tmp_path, ops, entries)
        expected = labels.fold(ops, entries)
        _same(got, expected)
        if step % 9 == 0:
            assert got == reference_fold(ops, entries)
        assert isinstance(got.assignments, TrackedAssignments)
        patch = got.assignments.patch_from(previous)
        if patch is not None:
            rebuilt = dict(previous)
            for key in patch["unset"]:
                rebuilt.pop(key)
            rebuilt.update(patch["set"])
            assert rebuilt == dict(got.assignments)
            patched += 1
        previous, steps = got.assignments, steps + 1
    assert len(folds) < steps / 3, (len(folds), steps)
    assert patched > steps / 2, (patched, steps)


def test_a_returned_roster_state_is_not_changed_by_later_resumes(tmp_path):
    journal = _RosterJournal(5, 60)
    steps = list(_live_steps(journal, 5))
    states = [journal_view.session_fold(tmp_path, ops, e) for ops, e in steps]
    for (ops, entries), state in zip(steps, states, strict=True):
        assert state == labels.fold(ops, entries)


def _clustered(lines: int, members=MEMBERS):
    entries = [(f"line_{i}", "mic" if i % 3 else "sys") for i in range(lines)]
    ops = [{"op": "roster", "members": members, "op_id": "r", "ts": 0.0}]
    for i, (eid, source) in enumerate(entries):
        ops.append(
            {
                "op": "detect",
                "entry_id": eid,
                "speaker_id": "ls:1" if source == "mic" else "ls:2",
                "confidence": 0.9,
                "cluster": f"c:{source}:1",
                "op_id": f"d{i}",
                "ts": 1.0 + i,
            }
        )
    return ops, entries


def _detect(eid: str, n: int, **extra) -> dict:
    return {
        "op": "detect",
        "entry_id": eid,
        "speaker_id": "ls:3",
        "confidence": 0.9,
        "op_id": f"x{n}",
        "ts": 1000.0 + n,
        **extra,
    }


def test_a_detect_on_a_human_pick_refolds(tmp_path, monkeypatch):
    """The pick's cluster decides the human-bind seeds, so it is not resumed."""
    ops, entries = _clustered(30)
    ops.append(
        {
            "op": "bind",
            "source": "mic",
            "cluster": "c:mic:1",
            "member": "ls:3",
            "by": "human",
            "entry_id": "line_4",
            "op_id": "b",
            "ts": 500.0,
        }
    )
    ops.append({"op": "split", "entry_id": "line_4", "at_words": [1], "op_id": "s"})
    folds = _counting_folds(monkeypatch)
    journal_view.session_fold(tmp_path, ops, entries)
    ops = [*ops, _detect("line_7", 1, cluster="c:mic:1")]
    _same(journal_view.session_fold(tmp_path, ops, entries), labels.fold(ops, entries))
    assert len(folds) == 1  # an ordinary line resumes
    ops = [*ops, _detect("line_4", 2, cluster="c:mic:2")]
    got = journal_view.session_fold(tmp_path, ops, entries)
    _same(got, labels.fold(ops, entries))
    assert len(folds) == 2
    assert "line_4" not in got.human_entries  # the pick left its cluster


def test_a_detect_that_names_a_speaker_resumes_exactly(tmp_path, monkeypatch):
    """A new name reaches every line of its speaker through the name match."""
    ops, entries = _clustered(30)
    ops += [
        {
            "op": "detect",
            "entry_id": f"line_{i}",
            "speaker_id": "ls:9",
            "op_id": f"o{i}",
        }
        for i in (5, 8)
    ]
    folds = _counting_folds(monkeypatch)
    journal_view.session_fold(tmp_path, ops, entries)
    ops = [*ops, {**_detect("line_20", 1), "speaker_id": "ls:9", "name": "c"}]
    got = journal_view.session_fold(tmp_path, ops, entries)
    _same(got, labels.fold(ops, entries))
    assert len(folds) == 1
    assert got.assignments["line_5"] == "ls:3"  # "c" matches member C


def test_duplicate_entry_ids_resume_exactly(tmp_path):
    ops, entries = _clustered(40)
    entries.insert(12, entries[30])
    entries.insert(3, entries[8])
    for k in range(1, 8):
        ops = [*ops, _detect(f"line_{k * 5}", k, cluster="c:mic:9")]
        new = [*entries, (f"line_{40 + k}", "sys")]
        entries = new
        got = journal_view.session_fold(tmp_path, ops, entries)
        _same(got, labels.fold(ops, entries))


def test_sys_only_open_mic_detects_resume_exactly(tmp_path, monkeypatch):
    """An open-source Mic voice under a SYS-only roster stays open when resumed."""
    ops, entries = _clustered(20, SYS_ONLY)
    folds = _counting_folds(monkeypatch)
    journal_view.session_fold(tmp_path, ops, entries)
    ops = [*ops, _detect("line_4", 1, speaker_id="ls:7", open_source=True)]
    got = journal_view.session_fold(tmp_path, ops, entries)
    _same(got, labels.fold(ops, entries))
    assert (got.assignments["line_4"], "ls:7" in got.speakers) == ("ls:7", True)
    entries = [*entries, ("line_20", "mic")]
    ops = [*ops, _detect("line_20", 2, speaker_id="ls:7", open_source=True)]
    _same(journal_view.session_fold(tmp_path, ops, entries), labels.fold(ops, entries))
    assert len(folds) == 1
    # A detect journaled before its line: the line's arrival refolds.
    ops = [*ops, _detect("line_21", 3, speaker_id="ls:8", open_source=True)]
    _same(journal_view.session_fold(tmp_path, ops, entries), labels.fold(ops, entries))
    entries = [*entries, ("line_21", "mic")]
    got = journal_view.session_fold(tmp_path, ops, entries)
    _same(got, labels.fold(ops, entries))
    assert (len(folds), "ls:8" in got.speakers) == (2, True)


def test_roster_resume_scans_each_detect_once(tmp_path, monkeypatch):
    """No journal rescans: one roster run, each appended detect taken once."""
    runs: list[roster_run.RosterRun] = []
    taken = [0]
    carries: list[StickyCarry] = []

    class CountingRun(roster_run.RosterRun):
        def __init__(self, *args):
            super().__init__(*args)
            runs.append(self)

        def apply_detect(self, op):
            taken[0] += 1
            super().apply_detect(op)

    class Counting(StickyCarry):
        def __init__(self, *args):
            super().__init__(*args)
            carries.append(self)

    monkeypatch.setattr(fold_module, "RosterRun", CountingRun)
    monkeypatch.setattr(fold_module, "StickyCarry", Counting)
    per_update = {}
    for lines in (500, 2_000):
        journal_view.reset()
        runs.clear()
        carries.clear()
        ops, entries = _clustered(lines + 60)
        cut = lines + 1  # the roster op and the first ``lines`` detects
        journal_view.session_fold(tmp_path, ops[:cut], entries[:lines])
        taken[0], start = 0, carries[-1].visits
        for k in range(cut + 1, len(ops) + 1):
            state = journal_view.session_fold(tmp_path, ops[:k], entries[: k - 1])
        assert (len(runs), len(carries)) == (1, 1)
        assert taken[0] == len(ops) - cut
        assert state == labels.fold(ops, entries)
        per_update[lines] = (carries[-1].visits - start) / (len(ops) - cut)
    assert per_update[2_000] <= per_update[500] * 1.1 + 0.5, per_update

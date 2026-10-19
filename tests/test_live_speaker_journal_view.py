"""A live session's resumed speaker fold equals the full fold, at flat cost."""

from __future__ import annotations

import json
import random

import pytest

import scarecrow.live_source_entries as source_cache
import scarecrow.live_speaker_fold as fold_module
import scarecrow.live_speaker_journal_reads as journal_reads
import scarecrow.live_speaker_journal_view as journal_view
import scarecrow.live_speaker_labels as labels
import scarecrow.live_speaker_metadata_ops as metadata_ops
from scarecrow.live_speaker_carry import StickyCarry
from scarecrow.live_speaker_changes import active_ops, canonicalizer
from scarecrow.live_speaker_metadata_ops import fold_metadata, roster_identity
from scarecrow.live_speaker_roster import current_members, referenced_ids
from tests._fold_reference import fold as reference_fold
from tests.test_live_speaker_fold_carry import _Journal


@pytest.fixture(autouse=True)
def _empty_caches():
    journal_view.reset()
    journal_reads._CACHE.clear()
    source_cache._SOURCE_CACHE.clear()
    yield
    journal_view.reset()
    journal_reads._CACHE.clear()
    source_cache._SOURCE_CACHE.clear()


def _same(got, expected):
    assert got == expected
    assert list(got.speakers) == list(expected.speakers)
    assert list(got.assignments) == list(expected.assignments)


def _live_steps(journal: _Journal, seed: int):
    """``(ops, entries)`` as a live session sees them, one journal write at a time."""
    rng = random.Random(seed)
    ops, seen = journal.build(), 0
    for k in range(len(ops) + 1):
        frontier = journal.at[k - 1] + 1 if k else 0
        # The transcript sometimes runs ahead of the journal.
        seen = max(seen, min(len(journal.entries), frontier + rng.randrange(3)))
        yield ops[:k], journal.entries[:seen]


@pytest.mark.parametrize("seed", range(30))
def test_resumed_fold_equals_the_full_fold_at_every_write(tmp_path, monkeypatch, seed):
    journal = _Journal(seed, 150, roster=seed % 5 == 4, duplicates=seed % 7 == 6)
    copies = seed % 3 == 2  # ops re-read as new objects: matched by value
    full = []
    original = journal_view.fold_active
    monkeypatch.setattr(
        journal_view,
        "fold_active",
        lambda *args, **kw: full.append(1) or original(*args, **kw),
    )
    steps = 0
    for step, (ops, entries) in enumerate(_live_steps(journal, seed)):
        given = [dict(op) for op in ops] if copies else ops
        got = journal_view.session_fold(tmp_path, given, entries)
        expected = labels.fold(ops, entries)
        _same(got, expected)
        if step % 9 == 0:
            assert got == reference_fold(ops, entries)
        steps += 1
    if seed % 5 != 4:
        # Open-set journals resume most writes; human ops still refold.
        assert len(full) < steps / 4, (len(full), steps)
    else:
        assert len(full) == steps


def test_a_returned_state_is_not_changed_by_later_resumes(tmp_path):
    journal = _Journal(3, 60, roster=False, duplicates=False)
    steps = list(_live_steps(journal, 3))
    states = [journal_view.session_fold(tmp_path, ops, e) for ops, e in steps]
    for (ops, entries), state in zip(steps, states, strict=True):
        assert state == labels.fold(ops, entries)


def test_facts_equal_the_whole_journal_functions(tmp_path):
    journal = _Journal(11, 200, roster=False, duplicates=False)
    ops = journal.build()
    ops.insert(40, {"op": "roster", "members": [], "op_id": "r", "ts": 0.5})
    for end in range(0, len(ops) + 1, 13):
        prefix = ops[:end]
        facts = journal_view.journal_facts(tmp_path, prefix)
        active = active_ops(prefix)
        canon = canonicalizer(prefix)
        ids = {i for op in prefix for i in referenced_ids(op)} | {"ls:9", "ls:mic"}
        assert {i: facts.canon(i) for i in ids} == {i: canon(i) for i in ids}
        assert list(facts.human) == [op for op in active if op["op"] != "detect"]
        assert list(facts.members) == current_members(prefix)
        assert facts.next_speaker_id == labels.next_speaker_id(prefix)
        assert roster_identity(list(facts.raw_human)) == roster_identity(prefix)
        members = list(facts.members)
        assert fold_metadata(prefix, members, None, active=list(facts.human)) == (
            fold_metadata(prefix, members, None)
        )


def _detect_journal(lines: int) -> tuple[list[dict], list[tuple[str, str]]]:
    rng = random.Random(lines)
    entries = [(f"line_{i}", rng.choice(["mic", "sys"])) for i in range(lines)]
    journal = _Journal(lines, 0, roster=False, duplicates=False)
    journal.entries = entries
    for i, (eid, _) in enumerate(entries):
        journal.add({"op": "detect", "entry_id": eid, "speaker_id": f"ls:{i % 4 + 1}"})
        if i % 40 == 39:  # a voice stabilizing over its earlier lines
            for back in (i - 3, i - 2):
                journal.detect(entries[back][0], provisional=True)
    return journal.ops, entries


def test_resumed_work_per_update_is_flat(tmp_path, monkeypatch):
    """Per write, a resume visits a bounded number of lines whatever n is."""
    carries: list[StickyCarry] = []

    class Counting(StickyCarry):
        def __init__(self, *args):
            super().__init__(*args)
            carries.append(self)

    monkeypatch.setattr(fold_module, "StickyCarry", Counting)
    updates, per_update = 80, {}
    for lines in (500, 2_000, 4_000):
        journal_view.reset()
        carries.clear()
        ops, entries = _detect_journal(lines + updates)
        cut = next(k for k, op in enumerate(ops) if op["entry_id"] == f"line_{lines}")
        journal_view.session_fold(tmp_path, ops[:cut], entries[:lines])
        start, seen = carries[-1].visits, lines
        for k in range(cut + 1, len(ops) + 1):
            seen = max(seen, 1 + int(ops[k - 1]["entry_id"].removeprefix("line_")))
            state = journal_view.session_fold(tmp_path, ops[:k], entries[:seen])
        view = journal_view.journal_view(tmp_path, ops)
        assert (view.folds, len(carries)) == (1, 1)
        assert state == labels.fold(ops, entries[:seen])
        per_update[lines] = (carries[-1].visits - start) / view.resumes
    assert per_update[4_000] <= per_update[500] * 1.1 + 0.5, per_update
    assert per_update[4_000] < 6, per_update


def _session(directory, lines):
    directory.mkdir()
    (directory / "transcript.jsonl").write_text(
        "".join(
            json.dumps({"type": "transcript", "text": f"words {i}", "source": "mic"})
            + "\n"
            for i in range(lines)
        )
    )
    main = {"op": "detect", "entry_id": f"line_{lines - 1}", "confidence": 0.9}
    return labels.append_op(directory, main, create_new=True)["speaker_id"]


@pytest.mark.parametrize("lines", [300, 1_200])
def test_backfill_admits_k_ops_with_one_fold(tmp_path, monkeypatch, lines):
    """k earlier-line detections cost one fold plus k resumes, not k folds."""
    directory = tmp_path / "session"
    speaker = _session(directory, lines)
    folds: list[int] = []
    original = journal_view.JournalView._fold

    def counted(self, entries):
        folds.append(len(entries))
        return original(self, entries)

    monkeypatch.setattr(journal_view.JournalView, "_fold", counted)
    k = 25
    operations = [
        {
            "op": "detect",
            "entry_id": f"line_{lines - 2 - i}",
            "speaker_id": speaker,
            "confidence": 0.9,
            "provisional": True,
        }
        for i in range(k)
    ]
    with labels.journal_transaction(directory) as transaction:
        results = labels.append_backfill(directory, operations, transaction=transaction)
    assert all(isinstance(item, dict) for item in results)
    assert len(folds) <= 1, folds
    ops = labels.read_ops(directory)[0]
    entries = labels.speaker_entries(source_cache.current_source_entries(directory))
    assert journal_view.session_fold(directory, ops, entries) == labels.fold(
        ops, entries
    )


def _searched_snapshot(state, max_bytes):
    """The binary search the bounded walk replaced: the reference result."""
    payload = metadata_ops.snapshot(state, max_bytes=10**9)
    size = lambda data: len(json.dumps(data, separators=(",", ":")).encode())  # noqa: E731
    if size(payload) <= max_bytes:
        return payload
    payload["truncated"], payload["assignments"] = True, {}
    while size(payload) > max_bytes and payload["speakers"]:
        payload["speakers"] = payload["speakers"][1:]
    items = list(state.assignments.items())
    low, high, best = 0, len(items), 0
    while low <= high:
        mid = (low + high) // 2
        payload["assignments"] = dict(items[-mid:] if mid else [])
        if size(payload) <= max_bytes:
            best, low = mid, mid + 1
        else:
            high = mid - 1
    payload["assignments"] = dict(items[-best:] if best else [])
    return payload


@pytest.mark.parametrize("seed", range(6))
def test_truncated_snapshot_keeps_what_the_search_kept(seed):
    rng = random.Random(seed)
    journal = _Journal(seed, 400, roster=False, duplicates=False)
    journal.entries = [
        (f"línea_{i}" if i % 7 else f"line_{i}", s)
        for i, s in ((i, src) for i, (_, src) in enumerate(journal.entries))
    ]
    state = labels.fold(journal.build(), journal.entries)
    for max_bytes in (rng.randrange(40, 400), rng.randrange(400, 9_000), 65536):
        got = metadata_ops.snapshot(state, max_bytes=max_bytes)
        assert got == _searched_snapshot(state, max_bytes)
        assert list(got["assignments"]) == list(
            _searched_snapshot(state, max_bytes)["assignments"]
        )

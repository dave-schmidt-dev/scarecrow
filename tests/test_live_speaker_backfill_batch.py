"""Batched speaker backfill journals what one append per op did, in one fsync."""

from __future__ import annotations

import json

import pytest

import scarecrow.live_source_entries as source_cache
import scarecrow.live_speaker_journal_reads as journal_reads
import scarecrow.live_speaker_labels as labels

LINES = 8


@pytest.fixture(autouse=True)
def _empty_caches():
    journal_reads._CACHE.clear()
    source_cache._SOURCE_CACHE.clear()
    yield
    journal_reads._CACHE.clear()
    source_cache._SOURCE_CACHE.clear()


def _session(directory):
    directory.mkdir()
    (directory / "transcript.jsonl").write_text(
        "".join(
            json.dumps({"type": "transcript", "text": f"words {i}", "source": "mic"})
            + "\n"
            for i in range(LINES)
        )
    )
    main = {"op": "detect", "entry_id": f"line_{LINES - 1}", "confidence": 0.9}
    return directory, labels.append_op(directory, main, create_new=True)


def _backfill(speaker_id, kind, *, refused_at=None):
    ops = []
    for i in range(LINES - 1):
        entry = "line_missing" if i == refused_at else f"line_{i}"
        ops.append(
            {
                "op": "detect",
                "entry_id": entry,
                "speaker_id": speaker_id,
                "confidence": 0.9,
                kind: True,
            }
        )
    return ops


def _per_op(directory, operations):
    """The pre-batch backfill: one ``append_op`` per op, refusals skipped."""
    results = []
    for operation in operations:
        try:
            results.append(labels.append_op(directory, operation))
        except ValueError as exc:
            results.append(exc)
    return results


def _comparable(directory):
    return [
        {k: v for k, v in op.items() if k not in {"op_id", "ts"}}
        for op in labels.read_ops(directory)[0]
    ]


@pytest.mark.parametrize("kind", ["provisional", "promotion"])
def test_batch_journals_what_per_op_appends_did(tmp_path, kind):
    old_dir, old_main = _session(tmp_path / "old")
    new_dir, new_main = _session(tmp_path / "new")
    speaker = old_main["speaker_id"]
    assert new_main["speaker_id"] == speaker
    operations = _backfill(speaker, kind, refused_at=3)

    old = _per_op(old_dir, operations)
    with labels.journal_transaction(new_dir) as transaction:
        new = labels.append_backfill(new_dir, operations, transaction=transaction)

    assert [type(r) for r in new] == [type(r) for r in old]
    assert isinstance(new[3], ValueError)
    assert _comparable(new_dir) == _comparable(old_dir)
    assert len(_comparable(new_dir)) == LINES - 1  # main plus six admitted


@pytest.mark.parametrize("count", [1, 3, 6])
def test_backfill_costs_one_fsync_however_many_ops(tmp_path, monkeypatch, count):
    directory, main = _session(tmp_path / "s")
    fsyncs = []
    monkeypatch.setattr(labels, "full_fsync", lambda fd: fsyncs.append(fd))
    operations = _backfill(main["speaker_id"], "provisional")[:count]
    with labels.journal_transaction(directory) as transaction:
        results = labels.append_backfill(directory, operations, transaction=transaction)
    assert all(isinstance(r, dict) for r in results)
    assert len(fsyncs) == 1
    assert len(labels.read_ops(directory)[0]) == count + 1


def test_empty_backfill_writes_nothing(tmp_path, monkeypatch):
    directory, _ = _session(tmp_path / "s")
    fsyncs = []
    monkeypatch.setattr(labels, "full_fsync", lambda fd: fsyncs.append(fd))
    with labels.journal_transaction(directory) as transaction:
        assert labels.append_backfill(directory, [], transaction=transaction) == []
    assert fsyncs == []

"""The speaker journal's source cache parses only appended lines, exactly."""

from __future__ import annotations

import json
import os
import random

import pytest

import scarecrow.live_source_entries as source_cache
import scarecrow.recording_document_io as document_io
from scarecrow.annotations import DELETE_EVENT, UPDATE_EVENT
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.session.archive_turn_spans import JOURNAL_NAME


@pytest.fixture(autouse=True)
def _empty_cache():
    source_cache._SOURCE_CACHE.clear()
    yield
    source_cache._SOURCE_CACHE.clear()


def _line(event: dict) -> bytes:
    return (json.dumps(event, ensure_ascii=False) + "\n").encode()


class _Writer:
    """Random transcript growth with every shape the live writer produces."""

    def __init__(self, seed: int) -> None:
        self.rng, self.index, self.notes, self.operations = (
            random.Random(seed),
            0,
            [],
            0,
        )

    def event(self) -> bytes:
        rng, i = self.rng, self.index
        self.index += 1
        roll = rng.random()
        if roll < 0.03:
            return b"\n"
        if roll < 0.06:
            return _line({"type": "session_status", "state": "recording"})
        if roll < 0.08:
            return _line({"type": "segment_boundary", "segment": i})
        if roll < 0.10:
            note = f"n{i}"
            self.notes.append(note)
            return _line(
                {
                    "type": "note",
                    "annotation_id": note,
                    "tag": "NOTE",
                    "text": f"note {i}",
                }
            )
        if roll < 0.12 and self.notes:
            self.operations += 1
            kind = rng.choice([UPDATE_EVENT, DELETE_EVENT])
            event = {
                "type": kind,
                "annotation_id": rng.choice(self.notes),
                "operation_id": f"op{self.operations}",
            }
            if kind == UPDATE_EVENT:
                event["text"] = f"edited {i}"
            return _line(event)
        words = [
            [i + w * 0.3, i + w * 0.3 + 0.25, f"w{w}"] for w in range(rng.randrange(5))
        ]
        event = {
            "type": "transcript",
            "text": " ".join(word[2] for word in words)
            or rng.choice(["café", "yeah", "naïve"]),
            "elapsed": float(i),
            "source": rng.choice(["mic", "sys"]),
        }
        if words:
            event["words"] = words
        if rng.random() < 0.2:
            event["speaker"] = "Ann"
        return _line(event)


def _same(session) -> list:
    """Cached entries, asserted equal to (or failing exactly like) a full parse."""
    try:
        expected = document_io.load_source_entries(session)[1]
    except RecordingDocumentError as exc:
        with pytest.raises(type(exc)):
            source_cache.current_source_entries(session)
        return []
    got = source_cache.current_source_entries(session)
    assert list(got) == expected
    return expected


def test_random_growth_matches_a_full_parse_at_every_step(tmp_path, monkeypatch):
    extended, original_extend = [], source_cache._extend
    monkeypatch.setattr(
        source_cache,
        "_extend",
        lambda *args: (lambda got: (extended.append(got is not None), got)[1])(
            original_extend(*args)
        ),
    )
    source = tmp_path / "transcript.jsonl"
    source.write_bytes(b"")
    writer = _Writer(3)
    torn = b""
    for step in range(2_200):
        chunk = torn + writer.event()
        torn = b""
        if step % 97 == 13:
            # A line lands in two writes; the cache must not trust the torn half.
            chunk, torn = chunk[: len(chunk) // 2], chunk[len(chunk) // 2 :]
        with source.open("ab") as handle:
            handle.write(chunk)
        if step % 401 == 400 and not torn:
            # Tail recovery: same inode, truncated and rewritten longer.
            data = source.read_bytes()
            with source.open("r+b") as handle:
                handle.truncate(data.rindex(b"\n", 0, len(data) // 2) + 1)
                handle.seek(0, os.SEEK_END)
                handle.write(
                    b"\n" + _line({"type": "transcript", "text": "recovered"}) * 40
                )
        if step == 1_500:
            (tmp_path / JOURNAL_NAME).write_text("")
        if step == 1_510:
            (tmp_path / JOURNAL_NAME).unlink()
        _same(tmp_path)
    assert len(_same(tmp_path)) > 500
    # Most steps took the append path; the rest fell back to a full parse.
    assert sum(extended) > 1_500 and not all(extended)


def test_appends_parse_only_the_new_line(tmp_path, monkeypatch):
    """Per-append parse work is the same at 300, 1,200 and 2,400 lines."""
    source = tmp_path / "transcript.jsonl"
    full, parsed = [], []
    original_load, original_parse = (
        document_io.load_source_entries,
        document_io.parse_source_entries,
    )
    monkeypatch.setattr(
        document_io,
        "load_source_entries",
        lambda session: (full.append(session), original_load(session))[1],
    )
    monkeypatch.setattr(
        document_io,
        "parse_source_entries",
        lambda data: (parsed.append(len(data)), original_parse(data))[1],
    )

    def event(i):
        return _line(
            {
                "type": "transcript",
                "text": f"line {i:06d}",
                "elapsed": 1.0,
                "source": "mic",
            }
        )

    source.write_bytes(event(0))
    source_cache.current_source_entries(tmp_path)
    work = {}
    for i in range(1, 2_401):
        with source.open("ab") as handle:
            handle.write(event(i))
        parsed.clear()
        entries = source_cache.current_source_entries(tmp_path)
        work[i] = list(parsed)
        assert entries[-1].entry_id == f"line_{i}"
    assert len(full) == 1
    assert work[300] == work[1_200] == work[2_400] == [len(event(0))]
    assert list(entries) == original_load(tmp_path)[1]

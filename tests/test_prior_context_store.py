"""Prior-context identity and link sidecar contracts (FEAT-PRIOR-CONTEXT P0)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from scarecrow.prior_context import identity, store
from scarecrow.prior_context.store import (
    CONFIRMED,
    DENIED,
    REMOVED,
    Link,
    PriorContextStoreError,
    read_links,
    record_decision,
)
from scarecrow.session import Session

OTHER = "rk:" + "a" * 64
THIRD = "rk:" + "b" * 64


def _recording(root: Path, name: str = "2026-10-01_10-00-00") -> Path:
    path = root / name
    path.mkdir(parents=True)
    start = {
        "type": "session_start",
        "schema_version": 1,
        "timestamp": "2026-10-01T10:00:00",
        "session_dir": str(path),
    }
    (path / "transcript.jsonl").write_text(json.dumps(start) + "\n")
    return path


def test_key_is_hash_of_raw_session_start_line(tmp_path):
    path = _recording(tmp_path)
    raw = (path / "transcript.jsonl").read_bytes().rstrip(b"\n")
    assert identity.recording_key(path) == ("rk:" + hashlib.sha256(raw).hexdigest())
    assert identity.is_recording_key(identity.recording_key(path))


def test_key_ignores_later_lines(tmp_path):
    path = _recording(tmp_path)
    before = identity.recording_key(path)
    with (path / "transcript.jsonl").open("a") as handle:
        handle.write(json.dumps({"type": "transcript", "text": "hi"}) + "\n")
    assert identity.recording_key(path) == before


def test_key_survives_live_rename_and_sidecar_moves(tmp_path):
    session = Session(base_dir=tmp_path)
    before = identity.recording_key(session.session_dir)
    record_decision(session.session_dir, Link(OTHER, CONFIRMED, title="Kickoff"))
    session.rename("Weekly sync")
    session.finalize()
    assert session.session_dir.name.endswith("_weekly-sync")
    assert identity.recording_key(session.session_dir) == before
    assert [x.target_key for x in read_links(session.session_dir).confirmed()] == [
        OTHER
    ]


def test_key_survives_deferred_rename(tmp_path):
    session = Session(base_dir=tmp_path)
    before = identity.recording_key(session.session_dir)
    record_decision(session.session_dir, Link(OTHER, DENIED))
    session.set_pending_name("Design review")
    session.finalize()
    session.finalize_rename()
    assert session.session_dir.name.endswith("_design-review")
    assert identity.recording_key(session.session_dir) == before
    assert read_links(session.session_dir).get(OTHER).state == DENIED


def test_import_without_session_start_hashes_whole_transcript(tmp_path):
    path = tmp_path / "imported"
    path.mkdir()
    data = b'{"type": "transcript", "text": "hello"}\n'
    (path / "transcript.jsonl").write_bytes(data)
    assert identity.recording_key(path) == "rk:" + hashlib.sha256(data).hexdigest()


def test_live_transcript_without_session_start_has_no_key(tmp_path):
    path = tmp_path / "live"
    path.mkdir()
    (path / "transcript.jsonl").write_text('{"type": "transcript"}\n')
    (path / ".active").write_text("{}")
    assert identity.recording_key(path) is None


@pytest.mark.parametrize("case", ["absent", "empty", "symlink"])
def test_unusable_transcript_has_no_key(tmp_path, case):
    path = tmp_path / "rec"
    path.mkdir()
    if case == "empty":
        (path / "transcript.jsonl").write_bytes(b"")
    elif case == "symlink":
        real = _recording(tmp_path, "real")
        os.symlink(real / "transcript.jsonl", path / "transcript.jsonl")
    assert identity.recording_key(path) is None


def test_absent_sidecar_reads_as_no_links(tmp_path):
    path = _recording(tmp_path)
    result = read_links(path)
    assert result.links == ()
    assert result.recording_key == identity.recording_key(path)


def test_write_is_atomic_private_and_round_trips(tmp_path):
    path = _recording(tmp_path)
    record_decision(
        path,
        Link(
            OTHER,
            CONFIRMED,
            address="2026-09-01_09-00-00_kickoff",
            title="Kickoff",
            date="2026-09-01",
            decided_at="2026-10-01T10:05:00",
            signals=("participants", "title"),
            score=0.62,
        ),
    )
    sidecar = path / store.FILENAME
    assert oct(sidecar.stat().st_mode & 0o777) == "0o600"
    assert not [p for p in path.iterdir() if p.name.endswith(".tmp")]
    value = json.loads(sidecar.read_text())
    assert value["schema"] == 1
    assert value["recording_key"] == identity.recording_key(path)
    link = read_links(path).get(OTHER)
    assert link.title == "Kickoff"
    assert link.signals == ("participants", "title")
    assert link.score == pytest.approx(0.62)


def test_later_decision_replaces_earlier_for_same_pair(tmp_path):
    path = _recording(tmp_path)
    record_decision(path, Link(OTHER, CONFIRMED))
    record_decision(path, Link(THIRD, CONFIRMED))
    record_decision(path, Link(OTHER, REMOVED))
    result = read_links(path)
    assert [x.target_key for x in result.confirmed()] == [THIRD]
    assert result.decided_keys() == {OTHER, THIRD}


@pytest.mark.parametrize(
    "content",
    [b"{not json", b"[]", b"\xff\xfe", b'{"schema": 1, "links": "x"}'],
)
def test_corrupt_sidecar_reads_as_no_links(tmp_path, content):
    path = _recording(tmp_path)
    (path / store.FILENAME).write_bytes(content)
    assert read_links(path).links == ()


def test_oversized_sidecar_reads_as_no_links(tmp_path):
    path = _recording(tmp_path)
    record_decision(path, Link(OTHER, CONFIRMED))
    sidecar = path / store.FILENAME
    sidecar.write_bytes(sidecar.read_bytes() + b" " * store.MAX_BYTES)
    assert read_links(path).links == ()


def test_unknown_schema_fails_closed_for_read_and_write(tmp_path):
    path = _recording(tmp_path)
    future = {"schema": 2, "recording_key": identity.recording_key(path)}
    (path / store.FILENAME).write_text(json.dumps(future))
    assert read_links(path).links == ()
    with pytest.raises(PriorContextStoreError, match="unknown_schema"):
        record_decision(path, Link(OTHER, CONFIRMED))
    assert json.loads((path / store.FILENAME).read_text()) == future


def test_sidecar_of_another_recording_is_ignored(tmp_path):
    first = _recording(tmp_path, "2026-10-01_10-00-00")
    second = _recording(tmp_path, "2026-10-02_10-00-00")
    record_decision(first, Link(OTHER, CONFIRMED))
    (second / store.FILENAME).write_bytes((first / store.FILENAME).read_bytes())
    assert read_links(second).links == ()


def test_invalid_records_are_dropped_not_fatal(tmp_path):
    path = _recording(tmp_path)
    own = identity.recording_key(path)
    value = {
        "schema": 1,
        "recording_key": own,
        "links": [
            {"target_key": "bad", "state": CONFIRMED},
            {"target_key": OTHER, "state": "maybe"},
            {"target_key": own, "state": CONFIRMED},
            {"target_key": THIRD, "state": CONFIRMED, "unknown_key": 1},
        ],
    }
    (path / store.FILENAME).write_text(json.dumps(value))
    assert [x.target_key for x in read_links(path).links] == [THIRD]


def test_self_link_and_invalid_values_are_refused(tmp_path):
    path = _recording(tmp_path)
    with pytest.raises(PriorContextStoreError, match="self_link"):
        record_decision(path, Link(identity.recording_key(path), CONFIRMED))
    with pytest.raises(PriorContextStoreError, match="invalid_link"):
        record_decision(path, Link("rk:nothex", CONFIRMED))
    with pytest.raises(PriorContextStoreError, match="invalid_link"):
        record_decision(path, Link(OTHER, "pending"))
    assert not (path / store.FILENAME).exists()


def test_recording_without_identity_refuses_writes(tmp_path):
    path = tmp_path / "rec"
    path.mkdir()
    with pytest.raises(PriorContextStoreError, match="no_recording_identity"):
        record_decision(path, Link(OTHER, CONFIRMED))


def test_hints_are_bounded_and_control_characters_removed(tmp_path):
    path = _recording(tmp_path)
    record_decision(
        path,
        Link(OTHER, CONFIRMED, title="A\x1b[31m" + "x" * 500, signals=("a\nb",)),
    )
    link = read_links(path).get(OTHER)
    assert "\x1b" not in link.title
    assert len(link.title) == store.MAX_TITLE_CHARS
    assert link.signals == ("ab",)


def test_link_count_is_bounded(tmp_path, monkeypatch):
    path = _recording(tmp_path)
    monkeypatch.setattr(store, "MAX_LINKS", 2)
    record_decision(path, Link(OTHER, DENIED))
    record_decision(path, Link(THIRD, DENIED))
    with pytest.raises(PriorContextStoreError, match="capacity"):
        record_decision(path, Link("rk:" + "c" * 64, DENIED))
    assert len(read_links(path).links) == 2


def test_byte_size_is_bounded(tmp_path, monkeypatch):
    path = _recording(tmp_path)
    monkeypatch.setattr(store, "MAX_BYTES", 600)
    record_decision(path, Link(OTHER, DENIED, title="t" * 150))
    with pytest.raises(PriorContextStoreError, match="capacity"):
        record_decision(path, Link(THIRD, DENIED, title="t" * 150))
    assert len(read_links(path).links) == 1

"""Shared durable atomic write helper: cleanup, permissions and sync ordering."""

from __future__ import annotations

import contextlib
import os
import stat

import pytest

from scarecrow import atomic_io


@pytest.fixture
def synced(monkeypatch):
    """Record every ``full_fsync`` target as ``("dir"|"file", path)``."""
    calls = []
    real = atomic_io.full_fsync

    def record(fd):
        kind = "dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        calls.append((kind, os.fstat(fd).st_ino))
        real(fd)

    monkeypatch.setattr(atomic_io, "full_fsync", record)
    return calls


def _leftovers(directory):
    return sorted(p.name for p in directory.iterdir() if p.name.endswith(".tmp"))


def test_write_replaces_contents_and_syncs_file_then_directory(tmp_path, synced):
    target = tmp_path / "doc.json"
    target.write_bytes(b"old")

    atomic_io.atomic_write_bytes(target, b"new")

    assert target.read_bytes() == b"new"
    assert [kind for kind, _ in synced] == ["file", "dir"]
    assert synced[-1][1] == tmp_path.stat().st_ino
    assert _leftovers(tmp_path) == []


def test_text_write_encodes(tmp_path):
    target = tmp_path / "summary.md"
    atomic_io.atomic_write_text(target, "café\n")
    assert target.read_bytes() == "café\n".encode()


def test_failure_before_replace_removes_temp_and_keeps_target(tmp_path, monkeypatch):
    target = tmp_path / "doc.json"
    target.write_bytes(b"old")

    def broken(fd):
        raise OSError("disk full")

    monkeypatch.setattr(atomic_io, "full_fsync", broken)
    with pytest.raises(OSError, match="disk full"):
        atomic_io.atomic_write_bytes(target, b"new")

    assert target.read_bytes() == b"old"
    assert _leftovers(tmp_path) == []


def test_failed_replace_removes_temp(tmp_path, monkeypatch):
    target = tmp_path / "doc.json"

    def deny(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(atomic_io.os, "replace", deny)
    with pytest.raises(PermissionError):
        atomic_io.atomic_write_bytes(target, b"new")

    assert not target.exists()
    assert _leftovers(tmp_path) == []


def test_publish_context_wraps_only_the_rename(tmp_path):
    target = tmp_path / "doc.json"
    seen = []

    @contextlib.contextmanager
    def publish():
        seen.append(target.exists())
        yield
        seen.append(target.read_bytes())

    atomic_io.atomic_write_bytes(target, b"new", publish=publish)
    assert seen == [False, b"new"]


def test_existing_permission_bits_are_preserved(tmp_path):
    target = tmp_path / "private.json"
    target.write_bytes(b"old")
    target.chmod(0o640)

    atomic_io.atomic_write_bytes(target, b"new")

    assert stat.S_IMODE(target.stat().st_mode) == 0o640


def test_new_file_uses_open_default_mode(tmp_path):
    target = tmp_path / "fresh.json"
    umask = os.umask(0o022)
    try:
        atomic_io.atomic_write_bytes(target, b"x")
    finally:
        os.umask(umask)
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


def test_explicit_mode_wins_over_existing_bits(tmp_path):
    target = tmp_path / "owner.json"
    target.write_bytes(b"old")
    target.chmod(0o644)

    atomic_io.atomic_write_bytes(target, b"new", mode=0o600)

    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_dir_fd_write_stays_in_pinned_directory(tmp_path, synced):
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        atomic_io.atomic_write_bytes("pinned.json", b"x", mode=0o600, dir_fd=directory)
        with pytest.raises(ValueError):
            atomic_io.atomic_write_bytes("../escape.json", b"x", dir_fd=directory)
    finally:
        os.close(directory)

    assert (tmp_path / "pinned.json").read_bytes() == b"x"
    assert stat.S_IMODE((tmp_path / "pinned.json").stat().st_mode) == 0o600
    assert [kind for kind, _ in synced] == ["file", "dir"]
    assert _leftovers(tmp_path) == []


def test_symlink_target_is_replaced_not_followed(tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_bytes(b"keep")
    link = tmp_path / "link.json"
    link.symlink_to(outside)

    atomic_io.atomic_write_bytes(link, b"new")

    assert outside.read_bytes() == b"keep"
    assert not link.is_symlink()
    assert link.read_bytes() == b"new"


def test_commit_temp_publishes_external_writer_output(tmp_path, synced):
    temporary = tmp_path / "audio.flac.tmp"
    temporary.write_bytes(b"flac")
    target = tmp_path / "audio.flac"

    atomic_io.commit_temp(temporary, target)

    assert target.read_bytes() == b"flac"
    assert not temporary.exists()
    assert [kind for kind, _ in synced] == ["file", "dir"]


def test_full_fsync_falls_back_when_full_sync_unsupported(tmp_path, monkeypatch):
    calls = []

    def unsupported(fd, op):
        calls.append(op)
        raise OSError(45, "Operation not supported")

    monkeypatch.setattr(atomic_io.fcntl, "fcntl", unsupported)
    with open(tmp_path / "f", "wb") as handle:
        handle.write(b"x")
        atomic_io.full_fsync(handle.fileno())

    if hasattr(atomic_io.fcntl, "F_FULLFSYNC"):
        assert calls == [atomic_io.fcntl.F_FULLFSYNC]


def test_full_fsync_propagates_plain_fsync_errors(monkeypatch):
    def fail(fd):
        raise OSError(5, "I/O error")

    monkeypatch.setattr(atomic_io.os, "fsync", fail)
    with pytest.raises(OSError, match="I/O error"):
        atomic_io.full_fsync(0)


JOURNAL_MODULES = (
    "scarecrow/summarizer/requests.py",
    "scarecrow/session/archive_turn_spans.py",
    "scarecrow/session/core.py",
    "scarecrow/live_speaker_labels.py",
    "scarecrow/recorder_writer.py",
)


@pytest.mark.parametrize("relative", JOURNAL_MODULES)
def test_append_journals_flush_the_drive_cache(relative):
    """ATOMIC-IO-JOURNALS: journals use full_fsync, never a bare os.fsync."""
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / relative).read_text()
    assert "os.fsync(" not in source
    assert "full_fsync(" in source


def test_request_journal_append_uses_full_fsync(tmp_path, monkeypatch):
    from scarecrow.summarizer import requests

    calls = []
    real = requests.full_fsync

    def record(fd):
        calls.append(stat.S_ISREG(os.fstat(fd).st_mode))
        real(fd)

    monkeypatch.setattr(requests, "full_fsync", record)
    journal = requests.RequestJournal(tmp_path / "calls.jsonl")
    journal.append({"kind": "request"})

    assert calls == [True]
    assert journal.read() == [{"kind": "request"}]

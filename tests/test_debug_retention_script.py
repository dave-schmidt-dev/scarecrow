"""CLI tests for scripts/debug_retention.py."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from scarecrow.session_layout import (
    LIVE_TRANSCRIPT_FORMAT,
    RECORDING_DOCUMENT_LOCK,
    create_state_dir,
)
from scripts import _debug_retention as retention
from scripts import _debug_retention_checks as checks
from scripts import debug_retention as cli
from tests._session_layout_support import write_transcript

NOW = datetime(2026, 11, 12, 12, 0, 0)
DAYS = 7
OLD_STAMP = "2026-10-01_10-00-00"
OLD_NAME = f"{OLD_STAMP}_meeting"
YOUNG_NAME = "2026-11-10_10-00-00_young"


def _old_mtime() -> float:
    return (NOW - timedelta(days=DAYS + 1)).timestamp()


def _touch_old(path: Path, data: bytes = b"x") -> Path:
    path.write_bytes(data)
    os.utime(path, (_old_mtime(), _old_mtime()))
    return path


def _make_settled(root: Path, name: str = OLD_NAME) -> Path:
    recording = root / name
    recording.mkdir(parents=True)
    create_state_dir(recording)
    write_transcript(recording)
    _touch_old(recording / "audio.flac", b"flac")
    return recording


def _add_allowlisted_child(recording: Path, child: str = "legacy-a") -> Path:
    parent = recording / "legacy_derivatives"
    parent.mkdir(exist_ok=True)
    folder = parent / child
    folder.mkdir()
    _touch_old(folder / "audio.flac", b"flac")
    _touch_old(folder / "legacy-provenance.json", b"{}")
    return folder


def _byte_snapshot(path: Path) -> dict[str, tuple]:
    """Every entry beneath ``path`` with kind and bytes (symlinks unfollowed)."""
    seen: dict[str, tuple] = {}
    for current, dirs, files in os.walk(path, followlinks=False):
        for entry in (*dirs, *files):
            full = Path(current) / entry
            key = full.relative_to(path).as_posix()
            if full.is_symlink():
                seen[key] = ("l", os.readlink(full))
            elif full.is_dir():
                seen[key] = ("d",)
            else:
                seen[key] = ("f", full.read_bytes())
    return seen


def run(tmp_path, capsys, *argv, running: bool = False):
    """Run the command; return ``(exit code, output text)``."""
    capsys.readouterr()
    code = cli.main(
        [str(arg) for arg in argv],
        runtime_running=lambda: running,
        log_dir=tmp_path / "logs",
        now=NOW,
    )
    return code, capsys.readouterr().out


def test_dry_run_changes_no_byte_writes_no_log_and_prints_plans(tmp_path, capsys):
    root = tmp_path / "recordings"
    root.mkdir()
    recording = _make_settled(root)
    _add_allowlisted_child(recording)
    cache = LIVE_TRANSCRIPT_FORMAT.at(recording)
    _touch_old(cache, b"{}")
    before = _byte_snapshot(root)
    log_path = tmp_path / "logs" / "debug_retention.log"

    code, out = run(tmp_path, capsys, "--root", root)
    assert code == 0, out
    assert before == _byte_snapshot(root)
    assert not log_path.exists()
    assert "legacy_derivatives/legacy-a/audio.flac" in out
    assert "legacy_derivatives/legacy-a/legacy-provenance.json" in out
    assert cache.relative_to(recording).as_posix() in out
    assert "totals legacy_audio:" in out
    assert "totals display_cache:" in out
    assert "overall totals legacy_audio:" in out
    assert "dry run:" in out


def test_apply_removes_exactly_planned_entries(tmp_path, capsys):
    root = tmp_path / "recordings"
    root.mkdir()
    recording = _make_settled(root)
    _add_allowlisted_child(recording)
    cache = LIVE_TRANSCRIPT_FORMAT.at(recording)
    _touch_old(cache, b"{}")
    keep = recording / "notes.txt"
    keep.write_bytes(b"keep me")
    plan = retention.plan_retention(recording, now=NOW, days=DAYS)
    planned = {item.relative_path for item in plan.removals}

    code, out = run(tmp_path, capsys, recording, "--apply")
    assert code == 0, out
    assert not (recording / "legacy_derivatives").exists()
    assert not cache.exists()
    assert keep.read_bytes() == b"keep me"
    after = checks.tree_manifest(recording)
    for rel in planned:
        assert rel not in after
    assert (tmp_path / "logs" / "debug_retention.log").is_file()
    assert "Keep the Scarecrow app closed" in out


def test_runtime_started_mid_run_refuses_later_recordings(tmp_path, capsys):
    root = tmp_path / "recordings"
    root.mkdir()
    first = _make_settled(root, f"{OLD_STAMP}_first")
    second = _make_settled(root, f"{OLD_STAMP}_second")
    _add_allowlisted_child(first)
    _add_allowlisted_child(second)
    calls = 0

    def runtime_running():
        nonlocal calls
        calls += 1
        return calls >= 3

    code = cli.main(
        ["--root", str(root), "--apply"],
        runtime_running=runtime_running,
        log_dir=tmp_path / "logs",
        now=NOW,
    )
    out = capsys.readouterr().out

    assert code == cli.EXIT_REFUSED_RUN, out
    assert "runtime is running" in out
    assert not (first / "legacy_derivatives").exists()
    assert (second / "legacy_derivatives" / "legacy-a" / "audio.flac").exists()


def test_recording_fence_contention_skips_apply(tmp_path, capsys):
    from scarecrow.session.rename_handoff import RecordingFence

    root = tmp_path / "recordings"
    root.mkdir()
    recording = _make_settled(root)
    _add_allowlisted_child(recording)
    permit = RecordingFence(root).acquire(recording.name)
    try:
        code, out = run(tmp_path, capsys, recording, "--apply")
    finally:
        permit.release()

    assert code == 0, out
    assert "recording is in use" in out
    assert (recording / "legacy_derivatives" / "legacy-a" / "audio.flac").exists()


def test_document_lock_is_held_during_unlink(tmp_path, capsys, monkeypatch):
    import fcntl

    root = tmp_path / "recordings"
    root.mkdir()
    recording = _make_settled(root)
    _add_allowlisted_child(recording)
    real_apply = cli.apply_retention
    observed_lock = False

    def check_lock(recording_path: Path, plan):
        nonlocal observed_lock
        lock_path = RECORDING_DOCUMENT_LOCK.at(recording_path)
        fd = os.open(lock_path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            observed_lock = True
        finally:
            os.close(fd)
        return real_apply(recording_path, plan)

    monkeypatch.setattr(cli, "apply_retention", check_lock)

    code, out = run(tmp_path, capsys, recording, "--apply")

    assert code == 0, out
    assert observed_lock
    assert not (recording / "legacy_derivatives").exists()


def test_refused_recording_reported_others_still_processed(tmp_path, capsys):
    root = tmp_path / "recordings"
    root.mkdir()
    good = _make_settled(root, OLD_NAME)
    _add_allowlisted_child(good)
    young = _make_settled(root, YOUNG_NAME)
    _add_allowlisted_child(young)

    code, out = run(tmp_path, capsys, "--root", root, "--apply")
    assert code == 0, out
    assert f"{YOUNG_NAME}: refused:" in out
    assert "folder name stamp is younger" in out
    assert not (good / "legacy_derivatives").exists()
    assert (young / "legacy_derivatives" / "legacy-a" / "audio.flac").exists()


def test_runtime_running_exits_nonzero_and_changes_nothing(tmp_path, capsys):
    root = tmp_path / "recordings"
    root.mkdir()
    recording = _make_settled(root)
    _add_allowlisted_child(recording)
    before = _byte_snapshot(root)

    code, out = run(tmp_path, capsys, "--root", root, "--apply", running=True)
    assert code == cli.EXIT_REFUSED_RUN
    assert "runtime is running" in out
    assert "scarecrow reprocess" in out
    assert before == _byte_snapshot(root)
    assert (recording / "legacy_derivatives" / "legacy-a" / "audio.flac").exists()


def test_reader_snapshot_drift_stops_and_leaves_later_untouched(
    tmp_path, capsys, monkeypatch
):
    root = tmp_path / "recordings"
    root.mkdir()
    first = _make_settled(root, f"{OLD_STAMP}_first")
    second = _make_settled(root, f"{OLD_STAMP}_second")
    _add_allowlisted_child(first)
    _add_allowlisted_child(second)
    real_snapshot = cli.reader_snapshot
    calls: list[Path] = []

    def flaky(recording: Path):
        snap = real_snapshot(recording)
        calls.append(recording)
        # Second call for the first recording is the post-apply check.
        if recording == first and calls.count(first) == 2:
            return {**snap, "registry_digest": "drifted-for-test"}
        return snap

    monkeypatch.setattr(cli, "reader_snapshot", flaky)
    before_second = _byte_snapshot(second)

    code, out = run(tmp_path, capsys, "--root", root, "--apply")
    assert code == cli.EXIT_FAILED, out
    assert first.name in out
    assert "reader snapshot changed" in out
    assert "stopping" in out
    assert before_second == _byte_snapshot(second)
    assert (second / "legacy_derivatives" / "legacy-a" / "audio.flac").exists()
    assert not (first / "legacy_derivatives").exists()


def test_manifest_change_beyond_plan_stops_and_leaves_later_untouched(
    tmp_path, capsys, monkeypatch
):
    root = tmp_path / "recordings"
    root.mkdir()
    first = _make_settled(root, f"{OLD_STAMP}_first")
    second = _make_settled(root, f"{OLD_STAMP}_second")
    _add_allowlisted_child(first)
    _add_allowlisted_child(second)
    real_apply = cli.apply_retention

    def apply_with_stray_write(recording: Path, plan):
        result = real_apply(recording, plan)
        (recording / "stray.txt").write_bytes(b"concurrent writer")
        return result

    monkeypatch.setattr(cli, "apply_retention", apply_with_stray_write)
    before_second = _byte_snapshot(second)

    code, out = run(tmp_path, capsys, "--root", root, "--apply")
    assert code == cli.EXIT_FAILED, out
    assert first.name in out
    assert "tree manifest changed beyond the plan" in out
    assert before_second == _byte_snapshot(second)


def test_kept_directory_is_reported_and_run_succeeds(tmp_path, capsys, monkeypatch):
    root = tmp_path / "recordings"
    root.mkdir()
    recording = _make_settled(root)
    _add_allowlisted_child(recording)
    other = recording / "legacy_derivatives" / "legacy-b"
    other.mkdir()
    _touch_old(other / "summary.md", b"owner edit")

    code, out = run(tmp_path, capsys, recording, "--apply")
    assert code == 0, out
    assert "removed 2 file(s)" in out
    assert (other / "summary.md").read_bytes() == b"owner edit"
    assert not (recording / "legacy_derivatives" / "legacy-a").exists()


def test_days_below_one_is_rejected(tmp_path, capsys):
    root = tmp_path / "recordings"
    root.mkdir()
    recording = _make_settled(root)
    _add_allowlisted_child(recording)
    before = _byte_snapshot(root)
    with pytest.raises(SystemExit) as raised:
        run(tmp_path, capsys, "--root", root, "--days", "0", "--apply")
    assert raised.value.code == 2
    assert before == _byte_snapshot(root)

"""Debug retention safety: identical copies, pinned removal, fail-closed checks."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.session_layout import create_state_dir
from scripts import _debug_retention as retention
from scripts import _debug_retention_checks as checks
from scripts import debug_retention as cli
from tests._session_layout_support import write_transcript

NOW = datetime(2026, 11, 12, 12, 0, 0)
DAYS = 7
OLD_NAME = "2026-10-01_10-00-00_meeting"
PROVENANCE = "legacy-provenance.json"


def _touch_old(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    old = (NOW - timedelta(days=DAYS + 1)).timestamp()
    os.utime(path, (old, old))
    return path


def _make_settled(root: Path) -> Path:
    recording = root / OLD_NAME
    recording.mkdir(parents=True)
    create_state_dir(recording)
    write_transcript(recording)
    _touch_old(recording / "audio.flac", b"flac")
    return recording


def _add_child(recording: Path, child: str, files: dict[str, bytes]) -> Path:
    folder = recording / "legacy_derivatives" / child
    folder.mkdir(parents=True)
    for name, data in files.items():
        _touch_old(folder / name, data)
    return folder


def _plan(recording: Path) -> retention.RetentionPlan:
    return retention.plan_retention(recording, now=NOW, days=DAYS)


def _byte_snapshot(path: Path) -> dict[str, bytes | None]:
    """Every entry beneath ``path`` with its bytes (None for a directory)."""
    return {
        entry.relative_to(path).as_posix(): (
            entry.read_bytes() if entry.is_file() else None
        )
        for entry in sorted(path.rglob("*"))
    }


def test_system_and_segment_copies_identical_to_the_root_are_planned(tmp_path):
    recording = _make_settled(tmp_path)
    _touch_old(recording / "audio_sys.flac", b"system")
    _touch_old(recording / "audio_seg2.flac", b"segment")
    _add_child(recording, "legacy-a", {"audio_sys.flac": b"system", PROVENANCE: b"{}"})
    _add_child(
        recording, "legacy-b", {"audio_seg2.flac": b"segment", PROVENANCE: b"{}"}
    )

    plan = _plan(recording)
    assert plan.kept == ()
    assert {item.relative_path for item in plan.removals} == {
        "legacy_derivatives/legacy-a/audio_sys.flac",
        f"legacy_derivatives/legacy-a/{PROVENANCE}",
        "legacy_derivatives/legacy-b/audio_seg2.flac",
        f"legacy_derivatives/legacy-b/{PROVENANCE}",
    }
    retention.apply_retention(recording, plan)
    assert not (recording / "legacy_derivatives").exists()
    assert (recording / "audio_sys.flac").read_bytes() == b"system"
    assert (recording / "audio_seg2.flac").read_bytes() == b"segment"


def test_copy_with_same_size_but_different_bytes_keeps_the_child_whole(tmp_path):
    recording = _make_settled(tmp_path)
    child = _add_child(
        recording, "legacy-a", {"audio.flac": b"flaX", PROVENANCE: b"{}"}
    )
    before = checks.tree_manifest(recording)

    plan = _plan(recording)
    assert plan.removals == ()
    assert [item.reason for item in plan.kept] == [
        "differs from the original at the recording root (audio.flac)"
    ]
    assert retention.apply_retention(recording, plan).removed == ()
    assert checks.tree_manifest(recording) == before
    assert (child / "audio.flac").read_bytes() == b"flaX"


def test_copy_without_an_original_at_the_root_keeps_the_child_whole(tmp_path):
    recording = _make_settled(tmp_path)
    _add_child(recording, "legacy-a", {"audio_sys.flac": b"system", PROVENANCE: b"{}"})
    before = checks.tree_manifest(recording)

    plan = _plan(recording)
    assert plan.removals == ()
    assert [item.reason for item in plan.kept] == [
        "no original at the recording root (audio_sys.flac)"
    ]
    assert checks.tree_manifest(recording) == before


def test_symlinked_original_at_the_root_keeps_the_child_whole(tmp_path):
    recording = _make_settled(tmp_path)
    target = _touch_old(tmp_path / "elsewhere.flac", b"system")
    (recording / "audio_sys.flac").symlink_to(target)
    _add_child(recording, "legacy-a", {"audio_sys.flac": b"system", PROVENANCE: b"{}"})

    plan = _plan(recording)
    assert plan.removals == ()
    assert "no original at the recording root" in plan.kept[0].reason


def test_child_left_with_only_the_provenance_note_is_finished_next_run(tmp_path):
    recording = _make_settled(tmp_path)
    _add_child(recording, "legacy-a", {PROVENANCE: b"{}"})

    plan = _plan(recording)
    assert [item.relative_path for item in plan.removals] == [
        f"legacy_derivatives/legacy-a/{PROVENANCE}"
    ]
    retention.apply_retention(recording, plan)
    assert not (recording / "legacy_derivatives").exists()


def test_directory_swapped_for_a_symlink_after_planning_removes_nothing(
    tmp_path, monkeypatch
):
    recording = _make_settled(tmp_path)
    child = _add_child(
        recording, "legacy-a", {"audio.flac": b"flac", PROVENANCE: b"{}"}
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    _touch_old(outside / "audio.flac", b"flac")
    _touch_old(outside / PROVENANCE, b"{}")
    plan = _plan(recording)
    assert len(plan.removals) == 2
    # Swap the child for a symlink, and make the re-plan miss it: this is the
    # window between the re-plan and the removal.
    stashed = tmp_path / "stashed"
    child.rename(stashed)
    child.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(retention, "plan_retention", lambda *_args, **_kwargs: plan)
    before_outside = _byte_snapshot(outside)

    with pytest.raises(retention.RetentionApplyError, match="cannot remove"):
        retention.apply_retention(recording, plan)
    assert _byte_snapshot(outside) == before_outside
    assert child.is_symlink()


def test_planned_path_that_climbs_out_of_the_recording_is_refused(
    tmp_path, monkeypatch
):
    recording = _make_settled(tmp_path)
    victim = _touch_old(tmp_path / "victim.txt", b"keep")
    plan = retention.RetentionPlan(
        removals=(
            retention.PlannedRemoval(
                "../victim.txt", retention.CATEGORY_DISPLAY_CACHE, 4
            ),
        ),
        now=NOW,
        days=DAYS,
    )
    monkeypatch.setattr(retention, "plan_retention", lambda *_args, **_kwargs: plan)

    with pytest.raises(retention.RetentionApplyError, match="escapes recording"):
        retention.apply_retention(recording, plan)
    assert victim.read_bytes() == b"keep"


def test_age_is_elapsed_time_with_an_aware_clock(tmp_path):
    recording = _make_settled(tmp_path)
    _add_child(recording, "legacy-a", {"audio.flac": b"flac", PROVENANCE: b"{}"})
    aware_now = NOW.astimezone()

    assert retention._cutoff(aware_now, DAYS) == aware_now.timestamp() - DAYS * 86_400
    plan = retention.plan_retention(recording, now=aware_now, days=DAYS)
    assert plan.refuse_reason is None
    assert len(plan.removals) == 2


def test_tree_manifest_raises_when_a_directory_cannot_be_listed(tmp_path):
    recording = _make_settled(tmp_path)
    locked = recording / "locked"
    locked.mkdir()
    locked.chmod(0o000)
    try:
        with pytest.raises(OSError):
            checks.tree_manifest(recording)
    finally:
        locked.chmod(0o700)


def test_reader_snapshot_creates_nothing_under_the_recordings_root(tmp_path):
    root = tmp_path / "recordings"
    recording = _make_settled(root)
    _add_child(recording, "legacy-a", {"audio.flac": b"flac", PROVENANCE: b"{}"})
    before = _byte_snapshot(root)

    snapshot = checks.reader_snapshot(recording)
    assert snapshot["membership_proven_count"] == "skipped: no ledger entry"
    assert _byte_snapshot(root) == before


def test_file_replaced_after_planning_is_not_removed(tmp_path, monkeypatch):
    recording = _make_settled(tmp_path)
    child = _add_child(recording, "legacy-a", {PROVENANCE: b"{}"})
    plan = _plan(recording)
    assert len(plan.removals) == 1
    (child / PROVENANCE).write_bytes(b"a different and newer file")
    monkeypatch.setattr(retention, "plan_retention", lambda *_args, **_kwargs: plan)

    with pytest.raises(retention.RetentionApplyError, match="changed after planning"):
        retention.apply_retention(recording, plan)
    assert (child / PROVENANCE).read_bytes() == b"a different and newer file"


def test_unexpected_rmdir_failure_is_an_apply_error(tmp_path, monkeypatch):
    recording = _make_settled(tmp_path)
    _add_child(recording, "legacy-a", {PROVENANCE: b"{}"})
    plan = _plan(recording)

    def denied(*_args, **_kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(retention.os, "rmdir", denied)
    with pytest.raises(retention.RetentionApplyError, match="cannot remove directory"):
        retention.apply_retention(recording, plan)


def test_folder_stamp_in_a_repeated_clock_hour_counts_as_the_later_instant():
    stamped = "2026-11-01_01-30-00_meeting"
    first = datetime(2026, 11, 1, 1, 30, 0)
    later = first.replace(fold=1)
    now = datetime.fromtimestamp(later.timestamp() + DAYS * 86_400 - 60)

    assert retention._folder_stamp_reason(stamped, now, DAYS) is not None


def test_reader_snapshot_loads_the_document_once_a_ledger_entry_exists(
    tmp_path, capsys
):
    root = tmp_path / "recordings"
    recording = _make_settled(root)
    _add_child(recording, "legacy-a", {"audio.flac": b"flac", PROVENANCE: b"{}"})
    # The app's first document load creates the ledger entry and its lock.
    RecordingDocumentStore(root).load_document(recording.name, _resolve_summary=False)
    before = _byte_snapshot(root)

    snapshot = checks.reader_snapshot(recording)
    assert isinstance(snapshot["membership_proven_count"], int)
    assert _byte_snapshot(root) == before

    code = cli.main(
        [str(recording), "--apply"],
        runtime_running=lambda: False,
        log_dir=tmp_path / "logs",
        now=NOW,
    )
    assert code == 0, capsys.readouterr().out
    assert not (recording / "legacy_derivatives").exists()

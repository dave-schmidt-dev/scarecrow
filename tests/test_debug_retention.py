"""Retention planning and apply for debug derivative cleanup."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from scarecrow.session_layout import (
    ARCHIVE_SPANS,
    AUDIO_COMPACTION_DIR,
    LIVE_SUMMARY,
    LIVE_SUMMARY_SEED,
    LIVE_TRANSCRIPT_FORMAT,
    MOVING_DIR_NAME,
    NATIVE_DECISIONS,
    NATIVE_PIPELINE,
    STATE_DIR_NAME,
    SUMMARY_REVIEW,
    create_state_dir,
)
from scripts import _debug_retention as retention
from scripts._migrate_session_layout_steps import DIRECTION
from tests._session_layout_support import write_transcript

NOW = datetime(2026, 11, 12, 12, 0, 0)
DAYS = 7
OLD_STAMP = "2026-10-01_10-00-00"
OLD_NAME = f"{OLD_STAMP}_meeting"


def _old_mtime() -> float:
    return (NOW - timedelta(days=DAYS + 1)).timestamp()


def _young_mtime() -> float:
    return (NOW - timedelta(days=1)).timestamp()


def _touch_old(path: Path, data: bytes = b"x") -> Path:
    path.write_bytes(data)
    os.utime(path, (_old_mtime(), _old_mtime()))
    return path


def _touch_young(path: Path, data: bytes = b"y") -> Path:
    path.write_bytes(data)
    os.utime(path, (_young_mtime(), _young_mtime()))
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
    _touch_old(folder / "audio.flac", b"audio")
    _touch_old(folder / "legacy-provenance.json", b"{}")
    return folder


def _plan(recording: Path, *, days: int = DAYS):
    return retention.plan_retention(recording, now=NOW, days=days)


def _assert_manifest_unchanged(recording: Path, before: dict) -> None:
    assert retention.tree_manifest(recording) == before


def _manifest_without_dirs(
    before: dict, removed_files: set[str], removed_dirs: set[str]
) -> dict:
    """Build the expected post-apply manifest, ignoring directory mtimes."""
    expected = {
        key: value
        for key, value in before.items()
        if key not in removed_files and key not in removed_dirs
    }
    return expected


def _assert_manifest_after(
    recording: Path, before: dict, plan: retention.RetentionPlan, result
) -> None:
    removed_files = {item.relative_path for item in plan.removals}
    removed_dirs = {
        rel
        for rel in plan.rmdir_paths
        if rel not in {item.relative_path for item in result.kept_directories}
    }
    after = retention.tree_manifest(recording)
    expected = _manifest_without_dirs(before, removed_files, removed_dirs)
    # Parent directory mtimes (and entry-count sizes) are excepted.
    for key, (kind, size, mtime) in list(expected.items()):
        if kind == "dir" and key in after:
            assert after[key][0] == "dir"
            after[key] = (kind, size, mtime)
    assert after == expected


# --- happy-path apply behaviour -------------------------------------------------


def test_apply_removes_allowlisted_legacy_child_and_empty_parent(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    before = retention.tree_manifest(recording)
    plan = _plan(recording)
    assert plan.refuse_reason is None
    assert {item.relative_path for item in plan.removals} == {
        "legacy_derivatives/legacy-a/audio.flac",
        "legacy_derivatives/legacy-a/legacy-provenance.json",
    }
    result = retention.apply_retention(recording, plan)
    assert not (recording / "legacy_derivatives").exists()
    assert set(result.removed) == {
        "legacy_derivatives/legacy-a/audio.flac",
        "legacy_derivatives/legacy-a/legacy-provenance.json",
    }
    assert result.kept_directories == ()
    _assert_manifest_after(recording, before, plan, result)


def test_apply_keeps_child_with_summary_md_and_removes_sibling(tmp_path):
    recording = _make_settled(tmp_path)
    good = _add_allowlisted_child(recording, "legacy-good")
    bad = recording / "legacy_derivatives" / "legacy-bad"
    bad.mkdir()
    _touch_old(bad / "audio.flac", b"audio")
    _touch_old(bad / "summary.md", b"owner edit")
    before = retention.tree_manifest(recording)
    plan = _plan(recording)
    paths = {item.relative_path for item in plan.removals}
    assert "legacy_derivatives/legacy-good/audio.flac" in paths
    assert "legacy_derivatives/legacy-bad/audio.flac" not in paths
    assert any(
        item.relative_path == "legacy_derivatives/legacy-bad"
        and "non-allowlisted" in item.reason
        for item in plan.kept
    )
    result = retention.apply_retention(recording, plan)
    assert not good.exists()
    assert bad.exists()
    assert (bad / "summary.md").read_bytes() == b"owner edit"
    assert (recording / "legacy_derivatives").is_dir()
    _assert_manifest_after(recording, before, plan, result)


def test_apply_keeps_child_with_symlinked_audio_and_reports(tmp_path):
    recording = _make_settled(tmp_path)
    parent = recording / "legacy_derivatives"
    parent.mkdir()
    child = parent / "legacy-link"
    child.mkdir()
    target = tmp_path / "outside.flac"
    target.write_bytes(b"outside")
    (child / "audio.flac").symlink_to(target)
    _touch_old(child / "legacy-provenance.json", b"{}")
    before = retention.tree_manifest(recording)
    plan = _plan(recording)
    assert plan.removals == ()
    assert any(
        item.relative_path == "legacy_derivatives/legacy-link"
        and "symlink" in item.reason
        for item in plan.kept
    )
    result = retention.apply_retention(recording, plan)
    assert result.removed == ()
    assert child.exists()
    _assert_manifest_unchanged(recording, before)


def test_never_plans_excluded_debug_and_support_files(tmp_path):
    recording = _make_settled(tmp_path)
    _touch_old(LIVE_SUMMARY.at(recording), b"{}")
    _touch_old(LIVE_SUMMARY_SEED.at(recording), b"{}")
    _touch_old(ARCHIVE_SPANS.at(recording), b"{}")
    _touch_old(recording / "aec_near_input.wav", b"wav")
    bak = recording / "speakers.json.pre-voiceprint.bak"
    _touch_old(bak, b"bak")
    _add_allowlisted_child(recording)
    plan = _plan(recording)
    planned = {item.relative_path for item in plan.removals}
    for name in (
        LIVE_SUMMARY.at(recording).relative_to(recording).as_posix(),
        LIVE_SUMMARY_SEED.at(recording).relative_to(recording).as_posix(),
        ARCHIVE_SPANS.at(recording).relative_to(recording).as_posix(),
        "aec_near_input.wav",
        bak.name,
    ):
        assert name not in planned
        assert not any(item.relative_path == name for item in plan.kept)


def test_young_mtime_kept_while_older_candidates_planned(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording, "legacy-old")
    young = recording / "legacy_derivatives" / "legacy-young"
    young.mkdir()
    _touch_young(young / "audio.flac", b"audio")
    _touch_young(young / "legacy-provenance.json", b"{}")
    cache = LIVE_TRANSCRIPT_FORMAT.at(recording)
    _touch_old(cache, b"{}")
    plan = _plan(recording)
    planned = {item.relative_path for item in plan.removals}
    assert "legacy_derivatives/legacy-old/audio.flac" in planned
    assert cache.relative_to(recording).as_posix() in planned
    assert "legacy_derivatives/legacy-young/audio.flac" not in planned
    assert any(
        item.relative_path == "legacy_derivatives/legacy-young"
        and "mtime" in item.reason
        for item in plan.kept
    )


def test_apply_raises_and_removes_nothing_when_tree_changed(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    before = retention.tree_manifest(recording)
    plan = _plan(recording)
    (recording / "legacy_derivatives" / "legacy-a" / "audio.flac").unlink()
    with pytest.raises(retention.RetentionApplyError):
        retention.apply_retention(recording, plan)
    after = retention.tree_manifest(recording)
    # Only the manual unlink differs from before.
    expected = {
        key: value
        for key, value in before.items()
        if key != "legacy_derivatives/legacy-a/audio.flac"
    }
    for key, (kind, size, _mtime) in list(expected.items()):
        if kind == "dir" and key in after:
            after[key] = (kind, size, expected[key][2])
    assert after == expected
    assert (
        recording / "legacy_derivatives" / "legacy-a" / "legacy-provenance.json"
    ).exists()


def test_apply_keeps_non_empty_parent_without_raising(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording, "legacy-a")
    extra = recording / "legacy_derivatives" / "notes.txt"
    _touch_old(extra, b"keep")
    before = retention.tree_manifest(recording)
    plan = _plan(recording)
    result = retention.apply_retention(recording, plan)
    assert not (recording / "legacy_derivatives" / "legacy-a").exists()
    assert extra.read_bytes() == b"keep"
    assert any(
        item.relative_path == "legacy_derivatives" and "not removed" in item.reason
        for item in result.kept_directories
    )
    _assert_manifest_after(recording, before, plan, result)


def test_manifest_after_apply_equals_before_minus_planned(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    cache = LIVE_TRANSCRIPT_FORMAT.at(recording)
    _touch_old(cache, b"format")
    before = retention.tree_manifest(recording)
    plan = _plan(recording)
    result = retention.apply_retention(recording, plan)
    _assert_manifest_after(recording, before, plan, result)


# --- recording-level refusals ---------------------------------------------------


def _refuse_case(recording: Path) -> None:
    before = retention.tree_manifest(recording)
    plan = _plan(recording)
    assert plan.refuse_reason is not None
    assert plan.removals == ()
    _assert_manifest_unchanged(recording, before)


def test_refuses_live_marker(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    (recording / ".active").write_text("")
    _refuse_case(recording)
    assert "active" in _plan(recording).refuse_reason


def test_refuses_unfinished_file_inside_scarecrow(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    (recording / STATE_DIR_NAME / "speakers.json.partial").write_bytes(b"x")
    _refuse_case(recording)
    assert "unfinished" in _plan(recording).refuse_reason


def test_refuses_pending_decision_inside_scarecrow(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    journal = recording / STATE_DIR_NAME / NATIVE_DECISIONS.name
    journal.mkdir()
    (journal / "request-1.json").write_bytes(b"{}")
    _refuse_case(recording)
    assert "pending" in _plan(recording).refuse_reason


def test_refuses_phone_import(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    (recording / "phone_import.json").write_bytes(b"{}")
    _refuse_case(recording)
    assert "phone" in _plan(recording).refuse_reason


def test_refuses_audio_compaction_directory(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    AUDIO_COMPACTION_DIR.at(recording).mkdir()
    _refuse_case(recording)
    assert "compaction" in _plan(recording).refuse_reason


def test_refuses_layout_in_transition(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    (recording / MOVING_DIR_NAME).mkdir()
    _refuse_case(recording)
    assert MOVING_DIR_NAME in _plan(recording).refuse_reason


def test_refuses_flat_layout(tmp_path):
    recording = tmp_path / OLD_NAME
    recording.mkdir()
    write_transcript(recording)
    _touch_old(recording / "audio.flac", b"flac")
    parent = recording / "legacy_derivatives" / "legacy-a"
    parent.mkdir(parents=True)
    _touch_old(parent / "audio.flac", b"a")
    _touch_old(parent / "legacy-provenance.json", b"{}")
    before = retention.tree_manifest(recording)
    plan = _plan(recording)
    assert plan.refuse_reason is not None
    assert STATE_DIR_NAME in plan.refuse_reason
    assert plan.removals == ()
    _assert_manifest_unchanged(recording, before)


def test_refuses_summary_feedback_status_editing(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    SUMMARY_REVIEW.at(recording).write_text(
        json.dumps({"status": "editing"}), encoding="utf-8"
    )
    _refuse_case(recording)
    assert "editing" in _plan(recording).refuse_reason


def test_refuses_young_folder_name(tmp_path):
    young_name = f"{(NOW - timedelta(days=1)).strftime('%Y-%m-%d_%H-%M-%S')}_meeting"
    recording = _make_settled(tmp_path, young_name)
    _add_allowlisted_child(recording)
    _refuse_case(recording)
    assert "younger" in _plan(recording).refuse_reason


def test_refuses_folder_name_with_no_stamp(tmp_path):
    recording = _make_settled(tmp_path, "no-stamp-meeting")
    _add_allowlisted_child(recording)
    _refuse_case(recording)
    assert "stamp" in _plan(recording).refuse_reason


def test_refuses_legacy_derivatives_symlink(tmp_path):
    recording = _make_settled(tmp_path)
    target = tmp_path / "elsewhere"
    target.mkdir()
    child = target / "legacy-a"
    child.mkdir()
    _touch_old(child / "audio.flac", b"a")
    _touch_old(child / "legacy-provenance.json", b"{}")
    (recording / "legacy_derivatives").symlink_to(target)
    before = retention.tree_manifest(recording)
    plan = _plan(recording)
    assert plan.removals == ()
    assert any(
        item.relative_path == "legacy_derivatives" and "symlink" in item.reason
        for item in plan.kept
    )
    _assert_manifest_unchanged(recording, before)


def test_refuses_checkpoint_text_naming_legacy_derivatives(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    NATIVE_PIPELINE.at(recording).write_text(
        json.dumps({"summary_path": "legacy_derivatives/legacy-a/summary.md"}),
        encoding="utf-8",
    )
    before = retention.tree_manifest(recording)
    plan = _plan(recording)
    assert not any(
        item.category == retention.CATEGORY_LEGACY_AUDIO for item in plan.removals
    )
    assert any(
        item.relative_path == "legacy_derivatives"
        and "legacy_derivatives" in item.reason
        for item in plan.kept
    )
    _assert_manifest_unchanged(recording, before)


def test_display_cache_still_planned_when_legacy_checkpoint_blocks(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    NATIVE_PIPELINE.at(recording).write_text(
        "checkpoint mentions legacy_derivatives", encoding="utf-8"
    )
    _touch_old(LIVE_TRANSCRIPT_FORMAT.at(recording), b"{}")
    plan = _plan(recording)
    assert any(
        item.category == retention.CATEGORY_DISPLAY_CACHE for item in plan.removals
    )
    assert not any(
        item.category == retention.CATEGORY_LEGACY_AUDIO for item in plan.removals
    )


def test_direction_marker_refuses_as_layout_in_transition(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    (recording / STATE_DIR_NAME / DIRECTION).write_text("hidden\n")
    _refuse_case(recording)
    assert DIRECTION in _plan(recording).refuse_reason


def test_reader_snapshot_is_counts_and_ids_only(tmp_path):
    recording = _make_settled(tmp_path)
    snap = retention.reader_snapshot(recording)
    assert "registry_digest" in snap
    assert set(snap["turn_map"]) == {"mic", "sys"}
    assert "membership_proven_count" in snap
    assert "selected_summary_version_id" in snap
    assert not any(isinstance(value, (bytes, bytearray)) for value in snap.values())


def test_reader_snapshot_counts_located_turns(tmp_path, monkeypatch):
    from scarecrow.turn_audio_map import TurnAudioMap

    recording = _make_settled(tmp_path)
    located = TurnAudioMap(recording, "rid", True, None)
    located.turns = [
        {"source": "mic", "status": "exact"},
        {"source": "mic", "status": "unlocated"},
        {"source": "sys", "status": "partial"},
    ]
    monkeypatch.setattr(retention, "build_turn_audio_map", lambda _session: located)
    snap = retention.reader_snapshot(recording)
    assert snap["turn_map"] == {
        "mic": {"exact": 1, "partial": 0, "unlocated": 1},
        "sys": {"exact": 0, "partial": 1, "unlocated": 0},
    }


def test_refuses_unreadable_summary_review(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    SUMMARY_REVIEW.at(recording).write_text("[not a review", encoding="utf-8")
    _refuse_case(recording)
    assert "unreadable" in _plan(recording).refuse_reason


def test_refuses_folder_name_with_impossible_date(tmp_path):
    recording = _make_settled(tmp_path, "2026-13-45_10-00-00_meeting")
    _add_allowlisted_child(recording)
    _refuse_case(recording)
    assert "stamp" in _plan(recording).refuse_reason


def test_symlinked_checkpoint_keeps_legacy_derivatives(tmp_path):
    recording = _make_settled(tmp_path)
    _add_allowlisted_child(recording)
    target = tmp_path / "elsewhere.json"
    target.write_text("{}", encoding="utf-8")
    NATIVE_PIPELINE.at(recording).symlink_to(target)
    before = retention.tree_manifest(recording)
    plan = _plan(recording)
    assert plan.removals == ()
    _assert_manifest_unchanged(recording, before)

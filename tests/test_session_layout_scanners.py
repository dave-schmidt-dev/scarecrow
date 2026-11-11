"""Scanners that protect data stay correct, and fail closed, under the hidden layout."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import scarecrow.session.audio_compaction as ac
from scarecrow.recording_document_store import TRASH_SOURCE_EXCLUDED, source_identity
from scarecrow.session import Session
from scarecrow.session.audio_compaction import compact_recording
from scarecrow.session.empty_capture import (
    is_dead_empty_capture,
    is_dead_interrupted_capture,
)
from scarecrow.session_layout import (
    NATIVE_PIPELINE,
    LayoutInTransitionError,
    recording_entries,
)
from tests._session_layout_support import (
    DEAD_PID,
    make_recording,
    write_dead_marker,
)
from tests.test_audio_compaction import _make_session

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cleanup as cleanup_script


def _move_in_progress(recording: Path) -> None:
    """Put a recording into the mid-migration state (no state dir, a sibling)."""
    (recording / ".scarecrow").rename(recording / ".scarecrow.moving")


def test_recording_entries_lists_root_and_state_but_not_the_state_dir(tmp_path):
    flat = make_recording(tmp_path, "flat", "a")
    hidden = make_recording(tmp_path, "hidden", "b")
    for recording in (flat, hidden):
        (recording / "transcript.jsonl").write_text("")
    NATIVE_PIPELINE.at(hidden).write_text("{}")
    NATIVE_PIPELINE.at(flat).write_text("{}")
    assert sorted(p.name for p in recording_entries(flat)) == sorted(
        p.name for p in recording_entries(hidden)
    )
    assert ".scarecrow" not in {p.name for p in recording_entries(hidden)}
    _move_in_progress(hidden)
    with pytest.raises(LayoutInTransitionError):
        recording_entries(hidden)


@pytest.mark.parametrize("name", ["audio.wav", "audio.wav.incomplete"])
def test_empty_capture_sees_state_dir_evidence(tmp_path, name):
    recording = make_recording(tmp_path, "hidden")
    write_dead_marker(recording)
    assert is_dead_empty_capture(recording)
    # Pipeline evidence inside the state dir blocks discard, as at the root.
    NATIVE_PIPELINE.at(recording).write_text("{}")
    assert not is_dead_empty_capture(recording)
    assert not is_dead_interrupted_capture(recording)
    NATIVE_PIPELINE.at(recording).unlink()
    (recording / name).write_bytes(b"x")
    assert not is_dead_empty_capture(recording)


def test_empty_capture_fails_closed_mid_migration(tmp_path):
    recording = make_recording(tmp_path, "hidden")
    write_dead_marker(recording)
    _move_in_progress(recording)
    assert not is_dead_empty_capture(recording)
    assert not is_dead_interrupted_capture(recording)


def test_active_marker_claim_honors_state_dir_evidence_and_rolls_back(tmp_path):
    session = Session(base_dir=tmp_path, hidden_layout=True)
    session.finalize()
    raw = json.dumps({"pid": DEAD_PID, "phase": "awaiting-decision"}).encode()
    session.active_marker_path.write_bytes(raw)
    recovered = Session.open_existing(session.session_dir)
    # Pipeline evidence inside the state dir blocks the claim, as at the root.
    NATIVE_PIPELINE.at(session.session_dir).write_text("{}")
    assert recovered.claim_legacy_reprocessing_marker(raw) is None
    NATIVE_PIPELINE.at(session.session_dir).unlink()
    claimed = recovered.claim_legacy_reprocessing_marker(raw)
    assert claimed is not None
    assert recovered.rollback_legacy_reprocessing_marker(raw, claimed, None)
    assert session.active_marker_path.read_bytes() == raw


def test_active_marker_claim_refuses_mid_migration(tmp_path):
    session = Session(base_dir=tmp_path, hidden_layout=True)
    session.finalize()
    raw = json.dumps({"pid": DEAD_PID, "phase": "awaiting-decision"}).encode()
    session.active_marker_path.write_bytes(raw)
    recovered = Session.open_existing(session.session_dir)
    _move_in_progress(session.session_dir)
    assert recovered.claim_legacy_reprocessing_marker(raw) is None
    assert session.active_marker_path.read_bytes() == raw


def test_cleanup_fails_closed_mid_migration(tmp_path):
    recording = make_recording(tmp_path, "hidden")
    (recording / "transcript.jsonl").write_text("")
    _move_in_progress(recording)
    assert (
        cleanup_script.cleanup_protection(recording, force=True)
        == cleanup_script.UNREADABLE_LAYOUT
    )
    (tmp_path / ".discarded").mkdir()
    assert (
        cleanup_script.discard_session(tmp_path, recording, force=True)
        == cleanup_script.UNREADABLE_LAYOUT
    )
    assert recording.is_dir()


@pytest.mark.parametrize("name", ["audio.wav.partial", "audio.wav.incomplete"])
def test_compaction_blocked_by_staging_files_in_the_state_dir(tmp_path, name):
    recording = _make_session(tmp_path / "hidden")
    (recording / ".scarecrow").mkdir(mode=0o700)
    (recording / ".scarecrow" / name).write_text("")
    assert ac._session_eligibility(recording) == "unfinished audio marker"
    result = compact_recording(recording)
    assert result.compacted == ()
    assert (recording / "audio.wav").exists()
    assert not (recording / "audio.flac").exists()


def test_compaction_refuses_mid_migration_and_keeps_the_wav(tmp_path):
    recording = _make_session(tmp_path)
    (recording / ".scarecrow.moving").mkdir()
    assert ac._session_eligibility(recording) == "layout migration in progress"
    result = compact_recording(recording)
    assert result.compacted == ()
    assert set(result.skipped.values()) == {"layout migration in progress"}
    assert (recording / "audio.wav").exists()
    assert not (recording / "audio.flac").exists()


def test_trash_source_identity_ignores_the_hidden_document_lock(tmp_path):
    from scarecrow.session_layout import RECORDING_DOCUMENT_LOCK

    assert RECORDING_DOCUMENT_LOCK.relative_names()[1] in TRASH_SOURCE_EXCLUDED
    flat = make_recording(tmp_path, "flat", "a")
    hidden = make_recording(tmp_path, "hidden", "b")
    for recording in (flat, hidden):
        (recording / "transcript.jsonl").write_text("{}\n")
    before = source_identity(hidden)
    RECORDING_DOCUMENT_LOCK.at(hidden).write_text("held")
    assert source_identity(hidden) == before
    RECORDING_DOCUMENT_LOCK.at(flat).write_text("held")
    assert source_identity(flat) == source_identity(flat)
    # A real state file still changes the identity.
    NATIVE_PIPELINE.at(hidden).write_text("{}")
    assert source_identity(hidden) != before


def test_legacy_reprocessing_module_stays_layout_clean():
    """legacy_reprocessing resolves state through the layout owner only."""
    import re

    from scarecrow.capture_executor import legacy_reprocessing as lr

    source = Path(lr.__file__).read_text(encoding="utf-8")
    assert not re.search(r'["\']\.native-pipeline\.json["\']', source)


def test_decision_journal_evidence_is_found_in_both_layouts(tmp_path):
    from scarecrow.decision_runtime import journal_has_records
    from scarecrow.session_layout import NATIVE_DECISIONS

    for name, hidden in (("flat", False), ("hidden", True)):
        recording = tmp_path / name
        recording.mkdir()
        if hidden:
            (recording / ".scarecrow").mkdir(mode=0o700)
        journal = NATIVE_DECISIONS.at(recording)
        journal.mkdir()
        assert not journal_has_records(recording), name
        (journal / "request-1.json").write_text("{}")
        assert journal_has_records(recording), name


def test_trash_source_identity_refuses_a_mid_migration_recording(tmp_path):
    recording = make_recording(tmp_path, "flat", "moving")
    (recording / ".scarecrow.moving").mkdir()
    with pytest.raises(LayoutInTransitionError):
        source_identity(recording)

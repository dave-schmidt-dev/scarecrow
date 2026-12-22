"""Tests for the per-recording state layout module."""

from __future__ import annotations

import os
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from scarecrow.session_layout import (
    ALL_STATE_FILES,
    MOVING_DIR_NAME,
    STATE_DIR_NAME,
    LayoutInTransitionError,
    audio_asset_dir,
    diarization_path,
    document_predecessor_path,
    embeddings_path,
    is_within_recording,
    open_state_dir_fd,
    recording_of_state_entry,
    resolve_relative,
    state_dir,
    state_glob,
    support_audio_path,
    support_provenance_path,
)


def _make_recording(root: Path, hidden: bool = False) -> Path:
    """Create a recording directory, optionally with a hidden state dir."""
    recording = root / "recording"
    recording.mkdir(parents=True)
    if hidden:
        (recording / STATE_DIR_NAME).mkdir()
    return recording


def test_every_state_file_resolves_flat_then_hidden(tmp_path):
    names = [item.name for item in ALL_STATE_FILES]
    assert len(names) == len(set(names))
    assert len(ALL_STATE_FILES) == 41
    for expected in (
        "recording_document.json",
        ".recording_document.previous.json",
        "speakers.json",
        "transcription_model.json",
        "summary_versions",
        ".native-pipeline.json",
        "root_summary.json",
        "audio_compaction.json",
        "attachments.json",
        ".audio-compaction",
        "legacy_outputs",
    ):
        assert expected in names

    flat = _make_recording(tmp_path)
    for item in ALL_STATE_FILES:
        assert item.at(flat) == flat / item.name

    hidden = _make_recording(tmp_path / "hidden-area", hidden=True)
    for item in ALL_STATE_FILES:
        assert item.at(hidden) == hidden / STATE_DIR_NAME / item.name


def test_state_dir_uses_hidden_only_for_real_directories(tmp_path):
    recording = _make_recording(tmp_path)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (recording / STATE_DIR_NAME).symlink_to(target)
    assert state_dir(recording) == recording

    (recording / STATE_DIR_NAME).unlink()
    (recording / STATE_DIR_NAME).write_text("not a directory", encoding="utf-8")
    assert state_dir(recording) == recording


def test_state_dir_raises_while_moving(tmp_path):
    recording = _make_recording(tmp_path)
    (recording / MOVING_DIR_NAME).mkdir()
    with pytest.raises(LayoutInTransitionError):
        state_dir(recording)

    # Both present is ambiguous: the marker wins and the lookup fails closed.
    (recording / STATE_DIR_NAME).mkdir()
    with pytest.raises(LayoutInTransitionError):
        state_dir(recording)
    fd = os.open(recording, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(LayoutInTransitionError):
            open_state_dir_fd(fd)
    finally:
        os.close(fd)


def test_state_file_is_frozen_and_not_pathlike(tmp_path):
    item = ALL_STATE_FILES[0]
    assert not isinstance(item, (str, os.PathLike))
    with pytest.raises(TypeError):
        tmp_path / item
    with pytest.raises(FrozenInstanceError):
        item.name = "other"


def test_open_state_dir_fd_both_layouts(tmp_path):
    flat = _make_recording(tmp_path)
    flat_fd = os.open(flat, os.O_RDONLY | os.O_DIRECTORY)
    try:
        state_fd = open_state_dir_fd(flat_fd)
        try:
            assert state_fd != flat_fd
            assert os.fstat(state_fd).st_ino == os.fstat(flat_fd).st_ino
        finally:
            os.close(state_fd)
    finally:
        os.close(flat_fd)

    target = tmp_path / "elsewhere"
    target.mkdir()
    linked = _make_recording(tmp_path / "linked-area")
    (linked / STATE_DIR_NAME).symlink_to(target)
    linked_fd = os.open(linked, os.O_RDONLY | os.O_DIRECTORY)
    try:
        state_fd = open_state_dir_fd(linked_fd)
        try:
            assert os.fstat(state_fd).st_ino == os.fstat(linked_fd).st_ino
        finally:
            os.close(state_fd)
    finally:
        os.close(linked_fd)

    hidden = _make_recording(tmp_path / "hidden-area", hidden=True)
    hidden_fd = os.open(hidden, os.O_RDONLY | os.O_DIRECTORY)
    try:
        state_fd = open_state_dir_fd(hidden_fd)
        try:
            expected = os.open(hidden / STATE_DIR_NAME, os.O_RDONLY | os.O_DIRECTORY)
            try:
                assert os.fstat(state_fd).st_ino == os.fstat(expected).st_ino
            finally:
                os.close(expected)
        finally:
            os.close(state_fd)
    finally:
        os.close(hidden_fd)

    moving = _make_recording(tmp_path / "moving-area")
    (moving / MOVING_DIR_NAME).mkdir()
    moving_fd = os.open(moving, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(LayoutInTransitionError):
            open_state_dir_fd(moving_fd)
    finally:
        os.close(moving_fd)


def test_is_within_recording_with_symlinked_root(tmp_path):
    real_root = tmp_path / "real-root"
    real_recording = _make_recording(real_root, hidden=True)
    link_root = tmp_path / "link-root"
    link_root.symlink_to(real_root)
    recording = link_root / real_recording.name

    assert is_within_recording(recording, recording / "speakers.json")
    assert is_within_recording(recording, recording / STATE_DIR_NAME / "speakers.json")
    assert is_within_recording(recording, recording / "audio.wav")
    assert not is_within_recording(recording, recording / "nested" / "file.json")
    assert not is_within_recording(recording, tmp_path / "outside.json")

    flat = _make_recording(tmp_path / "flat-area")
    assert is_within_recording(flat, flat / "speakers.json")


def test_family_helpers(tmp_path):
    recording = _make_recording(tmp_path, hidden=True)
    hidden = recording / STATE_DIR_NAME
    assert diarization_path(recording, "mic", 1) == hidden / "diarization_mic.json"
    assert diarization_path(recording, "sys", 3) == (
        hidden / "diarization_sys_seg3.json"
    )
    assert embeddings_path(recording, "mic", 1) == hidden / "embeddings_mic.json"
    assert embeddings_path(recording, "sys", 2) == (hidden / "embeddings_sys_seg2.json")
    assert document_predecessor_path(recording, 2) == (
        hidden / ".recording_document.v2.previous.json"
    )
    assert support_audio_path(recording, "aec_near_input") == (
        hidden / "aec_near_input.wav"
    )
    assert support_provenance_path(recording, "aec_near_input") == (
        hidden / "aec_near_input.provenance.jsonl"
    )
    assert audio_asset_dir(recording, "audio") == recording
    assert audio_asset_dir(recording, "audio_sys") == recording
    flat = _make_recording(tmp_path / "flat-root", hidden=False)
    assert support_audio_path(flat, "aec_near_input") == flat / "aec_near_input.wav"
    assert audio_asset_dir(flat, "aec_near_input") == flat


def test_state_glob_reads_the_state_directory(tmp_path):
    recording = _make_recording(tmp_path, hidden=True)
    hidden = recording / STATE_DIR_NAME
    (hidden / "diarization_mic.json").write_text("{}", encoding="utf-8")
    (hidden / "diarization_sys.json").write_text("{}", encoding="utf-8")
    (recording / "diarization_stray.json").write_text("{}", encoding="utf-8")

    found = state_glob(recording, "diarization_*.json")
    assert [item.name for item in found] == [
        "diarization_mic.json",
        "diarization_sys.json",
    ]
    assert all(item.parent == hidden for item in found)


def test_resolve_relative_routes_state_under_state_dir(tmp_path):
    recording = _make_recording(tmp_path, hidden=True)
    hidden = recording / STATE_DIR_NAME
    assert resolve_relative(recording, "speakers.json") == hidden / "speakers.json"
    assert resolve_relative(recording, "diarization_mic.json") == (
        hidden / "diarization_mic.json"
    )
    assert resolve_relative(recording, "summary_versions/v1/summary.md") == (
        hidden / "summary_versions" / "v1" / "summary.md"
    )
    assert resolve_relative(recording, "audio.wav") == recording / "audio.wav"
    assert resolve_relative(recording, "reports/report.html") == (
        recording / "reports" / "report.html"
    )

    flat = _make_recording(tmp_path / "flat-area")
    assert resolve_relative(flat, "speakers.json") == flat / "speakers.json"


def test_recording_of_state_entry_is_layout_independent(tmp_path):
    hidden = _make_recording(tmp_path, hidden=True)
    bundle_root = hidden / STATE_DIR_NAME / "summary_versions"
    assert recording_of_state_entry(bundle_root) == hidden

    flat = _make_recording(tmp_path / "flat-area")
    assert recording_of_state_entry(flat / "summary_versions") == flat

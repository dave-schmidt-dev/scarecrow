"""Tests for legacy-output allowlist and tucked-path resolution."""

from __future__ import annotations

import pytest

from scarecrow.session_layout import (
    ALL_STATE_FILES,
    LEGACY_OUTPUTS,
    MOVING_DIR_NAME,
    STATE_DIR_NAME,
    LayoutInTransitionError,
    is_legacy_output_name,
    is_root_allowed,
    is_state_name,
    legacy_output_path,
)

TRUE_NAMES = (
    "summary.generated.md",
    "summary.html",
    "summary.print.html",
    "summary.pdf",
    "summary_chrome.pdf",
    "summary.md.bak",
    "transcript.txt",
    "summary_seg3.md",
    "summary_seg1.md",
)

FALSE_NAMES = (
    "summary.md",
    "transcript.jsonl",
    "audio.flac",
    "audio.wav",
    "audio_sys.flac",
    ".DS_Store",
    ".active.claim.lock",
    ".active",
    "notes.txt",
    "summary.md.extra",
    "legacy_derivatives",
    "summary_gemma.md",
    "audio.reference",
    "audio_sys.reference",
    "summary_seg.md",
    "summary_segx.md",
    "Summary.html",
)


def test_is_legacy_output_name_truth_table():
    for name in TRUE_NAMES:
        assert is_legacy_output_name(name) is True, name
    for name in FALSE_NAMES:
        assert is_legacy_output_name(name) is False, name
    for item in ALL_STATE_FILES:
        assert is_legacy_output_name(item.name) is False, item.name
        assert is_state_name(item.name) is True
    for name in ("summary.md", "transcript.jsonl", "audio.flac", ".active"):
        assert is_root_allowed(name) is True
        assert is_legacy_output_name(name) is False


def test_legacy_output_path_resolution(tmp_path):
    flat = tmp_path / "flat"
    flat.mkdir()
    (flat / "summary.html").write_bytes(b"root")
    assert legacy_output_path(flat, "summary.html") == flat / "summary.html"
    assert legacy_output_path(flat, "summary.pdf") == flat / "summary.pdf"

    hidden = tmp_path / "hidden"
    hidden.mkdir()
    state = hidden / STATE_DIR_NAME
    state.mkdir()
    (hidden / "summary.html").write_bytes(b"root-wins")
    tucked = state / LEGACY_OUTPUTS.name
    tucked.mkdir()
    (tucked / "summary.html").write_bytes(b"tucked")
    (tucked / "summary.pdf").write_bytes(b"tucked-only")
    assert legacy_output_path(hidden, "summary.html") == hidden / "summary.html"
    assert legacy_output_path(hidden, "summary.pdf") == tucked / "summary.pdf"
    assert legacy_output_path(hidden, "summary.generated.md") == (
        hidden / "summary.generated.md"
    )

    neither = tmp_path / "neither"
    neither.mkdir()
    (neither / STATE_DIR_NAME).mkdir()
    assert legacy_output_path(neither, "summary.html") == neither / "summary.html"

    moving = tmp_path / "moving"
    moving.mkdir()
    (moving / MOVING_DIR_NAME).mkdir()
    with pytest.raises(LayoutInTransitionError):
        legacy_output_path(moving, "summary.html")

    with pytest.raises(ValueError, match="not a legacy output name"):
        legacy_output_path(hidden, "summary.md")


def test_generated_summary_path_finds_tucked_baseline(tmp_path):
    from scarecrow import summary_review as modern_review
    from scarecrow.legacy_summary import review as legacy_review

    recording = tmp_path / "rec"
    recording.mkdir()
    state = recording / STATE_DIR_NAME
    state.mkdir()
    tucked = state / LEGACY_OUTPUTS.name
    tucked.mkdir()
    baseline = tucked / "summary.generated.md"
    baseline.write_bytes(b"protected generated original")

    for module in (modern_review, legacy_review):
        path = module.generated_summary_path(recording)
        assert path == baseline
        assert path.exists()
        assert path.read_bytes() == b"protected generated original"

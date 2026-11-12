"""Opt-in ``--tuck-legacy`` pass on the session-layout migration command."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from scarecrow.session_layout import (
    LEGACY_OUTPUTS,
    MOVING_DIR_NAME,
    NATIVE_DECISIONS,
    STATE_DIR_NAME,
)
from scripts import _migrate_session_layout_steps as steps
from scripts import migrate_session_layout as mig
from tests._session_layout_support import write_transcript
from tests.test_migrate_session_layout import (
    assert_same,
    line_for,
    make_root,
    run,
    snapshot,
)

TUCKED_NAMES = (
    "summary.generated.md",
    "summary.html",
    "summary.pdf",
    "summary_seg1.md",
    "transcript.txt",
)
# Legacy names that stay at the root: code still addresses them from there.
ROOT_BOUND_NAMES = ("summary_gemma.md", "legacy_derivatives", "audio_sys.reference")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """No real document load or publish, no real log directory."""
    monkeypatch.setattr(mig, "_verify", lambda recording: None)
    monkeypatch.setattr(mig, "PROJECT_ROOT", tmp_path / "project")
    monkeypatch.setattr(steps, "reconcile_root_summary", lambda recording: True)


def _hidden_with_legacy(root: Path, name: str = "rec") -> Path:
    """A settled hidden recording with allowlisted leftovers and stay-put files."""
    recording = root / name
    recording.mkdir()
    state = recording / STATE_DIR_NAME
    state.mkdir()
    (state / "speakers.json").write_bytes(b"{}")
    (recording / "summary.md").write_bytes(b"keep summary")
    (recording / "transcript.jsonl").write_bytes(b"{}\n")
    (recording / "audio.flac").write_bytes(b"flac")
    (recording / ".DS_Store").write_bytes(b"ds")
    (recording / "notes.txt").write_bytes(b"owner notes")
    _write_legacy(recording)
    return recording


def _write_legacy(recording: Path) -> None:
    """Write every tucked name, plus the two legacy families that stay put."""
    for item in TUCKED_NAMES:
        (recording / item).write_bytes(f"legacy:{item}".encode())
    (recording / "summary_gemma.md").write_bytes(b"model summary")
    (recording / "audio_sys.reference").write_bytes(b"replay reference")
    (recording / "legacy_derivatives").mkdir()
    (recording / "legacy_derivatives" / "d.txt").write_bytes(b"derived")


def test_dry_run_changes_nothing_and_prints_would_tuck(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = _hidden_with_legacy(root)
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, recording, "--tuck-legacy")
    assert code == 0, lines
    line = line_for(lines, "rec")
    assert "already hidden" in line
    assert "would tuck:" in line
    for name in TUCKED_NAMES:
        assert name in line
    assert "notes.txt" in line
    assert "left in place:" in line
    assert snapshot(root) == before


def test_apply_moves_allowlisted_names_and_leaves_others(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = _hidden_with_legacy(root)
    code, lines = run(tmp_path, capsys, recording, "--tuck-legacy", "--apply")
    assert code == 0, lines
    line = line_for(lines, "rec")
    assert "tucked:" in line
    dest = recording / STATE_DIR_NAME / LEGACY_OUTPUTS.name
    assert dest.is_dir()
    for name in TUCKED_NAMES:
        assert name in line
        assert not os.path.lexists(recording / name)
        assert os.path.lexists(dest / name)
    for stay in (
        "summary.md",
        "transcript.jsonl",
        "audio.flac",
        ".DS_Store",
        "notes.txt",
        *ROOT_BOUND_NAMES,
    ):
        assert (recording / stay).exists(), stay
        assert not os.path.lexists(dest / stay), stay
    assert (recording / "legacy_derivatives" / "d.txt").read_bytes() == b"derived"
    assert "notes.txt" in line
    assert "left in place:" in line
    left = line.split("left in place:", 1)[1].split(";", 1)[0]
    for name in TUCKED_NAMES:
        assert name not in left
    assert "notes.txt" in left
    assert ".DS_Store" in left
    for name in ROOT_BOUND_NAMES:
        assert name in left


def test_second_apply_is_a_noop(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = _hidden_with_legacy(root)
    assert run(tmp_path, capsys, recording, "--tuck-legacy", "--apply")[0] == 0
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, recording, "--tuck-legacy", "--apply")
    assert code == 0, lines
    assert "tucked:" not in line_for(lines, "rec")
    assert_same(snapshot(root), before)


def test_symlink_candidate_is_refused_with_nothing_moved(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = _hidden_with_legacy(root)
    (recording / "summary.html").unlink()
    (recording / "summary.html").symlink_to("/etc/hosts")
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, recording, "--tuck-legacy", "--apply")
    assert code == 1, lines
    assert "tuck refused:" in line_for(lines, "rec")
    assert "symlink or special file" in line_for(lines, "rec")
    assert_same(snapshot(root), before)


def test_name_collision_is_refused_with_nothing_moved(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = _hidden_with_legacy(root)
    dest = recording / STATE_DIR_NAME / LEGACY_OUTPUTS.name
    dest.mkdir()
    (dest / "summary.html").write_bytes(b"already tucked")
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, recording, "--tuck-legacy", "--apply")
    assert code == 1, lines
    assert "tuck refused:" in line_for(lines, "rec")
    assert "name collision" in line_for(lines, "rec")
    assert_same(snapshot(root), before)
    assert (recording / "summary.html").read_bytes() == b"legacy:summary.html"


def test_active_recording_is_refused(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = _hidden_with_legacy(root)
    (recording / ".active").write_text("")
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, recording, "--tuck-legacy", "--apply")
    assert code == 1, lines
    assert "tuck refused:" in line_for(lines, "rec")
    assert ".active" in line_for(lines, "rec")
    assert_same(snapshot(root), before)


def test_tuck_legacy_with_to_flat_is_a_usage_error(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = _hidden_with_legacy(root)
    with pytest.raises(SystemExit) as caught:
        mig.main(
            [str(recording), "--to", "flat", "--tuck-legacy"],
            runtime_running=lambda: False,
            log_dir=tmp_path / "logs",
        )
    assert caught.value.code == 2
    err = capsys.readouterr().err
    assert "--tuck-legacy" in err and "--to flat" in err


def test_flat_convert_with_tuck_apply_converts_and_tucks(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = root / "rec"
    recording.mkdir()
    write_transcript(recording)
    (recording / "audio.flac").write_bytes(b"flac")
    (recording / "speakers.json").write_bytes(b"{}")
    (recording / "summary.md").write_bytes(b"keep")
    (recording / "notes.txt").write_bytes(b"owner")
    _write_legacy(recording)
    code, lines = run(
        tmp_path, capsys, recording, "--to", "hidden", "--tuck-legacy", "--apply"
    )
    assert code == 0, lines
    line = line_for(lines, "rec")
    assert "converted to hidden" in line
    assert "tucked:" in line
    state = recording / STATE_DIR_NAME
    assert state.is_dir()
    assert (state / "speakers.json").is_file()
    dest = state / LEGACY_OUTPUTS.name
    for name in TUCKED_NAMES:
        assert os.path.lexists(dest / name), name
        assert not os.path.lexists(recording / name), name
    assert (recording / "legacy_derivatives" / "d.txt").read_bytes() == b"derived"
    assert (recording / "summary_gemma.md").exists()
    assert (recording / "transcript.jsonl").exists()
    assert (recording / "notes.txt").read_bytes() == b"owner"
    assert "notes.txt" in line


def test_round_trip_preserves_tucked_names(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = _hidden_with_legacy(root)
    assert run(tmp_path, capsys, recording, "--tuck-legacy", "--apply")[0] == 0
    dest = recording / STATE_DIR_NAME / LEGACY_OUTPUTS.name
    before = sorted(p.name for p in dest.iterdir())
    before_bytes = {
        p.relative_to(dest).as_posix(): (
            ("d",) if p.is_dir() else ("f", p.read_bytes())
        )
        for p in dest.rglob("*")
        if p != dest
    }
    assert run(tmp_path, capsys, "--to", "flat", recording, "--apply")[0] == 0
    assert run(tmp_path, capsys, "--to", "hidden", recording, "--apply")[0] == 0
    after_dest = recording / STATE_DIR_NAME / LEGACY_OUTPUTS.name
    assert sorted(p.name for p in after_dest.iterdir()) == before
    after_bytes = {
        p.relative_to(after_dest).as_posix(): (
            ("d",) if p.is_dir() else ("f", p.read_bytes())
        )
        for p in after_dest.rglob("*")
        if p != after_dest
    }
    assert after_bytes == before_bytes


def _pending(recording: Path) -> None:
    """Leave one unanswered decision request in the hidden state directory."""
    journal = recording / STATE_DIR_NAME / NATIVE_DECISIONS.name
    journal.mkdir()
    (journal / "request-1.json").write_bytes(b"{}")


def test_pending_decision_refuses_tuck_unless_included(tmp_path, capsys):
    """An already-hidden recording gets the conversion's refusals too."""
    root = make_root(tmp_path)
    recording = _hidden_with_legacy(root)
    _pending(recording)
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, recording, "--tuck-legacy", "--apply")
    assert code == 1, lines
    assert "tuck refused: native decision is pending" in line_for(lines, "rec")
    assert_same(snapshot(root), before)
    code, lines = run(
        tmp_path, capsys, recording, "--tuck-legacy", "--include-pending", "--apply"
    )
    assert code == 0, lines
    assert "tucked:" in line_for(lines, "rec")
    journal = recording / STATE_DIR_NAME / NATIVE_DECISIONS.name
    assert (journal / "request-1.json").read_bytes() == b"{}"


def test_unfinished_file_refuses_tuck(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = _hidden_with_legacy(root)
    (recording / "audio_sys.flac.partial").write_bytes(b"x")
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, recording, "--tuck-legacy", "--apply")
    assert code == 1, lines
    assert "tuck refused: unfinished file present" in line_for(lines, "rec")
    assert_same(snapshot(root), before)


def test_nothing_to_tuck_is_never_refused(tmp_path, capsys):
    """No candidates means no tuck checks: a pending recording stays fine."""
    root = make_root(tmp_path)
    recording = root / "rec"
    (recording / STATE_DIR_NAME).mkdir(parents=True)
    (recording / "summary.md").write_bytes(b"keep")
    _pending(recording)
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, recording, "--tuck-legacy", "--apply")
    assert code == 0, lines
    assert "tuck" not in line_for(lines, "rec")
    assert_same(snapshot(root), before)


def test_dry_run_previews_a_recording_whose_restart_apply_would_clear(tmp_path, capsys):
    """An empty leftover transition directory is cleared by apply, then tucked."""
    root = make_root(tmp_path)
    recording = root / "rec"
    recording.mkdir()
    write_transcript(recording)
    (recording / "speakers.json").write_bytes(b"{}")
    _write_legacy(recording)
    (recording / MOVING_DIR_NAME).mkdir()
    code, lines = run(tmp_path, capsys, recording, "--tuck-legacy")
    assert code == 0, lines
    assert "would tuck:" in line_for(lines, "rec")
    code, lines = run(tmp_path, capsys, recording, "--tuck-legacy", "--apply")
    assert code == 0, lines
    assert "tucked:" in line_for(lines, "rec")
    assert not os.path.lexists(recording / MOVING_DIR_NAME)
    dest = recording / STATE_DIR_NAME / LEGACY_OUTPUTS.name
    assert (dest / "summary.html").read_bytes() == b"legacy:summary.html"


def test_flat_dry_run_sees_a_collision_in_the_root_legacy_directory(tmp_path, capsys):
    """A flat recording keeps legacy_outputs at its root until converted."""
    root = make_root(tmp_path)
    recording = root / "rec"
    recording.mkdir()
    write_transcript(recording)
    (recording / "speakers.json").write_bytes(b"{}")
    (recording / "summary.html").write_bytes(b"newer")
    (recording / LEGACY_OUTPUTS.name).mkdir()
    (recording / LEGACY_OUTPUTS.name / "summary.html").write_bytes(b"older")
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, recording, "--tuck-legacy")
    assert code == 1, lines
    assert "name collision" in line_for(lines, "rec")
    assert_same(snapshot(root), before)


def test_a_sole_transcript_text_file_stays_at_the_root(tmp_path, capsys):
    """Without transcript.jsonl, transcript.txt is the transcript, not a leftover."""
    root = make_root(tmp_path)
    recording = _hidden_with_legacy(root)
    (recording / "transcript.jsonl").unlink()
    code, lines = run(tmp_path, capsys, recording, "--tuck-legacy", "--apply")
    assert code == 0, lines
    assert (recording / "transcript.txt").read_bytes() == b"legacy:transcript.txt"
    dest = recording / STATE_DIR_NAME / LEGACY_OUTPUTS.name
    assert not os.path.lexists(dest / "transcript.txt")
    assert (dest / "summary.html").exists()
    assert "transcript.txt" in line_for(lines, "rec").split("tucked:")[0]

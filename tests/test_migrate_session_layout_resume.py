"""Crash, resume and in-transition tests for the layout migration command."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from scarecrow.session_layout import (
    ALL_STATE_FILES,
    MOVING_DIR_NAME,
    RECORDING_DOCUMENT,
    ROOT_SUMMARY,
    STATE_DIR_NAME,
    LayoutInTransitionError,
    state_dir,
)
from scripts import _migrate_session_layout_steps as steps
from scripts import migrate_session_layout as mig
from tests.test_migrate_session_layout import (
    FAMILY_NAMES,
    LEFT_OUT,
    OWNED_SUMMARY,
    _record_for,
    assert_same,
    build_flat,
    line_for,
    make_root,
    run,
    snapshot,
)

ENTRY_COUNT = len(ALL_STATE_FILES) - len(LEFT_OUT) + len(FAMILY_NAMES)
RENAMES = range(1, ENTRY_COUNT + 2)  # every entry plus the directory rename


class Crash(BaseException):
    """Stands in for the process dying; nothing in the script may swallow it."""


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """No real document load or publish, no real log directory."""
    monkeypatch.setattr(mig, "_verify", lambda recording: None)
    monkeypatch.setattr(mig, "PROJECT_ROOT", tmp_path / "project")
    monkeypatch.setattr(steps, "reconcile_root_summary", lambda recording: True)


def crash_after_rename(m, nth: int) -> None:
    """Die right after the ``nth`` exclusive rename has happened."""
    real, count = steps.rename_noreplace, [0]

    def wrapper(source, target):
        real(source, target)
        count[0] += 1
        if count[0] == nth:
            raise Crash

    m.setattr(steps, "rename_noreplace", wrapper)


def crash_around(m, name: str, *, after: bool) -> None:
    """Die before or right after one of the script's marker helpers runs."""
    real = getattr(steps, name)

    def wrapper(*args, **kwargs):
        if not after:
            raise Crash
        real(*args, **kwargs)
        raise Crash

    m.setattr(steps, name, wrapper)


def crash_with_direction_temp(m) -> None:
    """Die inside the marker write, leaving its staging file behind."""

    def wrapper(path, text, **kwargs):
        (Path(path).parent / f"..direction.{uuid.uuid4().hex}.tmp").write_text(text)
        raise Crash

    m.setattr(steps, "atomic_write_text", wrapper)


def crash_after_owned_copy_removed(m) -> None:
    """Die right after the owned root summary copy is unlinked."""
    real = os.unlink

    def wrapper(path, *args, **kwargs):
        real(path, *args, **kwargs)
        if Path(path).name == "summary.md":
            raise Crash

    m.setattr(steps.os, "unlink", wrapper)


HIDDEN_CRASHES = {
    "after_mkdir": lambda m: crash_around(m, "write_direction", after=False),
    "after_direction_written": lambda m: crash_around(m, "write_direction", after=True),
    "inside_direction_write": crash_with_direction_temp,
    "after_direction_removed": lambda m: crash_around(
        m, "remove_direction", after=True
    ),
    **{f"after_rename_{n}": (lambda m, n=n: crash_after_rename(m, n)) for n in RENAMES},
}
FLAT_CRASHES = {
    "after_direction_written": lambda m: crash_around(m, "write_direction", after=True),
    "inside_direction_write": crash_with_direction_temp,
    "after_direction_removed": lambda m: crash_around(
        m, "remove_direction", after=True
    ),
    "after_owned_copy_removed": crash_after_owned_copy_removed,
    **{f"after_rename_{n}": (lambda m, n=n: crash_after_rename(m, n)) for n in RENAMES},
}


def _build_pair(tmp_path, summary=None, *, hidden=False):
    """Two identical recordings ``(control, crash)``, optionally already hidden."""
    pair = []
    for label in ("control", "crash"):
        recording = build_flat(make_root(tmp_path, label), "rec", summary=summary)
        if hidden:
            code = mig.main(
                [str(recording), "--apply"],
                runtime_running=lambda: False,
                log_dir=tmp_path / "logs",
            )
            assert code == 0
        pair.append(recording)
    return tuple(pair)


def _in_transition(recording: Path) -> bool:
    return os.path.lexists(recording / MOVING_DIR_NAME)


@pytest.mark.parametrize("point", HIDDEN_CRASHES)
def test_hidden_conversion_converges_after_a_crash(
    tmp_path, capsys, monkeypatch, point
):
    control, recording = _build_pair(tmp_path)
    assert run(tmp_path, capsys, control, "--apply")[0] == 0
    with monkeypatch.context() as m, pytest.raises(Crash):
        HIDDEN_CRASHES[point](m)
        mig.main(
            [str(recording), "--apply"],
            runtime_running=lambda: False,
            log_dir=tmp_path / "logs",
        )
    capsys.readouterr()
    if _in_transition(recording):
        with pytest.raises(LayoutInTransitionError):
            state_dir(recording)
        with pytest.raises(LayoutInTransitionError):
            RECORDING_DOCUMENT.at(recording)
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 0, lines
    assert_same(snapshot(recording), snapshot(control))
    assert not os.path.lexists(recording / MOVING_DIR_NAME)
    assert not os.path.lexists(recording / STATE_DIR_NAME / ".direction")


@pytest.mark.parametrize("summary", [None, "owned"])
@pytest.mark.parametrize("point", FLAT_CRASHES)
def test_flat_conversion_converges_after_a_crash(
    tmp_path, capsys, monkeypatch, point, summary
):
    if point == "after_owned_copy_removed" and summary is None:
        pytest.skip("no owned copy to remove")
    if point == f"after_rename_{ENTRY_COUNT + 1}" and summary == "owned":
        pytest.skip("the record is removed first, so one rename fewer happens")
    control, recording = _build_pair(tmp_path, summary, hidden=True)
    assert run(tmp_path, capsys, "--to", "flat", control, "--apply")[0] == 0
    with monkeypatch.context() as m, pytest.raises(Crash):
        FLAT_CRASHES[point](m)
        mig.main(
            ["--to", "flat", str(recording), "--apply"],
            runtime_running=lambda: False,
            log_dir=tmp_path / "logs",
        )
    capsys.readouterr()
    if _in_transition(recording):
        with pytest.raises(LayoutInTransitionError):
            RECORDING_DOCUMENT.at(recording)
    code, lines = run(tmp_path, capsys, "--to", "flat", recording, "--apply")
    assert code == 0, lines
    expected = snapshot(control)
    if point == "after_owned_copy_removed":
        # Documented: the record outlives the copy it vouched for and moves
        # out with the other state; nothing else differs.
        expected[ROOT_SUMMARY.name] = ("f", _record_for(OWNED_SUMMARY))
    assert_same(snapshot(recording), expected)
    assert not os.path.lexists(recording / MOVING_DIR_NAME)
    assert not os.path.lexists(recording / STATE_DIR_NAME)


def test_flat_crash_after_the_last_move_leaves_an_empty_directory_that_is_removed(
    tmp_path, capsys, monkeypatch
):
    _, recording = _build_pair(tmp_path, hidden=True)
    with monkeypatch.context() as m, pytest.raises(Crash):
        crash_around(m, "remove_direction", after=True)
        mig.main(
            ["--to", "flat", str(recording), "--apply"],
            runtime_running=lambda: False,
            log_dir=tmp_path / "logs",
        )
    moving = recording / MOVING_DIR_NAME
    assert moving.is_dir() and os.listdir(moving) == []
    code, lines = run(tmp_path, capsys, "--to", "flat", recording, "--apply")
    assert code == 0, lines
    assert not moving.exists() and (recording / "speakers.json").is_file()


def test_state_lookup_during_the_move_raises(tmp_path, capsys, monkeypatch):
    recording, _ = _build_pair(tmp_path)
    with monkeypatch.context() as m, pytest.raises(Crash):
        crash_after_rename(m, 3)
        mig.main(
            [str(recording), "--apply"],
            runtime_running=lambda: False,
            log_dir=tmp_path / "logs",
        )
    assert (recording / MOVING_DIR_NAME / ".direction").read_text() == "hidden\n"
    assert len(os.listdir(recording / MOVING_DIR_NAME)) == 4  # 3 entries + marker
    for item in ALL_STATE_FILES:
        with pytest.raises(LayoutInTransitionError):
            item.at(recording)
    # A hidden directory beside the moving one still fails closed.
    (recording / STATE_DIR_NAME).mkdir()
    with pytest.raises(LayoutInTransitionError):
        state_dir(recording)


def test_an_interrupted_hidden_conversion_can_be_finished_in_the_hidden_direction_only(
    tmp_path, capsys, monkeypatch
):
    recording, _ = _build_pair(tmp_path)
    with monkeypatch.context() as m, pytest.raises(Crash):
        crash_after_rename(m, 2)
        mig.main(
            [str(recording), "--apply"],
            runtime_running=lambda: False,
            log_dir=tmp_path / "logs",
        )
    before = snapshot(recording)
    code, lines = run(tmp_path, capsys, "--to", "flat", recording, "--apply")
    assert code == 1
    assert "interrupted conversion to hidden; rerun --to hidden" in line_for(
        lines, "rec"
    )
    assert snapshot(recording) == before
    code, lines = run(tmp_path, capsys, recording)
    assert "would resume interrupted conversion to hidden" in line_for(lines, "rec")
    assert snapshot(recording) == before


def test_a_finished_hidden_marker_is_removed_by_the_hidden_run(
    tmp_path, capsys, monkeypatch
):
    control, recording = _build_pair(tmp_path)
    run(tmp_path, capsys, control, "--apply")
    with monkeypatch.context() as m, pytest.raises(Crash):
        crash_after_rename(m, ENTRY_COUNT + 1)
        mig.main(
            [str(recording), "--apply"],
            runtime_running=lambda: False,
            log_dir=tmp_path / "logs",
        )
    marker = recording / STATE_DIR_NAME / ".direction"
    assert marker.read_text() == "hidden\n"
    code, lines = run(tmp_path, capsys, recording)
    assert "would finish a completed conversion to hidden" in line_for(lines, "rec")
    assert marker.exists()
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 0 and not marker.exists()
    assert_same(snapshot(recording), snapshot(control))


def test_going_flat_from_a_finished_hidden_marker_continues_to_flat(
    tmp_path, capsys, monkeypatch
):
    control, recording = _build_pair(tmp_path)
    before = snapshot(control)
    with monkeypatch.context() as m, pytest.raises(Crash):
        crash_after_rename(m, ENTRY_COUNT + 1)
        mig.main(
            [str(recording), "--apply"],
            runtime_running=lambda: False,
            log_dir=tmp_path / "logs",
        )
    code, lines = run(tmp_path, capsys, "--to", "flat", recording, "--apply")
    assert code == 0, lines
    assert_same(snapshot(recording), before)


def test_a_flat_marker_not_yet_moving_continues_only_to_flat(
    tmp_path, capsys, monkeypatch
):
    _, recording = _build_pair(tmp_path, hidden=True)
    with monkeypatch.context() as m, pytest.raises(Crash):
        crash_around(m, "write_direction", after=True)
        mig.main(
            ["--to", "flat", str(recording), "--apply"],
            runtime_running=lambda: False,
            log_dir=tmp_path / "logs",
        )
    hidden = recording / STATE_DIR_NAME
    assert (hidden / ".direction").read_text() == "flat\n"
    before = snapshot(recording)
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 1 and "rerun --to flat" in line_for(lines, "rec")
    assert snapshot(recording) == before
    assert run(tmp_path, capsys, "--to", "flat", recording, "--apply")[0] == 0


@pytest.mark.parametrize("direction", ["hidden", "flat"])
def test_a_racing_collision_stops_without_overwriting(
    tmp_path, capsys, monkeypatch, direction
):
    _, recording = _build_pair(tmp_path, hidden=direction == "flat")
    real = steps.rename_noreplace
    clash = {"made": None}

    def racing(source, target):
        if clash["made"] is None and Path(source).name == "speakers.json":
            Path(target).write_bytes(b"someone else's bytes")
            clash["made"] = Path(target)
        real(source, target)

    monkeypatch.setattr(steps, "rename_noreplace", racing)
    args = ["--to", direction, recording, "--apply"]
    code, lines = run(tmp_path, capsys, *args)
    assert code == 1
    assert "stopped: speakers.json already exists at the destination" in line_for(
        lines, "rec"
    )
    assert clash["made"].read_bytes() == b"someone else's bytes"
    source = recording if direction == "hidden" else recording / MOVING_DIR_NAME
    assert (source / "speakers.json").read_bytes() == b"rec:speakers.json"


def test_a_collision_discovered_on_resume_refuses_and_keeps_both_files(
    tmp_path, capsys, monkeypatch
):
    _, recording = _build_pair(tmp_path)
    with monkeypatch.context() as m, pytest.raises(Crash):
        crash_after_rename(m, 2)
        mig.main(
            [str(recording), "--apply"],
            runtime_running=lambda: False,
            log_dir=tmp_path / "logs",
        )
    moved = sorted(set(os.listdir(recording / MOVING_DIR_NAME)) - {".direction"})[0]
    (recording / moved).write_bytes(b"new root file")
    before = snapshot(recording)
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 1
    assert f"name collision, nothing moved ({moved})" in line_for(lines, "rec")
    assert snapshot(recording) == before


def test_a_crashed_run_does_not_stop_other_recordings_on_rerun(
    tmp_path, capsys, monkeypatch
):
    root = make_root(tmp_path)
    first, second = build_flat(root, "a"), build_flat(root, "b")
    with monkeypatch.context() as m, pytest.raises(Crash):
        crash_after_rename(m, 5)
        mig.main(
            ["--all", "--root", str(root), "--apply"],
            runtime_running=lambda: False,
            log_dir=tmp_path / "logs",
        )
    assert (second / "speakers.json").exists() and not (
        second / STATE_DIR_NAME
    ).exists()
    code, lines = run(tmp_path, capsys, "--all", "--root", root, "--apply")
    assert code == 0, lines
    for recording in (first, second):
        assert (recording / STATE_DIR_NAME / "speakers.json").is_file()
        assert not (recording / MOVING_DIR_NAME).exists()


def test_a_leftover_publisher_staging_file_is_listed_and_never_blocks(
    tmp_path, capsys, monkeypatch
):
    _, recording = _build_pair(tmp_path)
    staged = recording / ".summary.md.0123abcd.staged"
    staged.write_bytes(b"x")
    code, lines = run(tmp_path, capsys, recording)
    assert code == 0 and ".summary.md.0123abcd.staged" in line_for(lines, "rec")
    assert staged.read_bytes() == b"x"

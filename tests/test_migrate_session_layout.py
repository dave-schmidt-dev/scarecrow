"""Tests for the recording layout migration command (refusals and round trip)."""

from __future__ import annotations

import hashlib
import json
import os
import socket
from pathlib import Path

import pytest

from scarecrow.session_layout import (
    ALL_STATE_FILES,
    ARCHIVE_JOBS,
    ARCHIVE_TURN_SPANS_INCOMPLETE,
    AUDIO_COMPACTION_DIR,
    LAYOUT_CLIENT_MARKER_NAME,
    MOVING_DIR_NAME,
    NATIVE_DECISIONS,
    ROOT_SUMMARY,
    STATE_DIR_NAME,
    SUMMARY_REQUESTS,
    SUMMARY_VERSIONS,
)
from scripts import _migrate_session_layout_steps as steps
from scripts import migrate_session_layout as mig
from tests._session_layout_support import write_dead_marker, write_transcript

DIR_ITEMS = (ARCHIVE_JOBS, SUMMARY_VERSIONS, SUMMARY_REQUESTS, NATIVE_DECISIONS)
# Refusal cases below cover these two; the every-name fixture leaves them out.
LEFT_OUT = (AUDIO_COMPACTION_DIR, ARCHIVE_TURN_SPANS_INCOMPLETE)
FAMILY_NAMES = (
    "diarization_mic.json",
    "embeddings_mic_seg2.json",
    "aec_near_input_1.wav",
    ".recording_document.v1.previous.json",
)
OWNED_SUMMARY = b"## Summary\n\nowned copy bytes\n"
UNKNOWN_ROOT_NAMES = (
    "legacy_derivatives",
    "legacy-provenance.json",
    "summary.generated.md",
    "notes.bak",
    "notes.reference",
    "mystery.dat",
)
STAGED_LEFTOVER = ".summary.md.0123abcd.staged"


def _record_for(summary: bytes) -> bytes:
    digest = hashlib.sha256(summary).hexdigest()
    return json.dumps({"schema": 1, "hashes": [digest]}).encode()


def build_flat(root: Path, name: str = "rec", *, summary: str | None = None) -> Path:
    """A flat recording holding every state name and family plus root content.

    ``summary`` is ``"owned"`` (root summary.md plus a matching record),
    ``"unowned"`` (a root summary.md the record does not list) or ``None``.
    """
    recording = root / name
    recording.mkdir(parents=True)
    write_transcript(recording)
    (recording / "audio.flac").write_bytes(b"flac:" + name.encode())
    (recording / "reports").mkdir()
    (recording / "reports" / "r.txt").write_bytes(b"report")
    (recording / "exports").mkdir()
    for item in ALL_STATE_FILES:
        if item in LEFT_OUT:
            continue
        path = recording / item.name
        if item in DIR_ITEMS:
            nested = path / "resolved" if item is NATIVE_DECISIONS else path
            nested.mkdir(parents=True)
            (nested / "inner.json").write_bytes(f"{name}:{item.name}".encode())
        else:
            path.write_bytes(f"{name}:{item.name}".encode())
    for family in FAMILY_NAMES:
        (recording / family).write_bytes(f"{name}:{family}".encode())
    for unknown in (*UNKNOWN_ROOT_NAMES, STAGED_LEFTOVER):
        path = recording / unknown
        if unknown == "legacy_derivatives":
            path.mkdir()
            (path / "d.txt").write_bytes(b"derived")
        else:
            path.write_bytes(f"{name}:{unknown}".encode())
    if summary == "owned":
        (recording / "summary.md").write_bytes(OWNED_SUMMARY)
        (recording / ROOT_SUMMARY.name).write_bytes(_record_for(OWNED_SUMMARY))
    elif summary == "unowned":
        (recording / "summary.md").write_bytes(b"legacy original, hand edited")
        (recording / ROOT_SUMMARY.name).write_bytes(_record_for(OWNED_SUMMARY))
    return recording


def snapshot(path: Path) -> dict[str, tuple]:
    """Every entry beneath ``path`` with its kind and bytes (symlinks unfollowed)."""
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


def assert_same(actual: dict, expected: dict) -> None:
    """Compare two snapshots and name the differing entries on failure."""
    differing = sorted(
        k for k in actual.keys() | expected.keys() if actual.get(k) != expected.get(k)
    )
    assert not differing, differing


def make_root(tmp_path: Path, name: str = "recordings") -> Path:
    """A recordings root that a layout-aware app has already written to."""
    root = tmp_path / name
    root.mkdir()
    (root / LAYOUT_CLIENT_MARKER_NAME).write_text("{}\n")
    return root


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """No real log directory, document load or publish for every-name fixtures."""
    monkeypatch.setattr(mig, "_verify", lambda recording: None)
    monkeypatch.setattr(mig, "PROJECT_ROOT", tmp_path / "project")
    monkeypatch.setattr(steps, "reconcile_root_summary", lambda recording: True)


def run(tmp_path, capsys, *argv, running=False):
    """Run the command; return ``(exit code, output lines)``."""
    capsys.readouterr()  # drop output of any direct main() calls before this one
    code = mig.main(
        [str(arg) for arg in argv],
        runtime_running=lambda: running,
        log_dir=tmp_path / "logs",
    )
    return code, capsys.readouterr().out.splitlines()


def line_for(lines: list[str], name: str) -> str:
    """The single result line that begins with a recording name."""
    found = [line for line in lines if line.startswith(f"{name}: ")]
    assert len(found) == 1, lines
    return found[0]


def test_round_trip_is_byte_identical(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(steps, "reconcile_root_summary", lambda recording: True)
    root = make_root(tmp_path)
    for name, summary in (
        ("a-plain", None),
        ("b-owned", "owned"),
        ("c-own", "unowned"),
    ):
        build_flat(root, name, summary=summary)
    before = {p.name: snapshot(p) for p in root.iterdir() if p.is_dir()}

    code, lines = run(tmp_path, capsys, "--all", "--root", root, "--apply")
    assert code == 0, lines
    hidden = root / "a-plain" / STATE_DIR_NAME
    assert hidden.is_dir() and not (hidden / ".direction").exists()
    assert not (root / "a-plain" / MOVING_DIR_NAME).exists()
    assert not (root / "a-plain" / "transcript.jsonl").is_symlink()
    assert (hidden / "recording_document.json").is_file()
    assert not (root / "a-plain" / "recording_document.json").exists()
    assert (root / "a-plain" / "audio.flac").is_file()
    assert (
        root / "c-own" / "summary.md"
    ).read_bytes() == b"legacy original, hand edited"

    code, lines = run(
        tmp_path, capsys, "--to", "flat", "--all", "--root", root, "--apply"
    )
    assert code == 0, lines
    after = {p.name: snapshot(p) for p in root.iterdir() if p.is_dir()}
    # The owned copy and its record are the only thing the round trip removes.
    expected_owned = dict(before["b-owned"])
    del expected_owned["summary.md"]
    del expected_owned[ROOT_SUMMARY.name]
    assert_same(after["a-plain"], before["a-plain"])
    assert_same(after["b-owned"], expected_owned)
    assert_same(after["c-own"], before["c-own"])


def test_owned_copy_and_record_are_removed_when_going_flat(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = build_flat(root, "rec")
    run(tmp_path, capsys, recording, "--apply")
    hidden = recording / STATE_DIR_NAME
    (hidden / ROOT_SUMMARY.name).write_bytes(_record_for(OWNED_SUMMARY))
    (recording / "summary.md").write_bytes(OWNED_SUMMARY)
    code, _ = run(tmp_path, capsys, "--to", "flat", recording, "--apply")
    assert code == 0
    assert not (recording / "summary.md").exists()
    assert not (recording / ROOT_SUMMARY.name).exists()


def test_unowned_summary_is_never_touched_when_going_flat(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = build_flat(root, "rec")
    run(tmp_path, capsys, recording, "--apply")
    (recording / "summary.md").write_bytes(b"owner edit")
    (recording / STATE_DIR_NAME / ROOT_SUMMARY.name).write_bytes(
        _record_for(OWNED_SUMMARY)
    )
    run(tmp_path, capsys, "--to", "flat", recording, "--apply")
    assert (recording / "summary.md").read_bytes() == b"owner edit"


def test_publish_runs_after_the_rename_while_the_marker_stands(
    tmp_path, capsys, monkeypatch
):
    """Publishing before the marker removal lets a crashed run publish again."""
    root = make_root(tmp_path)
    recording = build_flat(root, "rec")
    seen = []

    def spy(path):
        seen.append(
            (
                (path / STATE_DIR_NAME).is_dir(),
                (path / MOVING_DIR_NAME).exists(),
                (path / STATE_DIR_NAME / ".direction").exists(),
            )
        )
        return True

    monkeypatch.setattr(steps, "reconcile_root_summary", spy)
    run(tmp_path, capsys, recording, "--apply")
    assert seen == [(True, False, True)]
    assert not (recording / STATE_DIR_NAME / ".direction").exists()


def test_a_finished_move_with_its_marker_left_publishes_again(
    tmp_path, capsys, monkeypatch
):
    root = make_root(tmp_path)
    recording = build_flat(root, "rec")
    calls = []

    def crash_once(path):
        calls.append(path.name)
        if len(calls) == 1:
            raise KeyboardInterrupt

    monkeypatch.setattr(steps, "reconcile_root_summary", crash_once)
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, capsys, recording, "--apply")
    assert (recording / STATE_DIR_NAME / ".direction").exists()
    run(tmp_path, capsys, recording, "--apply")
    assert calls == ["rec", "rec"]
    assert not (recording / STATE_DIR_NAME / ".direction").exists()


def test_dry_run_changes_nothing(tmp_path, capsys):
    root = make_root(tmp_path)
    build_flat(root, "a")
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, "--all", "--root", root)
    assert code == 0
    assert "would convert to hidden" in line_for(lines, "a")
    assert snapshot(root) == before
    run(tmp_path, capsys, "--all", "--root", root, "--apply")
    hidden = snapshot(root)
    code, lines = run(tmp_path, capsys, "--to", "flat", "--all", "--root", root)
    assert "would convert to flat" in line_for(lines, "a")
    assert snapshot(root) == hidden


def test_second_apply_is_idempotent(tmp_path, capsys):
    root = make_root(tmp_path)
    build_flat(root, "a")
    run(tmp_path, capsys, "--all", "--root", root, "--apply")
    settled = snapshot(root)
    code, lines = run(tmp_path, capsys, "--all", "--root", root, "--apply")
    assert code == 0
    assert line_for(lines, "a") == "a: already hidden; left in place: " + (
        ", ".join(sorted((*UNKNOWN_ROOT_NAMES, STAGED_LEFTOVER)))
    )
    assert snapshot(root) == settled


def test_unknown_root_entries_are_untouched_and_listed(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = build_flat(root, "a", summary="unowned")
    before = {
        n: snapshot(recording)[n]
        for n in UNKNOWN_ROOT_NAMES
        if n != "legacy_derivatives"
    }
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 0
    line = line_for(lines, "a")
    for name in UNKNOWN_ROOT_NAMES:
        assert name in line
        assert os.path.lexists(recording / name)
    assert {n: snapshot(recording)[n] for n in before} == before
    assert "reports" not in line.split("left in place:")[1]


def _refusal(tmp_path, capsys, recording, reason, *extra):
    """Assert a refusal line and that the recording was not changed."""
    before = snapshot(recording)
    code, lines = run(tmp_path, capsys, recording, "--apply", *extra)
    assert code == 1, lines
    line = line_for(lines, recording.name)
    assert "refused" in line and reason in line, line
    assert snapshot(recording) == before


def test_refuses_an_active_recording(tmp_path, capsys):
    recording = build_flat(make_root(tmp_path), "a")
    write_dead_marker(recording)
    _refusal(tmp_path, capsys, recording, ".active exists")


@pytest.mark.parametrize(
    "name", ["audio.wav.incomplete", "audio.wav.partial", "x.tmp", ".incomplete"]
)
def test_refuses_unfinished_root_names(tmp_path, capsys, name):
    recording = build_flat(make_root(tmp_path), "a")
    (recording / name).write_bytes(b"x")
    _refusal(tmp_path, capsys, recording, f"unfinished file present ({name})")


def test_refuses_an_unfinished_state_name(tmp_path, capsys):
    recording = build_flat(make_root(tmp_path), "a")
    (recording / ARCHIVE_TURN_SPANS_INCOMPLETE.name).write_bytes(b"x")
    _refusal(tmp_path, capsys, recording, "unfinished file present")


def test_refuses_an_unfinished_name_inside_the_state_directory(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = build_flat(root, "a")
    run(tmp_path, capsys, recording, "--apply")
    (recording / STATE_DIR_NAME / "x.partial").write_bytes(b"x")
    _refusal(tmp_path, capsys, recording, "unfinished file present", "--to", "flat")


def test_refuses_a_pending_decision(tmp_path, capsys):
    recording = build_flat(make_root(tmp_path), "a")
    (recording / NATIVE_DECISIONS.name / "req-1.json").write_bytes(b"{}")
    _refusal(tmp_path, capsys, recording, "native decision is pending")


def test_resolved_decisions_do_not_block(tmp_path, capsys):
    recording = build_flat(make_root(tmp_path), "a")
    code, _ = run(tmp_path, capsys, recording, "--apply")
    assert code == 0


@pytest.mark.parametrize("name", ["phone_import.json", "iphone_events.jsonl"])
def test_refuses_phone_imports(tmp_path, capsys, name):
    recording = build_flat(make_root(tmp_path), "a")
    (recording / name).write_bytes(b"{}")
    _refusal(tmp_path, capsys, recording, "phone import")


def test_refuses_a_phone_named_recording(tmp_path, capsys):
    recording = build_flat(make_root(tmp_path), "2026-07-01_phone")
    _refusal(tmp_path, capsys, recording, "phone import")


def test_refuses_an_unfinished_compaction_directory(tmp_path, capsys):
    recording = build_flat(make_root(tmp_path), "a")
    (recording / AUDIO_COMPACTION_DIR.name).mkdir()
    _refusal(tmp_path, capsys, recording, "audio compaction work directory")


def test_finished_compaction_record_moves_like_any_state_file(tmp_path, capsys):
    recording = build_flat(make_root(tmp_path), "a")
    code, _ = run(tmp_path, capsys, recording, "--apply")
    assert code == 0
    assert (recording / STATE_DIR_NAME / "audio_compaction.json").is_file()


def test_refuses_a_symlinked_recording(tmp_path, capsys):
    root = make_root(tmp_path)
    real = build_flat(tmp_path, "real")
    (root / "link").symlink_to(real)
    before = snapshot(real)
    code, lines = run(tmp_path, capsys, root / "link", "--apply")
    assert code == 1 and "not a direct non-symlink" in line_for(lines, "link")
    assert snapshot(real) == before


def test_refuses_a_recording_outside_the_root(tmp_path, capsys):
    root = make_root(tmp_path)
    outside = build_flat(tmp_path / "elsewhere", "a")
    before = snapshot(outside)
    code, lines = run(tmp_path, capsys, outside, "--root", root, "--apply")
    assert code == 1 and "not a direct non-symlink" in line_for(lines, "a")
    assert snapshot(outside) == before


def test_all_reports_a_symlinked_child_and_skips_dot_directories(tmp_path, capsys):
    root = make_root(tmp_path)
    build_flat(root, "a")
    (root / "link").symlink_to(root / "a")
    (root / ".trash-intents").mkdir()
    code, lines = run(tmp_path, capsys, "--all", "--root", root)
    assert code == 1
    assert "refused" in line_for(lines, "link")
    assert not any(line.startswith(".trash") for line in lines)


def test_refuses_a_recording_with_both_directories(tmp_path, capsys):
    recording = build_flat(make_root(tmp_path), "a")
    (recording / STATE_DIR_NAME).mkdir()
    (recording / MOVING_DIR_NAME).mkdir()
    (recording / MOVING_DIR_NAME / "x").write_bytes(b"1")
    _refusal(tmp_path, capsys, recording, "both .scarecrow and .scarecrow.moving")


def test_refuses_a_nonempty_moving_directory_without_direction(tmp_path, capsys):
    recording = build_flat(make_root(tmp_path), "a")
    (recording / MOVING_DIR_NAME).mkdir()
    (recording / MOVING_DIR_NAME / "x").write_bytes(b"1")
    _refusal(tmp_path, capsys, recording, "has entries but no .direction")


def test_refuses_to_continue_the_other_direction(tmp_path, capsys):
    recording = build_flat(make_root(tmp_path), "a")
    (recording / MOVING_DIR_NAME).mkdir()
    (recording / MOVING_DIR_NAME / ".direction").write_text("hidden\n")
    _refusal(tmp_path, capsys, recording, "rerun --to hidden", "--to", "flat")


def test_refuses_a_garbled_direction_marker(tmp_path, capsys):
    recording = build_flat(make_root(tmp_path), "a")
    (recording / MOVING_DIR_NAME).mkdir()
    (recording / MOVING_DIR_NAME / ".direction").write_text("sideways\n")
    _refusal(tmp_path, capsys, recording, "not hidden or flat")


def test_going_flat_refuses_a_root_name_collision_before_moving(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = build_flat(root, "a")
    run(tmp_path, capsys, recording, "--apply")
    (recording / "speakers.json").write_bytes(b"root copy")
    before = snapshot(recording)
    code, lines = run(tmp_path, capsys, "--to", "flat", recording, "--apply")
    assert code == 1
    assert "name collision, nothing moved (speakers.json)" in line_for(lines, "a")
    assert snapshot(recording) == before
    assert (recording / "speakers.json").read_bytes() == b"root copy"


def test_refuses_the_whole_run_while_the_runtime_runs(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = build_flat(root, "a")
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, recording, "--apply", running=True)
    assert code == 2
    assert "Quit the Scarecrow app as well" in lines[0]
    assert snapshot(root) == before


def test_refuses_hidden_without_the_layout_marker_and_names_it(tmp_path, capsys):
    root = tmp_path / "recordings"
    root.mkdir()
    recording = build_flat(root, "a")
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 2
    assert str(root / LAYOUT_CLIENT_MARKER_NAME) in lines[0]
    assert snapshot(root) == before


def test_going_flat_does_not_need_the_layout_marker(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = build_flat(root, "a")
    run(tmp_path, capsys, recording, "--apply")
    (root / LAYOUT_CLIENT_MARKER_NAME).unlink()
    code, _ = run(tmp_path, capsys, "--to", "flat", recording, "--apply")
    assert code == 0 and (recording / "speakers.json").is_file()


def test_verification_failure_is_reported_and_not_undone(tmp_path, capsys, monkeypatch):
    def broken(recording):
        raise ValueError("synthetic")

    monkeypatch.setattr(mig, "_verify", broken)
    recording = build_flat(make_root(tmp_path), "a")
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 1
    assert "moved but verification failed (ValueError)" in line_for(lines, "a")
    assert (recording / STATE_DIR_NAME / "speakers.json").is_file()


def test_real_verification_loads_the_document_through_the_normal_path(
    tmp_path, capsys, monkeypatch
):
    monkeypatch.undo()
    monkeypatch.setattr(mig, "PROJECT_ROOT", tmp_path / "project")
    root = make_root(tmp_path)
    recording = root / "a"
    recording.mkdir()
    write_transcript(recording)
    (recording / "speakers.json").write_bytes(b"{}")
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 0, lines
    assert "converted to hidden" in line_for(lines, "a")


@pytest.mark.parametrize("listening", [True, False])
def test_runtime_check_follows_the_socket(tmp_path, monkeypatch, listening):
    monkeypatch.chdir(tmp_path)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind("s.sock")
    if listening:
        server.listen(1)
    try:
        assert mig.runtime_is_running([Path("s.sock")]) is listening
    finally:
        server.close()
    assert mig.runtime_is_running([Path("missing.sock")]) is False


def test_usage_errors_exit_two(tmp_path, capsys):
    with pytest.raises(SystemExit) as raised:
        mig.main([], runtime_running=lambda: False, log_dir=tmp_path / "logs")
    assert raised.value.code == 2
    with pytest.raises(SystemExit):
        mig.main(["--all"], runtime_running=lambda: False, log_dir=tmp_path / "logs")


def test_end_to_end_with_a_real_selected_summary(tmp_path, capsys, monkeypatch):
    """Real publish and real verification: the owned copy appears, then goes."""
    from tests.test_recording_root_summary import (
        _generate,
        _recording,
        _version_bytes,
    )

    monkeypatch.undo()
    monkeypatch.setattr(mig, "PROJECT_ROOT", tmp_path / "project")
    store, session, job = _recording(tmp_path, "flat")
    _generate(store, job, "v1", 0, "first")
    (tmp_path / LAYOUT_CLIENT_MARKER_NAME).write_text("{}\n")
    selected = _version_bytes(session, "v1")
    assert not (session / "summary.md").exists()

    code, lines = run(tmp_path, capsys, session, "--root", tmp_path, "--apply")
    assert code == 0, lines
    assert "converted to hidden" in line_for(lines, "synthetic")
    assert (session / "summary.md").read_bytes() == selected
    assert (session / STATE_DIR_NAME / ROOT_SUMMARY.name).is_file()

    code, lines = run(
        tmp_path, capsys, "--to", "flat", session, "--root", tmp_path, "--apply"
    )
    assert code == 0, lines
    assert not (session / "summary.md").exists()
    assert not (session / ROOT_SUMMARY.name).exists()
    assert not (session / STATE_DIR_NAME).exists()
    assert (session / "summary_versions").is_dir()

"""Migration hardening: socket discovery, entry types, publish failure, dry run."""

from __future__ import annotations

import os
import socket
from pathlib import Path

import pytest

from scarecrow.session_layout import (
    ARCHIVE_TURN_SPANS_INCOMPLETE,
    LAYOUT_CLIENT_MARKER_NAME,
    MOVING_DIR_NAME,
    NATIVE_DECISIONS,
    ROOT_SUMMARY,
    STATE_DIR_NAME,
)
from scripts import _migrate_session_layout_steps as steps
from scripts import migrate_session_layout as mig
from tests.test_migrate_session_layout import (
    assert_same,
    build_flat,
    line_for,
    make_root,
    run,
    snapshot,
)

HEX = "0123abcd" * 4
APP_SOCKET = "Library/Application Support/Scarecrow/Runtime/native-bridge.sock"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """No real document load or publish, no real log directory."""
    monkeypatch.setattr(mig, "_verify", lambda recording: None)
    monkeypatch.setattr(mig, "PROJECT_ROOT", tmp_path / "project")
    monkeypatch.setattr(steps, "reconcile_root_summary", lambda recording: True)


def _clear_socket_env(monkeypatch):
    monkeypatch.delenv("SCARECROW_BRIDGE_SOCKET", raising=False)
    monkeypatch.delenv("SCARECROW_RUNTIME_DIR", raising=False)


def test_default_sockets_include_the_app_and_checkout_endpoints(monkeypatch, tmp_path):
    _clear_socket_env(monkeypatch)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    assert mig.runtime_socket_paths() == [
        tmp_path / "project" / ".runtime" / "native-bridge.sock",
        tmp_path / "home" / APP_SOCKET,
    ]
    monkeypatch.setenv("SCARECROW_BRIDGE_SOCKET", str(tmp_path / "x.sock"))
    assert mig.runtime_socket_paths() == [
        tmp_path / "x.sock",
        tmp_path / "project" / ".runtime" / "native-bridge.sock",
        tmp_path / "home" / APP_SOCKET,
    ]


def test_an_inherited_socket_override_does_not_hide_a_checkout_runtime(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)  # relative paths keep AF_UNIX under its limit
    monkeypatch.setenv("SCARECROW_BRIDGE_SOCKET", "elsewhere.sock")
    monkeypatch.setenv("SCARECROW_RUNTIME_DIR", "elsewhere")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("h")))
    monkeypatch.setattr(mig, "PROJECT_ROOT", Path("project"))
    assert mig.runtime_is_running() is False
    Path("project/.runtime").mkdir(parents=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind("project/.runtime/native-bridge.sock")
    server.listen(8)
    try:
        assert mig.runtime_is_running() is True
    finally:
        server.close()


@pytest.mark.parametrize("listening", [True, False])
def test_a_runtime_on_the_app_default_socket_is_found(
    tmp_path, capsys, monkeypatch, listening
):
    """No socket path is injected: the app's own default endpoint is probed."""
    _clear_socket_env(monkeypatch)
    monkeypatch.chdir(tmp_path)  # relative paths keep AF_UNIX under its limit
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("h")))
    monkeypatch.setattr(mig, "PROJECT_ROOT", Path("project"))
    endpoint = Path("h") / APP_SOCKET
    endpoint.parent.mkdir(parents=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(os.fspath(endpoint))
    if listening:
        server.listen(8)  # unaccepted probes stay queued; a full queue refuses
    recording = build_flat(make_root(tmp_path), "rec")
    try:
        assert mig.runtime_is_running() is listening
        code = mig.main([str(recording), "--apply"], log_dir=tmp_path / "logs")
    finally:
        server.close()
    assert code == (mig.EXIT_REFUSED_RUN if listening else 0)
    assert (recording / STATE_DIR_NAME).exists() is not listening


def test_a_missing_overlong_socket_path_is_not_a_running_runtime(tmp_path):
    assert (
        mig.runtime_is_running([tmp_path / ("d" * 120) / "native-bridge.sock"]) is False
    )


def _names_and_kinds(root: Path) -> dict[str, int]:
    """Every entry's file type without opening it (a FIFO read would block)."""
    return {
        os.path.join(current, entry): os.lstat(os.path.join(current, entry)).st_mode
        for current, dirs, files in os.walk(root, followlinks=False)
        for entry in (*dirs, *files)
    }


def _plant(kind: str, path: Path, outside: Path) -> None:
    if kind == "absolute link":
        path.symlink_to(outside)
    elif kind == "relative link":
        path.symlink_to(Path("..") / outside.name)
    else:
        os.mkfifo(path)


@pytest.mark.parametrize("kind", ["absolute link", "relative link", "fifo"])
@pytest.mark.parametrize("where", ["speaker_ops.jsonl", "summary_versions/inner.json"])
def test_refuses_a_symlink_or_special_state_entry(tmp_path, capsys, kind, where):
    root = make_root(tmp_path)
    recording = build_flat(root, "rec")
    outside = root / "outside.txt"
    outside.write_bytes(b"outside")
    target = recording / where
    target.unlink()
    _plant(kind, target, outside)
    before = _names_and_kinds(root)
    for extra in ((), ("--apply",)):
        code, lines = run(tmp_path, capsys, recording, *extra)
        assert code == 1, lines
        assert f"symlink or special file ({where})" in line_for(lines, "rec")
    assert _names_and_kinds(root) == before


def test_going_flat_refuses_a_symlink_inside_the_state_directory(tmp_path, capsys):
    root = make_root(tmp_path)
    recording = build_flat(root, "rec")
    assert run(tmp_path, capsys, recording, "--apply")[0] == 0
    (recording / STATE_DIR_NAME / "speaker_ops.jsonl").unlink()
    (recording / STATE_DIR_NAME / "speaker_ops.jsonl").symlink_to("/etc/hosts")
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, "--to", "flat", recording, "--apply")
    assert code == 1 and "symlink or special file" in line_for(lines, "rec")
    assert_same(snapshot(root), before)


def test_a_resumed_conversion_rechecks_what_already_moved(tmp_path, capsys):
    """A link planted in the moving directory between runs is refused."""
    root = make_root(tmp_path)
    recording = build_flat(root, "rec")
    moving = recording / MOVING_DIR_NAME
    moving.mkdir()
    (moving / ".direction").write_text("hidden\n")
    (recording / "speakers.json").rename(moving / "speakers.json")
    (moving / "speaker_ops.jsonl").symlink_to("/etc/hosts")
    (recording / "speaker_ops.jsonl").unlink()
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 1, lines
    assert "symlink or special file" in line_for(lines, "rec")
    assert_same(snapshot(root), before)
    (moving / "speaker_ops.jsonl").unlink()
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 0, lines
    assert (recording / STATE_DIR_NAME / "speakers.json").is_file()


def test_refuses_a_state_directory_nested_too_deeply(tmp_path, capsys):
    recording = build_flat(make_root(tmp_path), "rec")
    deep = recording / "summary_versions"
    for _ in range(steps._MAX_ENTRY_DEPTH + 1):
        deep = deep / "d"
    deep.mkdir(parents=True)
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 1 and "nested too deeply" in line_for(lines, "rec")
    assert not (recording / MOVING_DIR_NAME).exists()


def test_a_failed_publish_keeps_the_marker_and_the_rerun_retries(
    tmp_path, capsys, monkeypatch
):
    recording = build_flat(make_root(tmp_path), "rec")
    outcomes = [OSError("disk full"), True]

    def publish(path):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(steps, "reconcile_root_summary", publish)
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 1
    assert "root summary copy was not written (OSError)" in line_for(lines, "rec")
    marker = recording / STATE_DIR_NAME / ".direction"
    assert marker.read_text() == "hidden\n"
    code, lines = run(tmp_path, capsys, recording)
    assert code == 0 and "would finish" in line_for(lines, "rec")
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 0, lines
    assert not marker.exists() and outcomes == []


def test_an_unowned_root_summary_is_not_a_publish_failure(
    tmp_path, capsys, monkeypatch
):
    recording = build_flat(make_root(tmp_path), "rec", summary="unowned")
    monkeypatch.setattr(steps, "reconcile_root_summary", lambda recording: False)
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 0, lines
    assert not (recording / STATE_DIR_NAME / ".direction").exists()
    assert (recording / "summary.md").read_bytes() == b"legacy original, hand edited"


@pytest.mark.parametrize(
    "leftover", [f".root_summary.json.{HEX}.tmp", f".summary.md.{HEX}.staged"]
)
@pytest.mark.parametrize("direction", ["hidden", "flat"])
def test_publisher_staging_left_by_a_crash_does_not_block_a_rerun(
    tmp_path, capsys, leftover, direction
):
    """A hard crash inside the publisher must leave a state a rerun finishes."""
    recording = build_flat(make_root(tmp_path), "rec")
    state = recording / STATE_DIR_NAME
    assert run(tmp_path, capsys, recording, "--apply")[0] == 0
    if direction == "hidden":
        (state / ".direction").write_text("hidden\n")
    (state / leftover).write_bytes(b"half written")
    code, lines = run(tmp_path, capsys, "--to", direction, recording, "--apply")
    assert code == 0, lines
    assert not list(recording.rglob(leftover))
    assert not list(recording.rglob(".direction"))
    assert (state.is_dir()) is (direction == "hidden")


def test_a_root_file_shaped_like_publisher_staging_is_owner_content(tmp_path, capsys):
    """Only the state directory is swept; the same name at the root refuses or stays."""
    root = make_root(tmp_path)
    recording = build_flat(root, "rec")
    kept = recording / f".summary.md.{HEX}.staged"
    kept.write_bytes(b"owner file")
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 0 and kept.name in line_for(lines, "rec")
    assert kept.read_bytes() == b"owner file"
    blocked = recording / f".root_summary.json.{HEX}.tmp"
    blocked.write_bytes(b"owner file")
    code, lines = run(tmp_path, capsys, "--to", "flat", recording, "--apply")
    assert code == 1 and "unfinished file present" in line_for(lines, "rec")
    assert blocked.read_bytes() == b"owner file"


def test_real_publisher_apply_keeps_unknown_staged_names(tmp_path, capsys, monkeypatch):
    """With the real publisher, root names shaped like staging survive an apply."""
    from tests.test_recording_root_summary import _generate, _recording, _version_bytes

    monkeypatch.undo()
    monkeypatch.setattr(mig, "PROJECT_ROOT", tmp_path / "project")
    store, session, job = _recording(tmp_path, "flat")
    _generate(store, job, "v1", 0, "first")
    (tmp_path / LAYOUT_CLIENT_MARKER_NAME).write_text("{}\n")
    owner_files = [
        session / f".summary.md.{HEX}.staged",
        session / ".summary.md.x.staged",
    ]
    for path in owner_files:
        path.write_bytes(b"owner file")
    code, lines = run(tmp_path, capsys, session, "--root", tmp_path, "--apply")
    assert code == 0, lines
    assert [path.read_bytes() for path in owner_files] == [b"owner file"] * 2
    assert (session / "summary.md").read_bytes() == _version_bytes(session, "v1")
    assert (session / STATE_DIR_NAME / ROOT_SUMMARY.name).is_file()


def test_a_dry_run_writes_no_log(tmp_path, capsys):
    root = make_root(tmp_path)
    build_flat(root, "rec")
    (root / "rec" / ".active").write_text("")
    code, _ = run(tmp_path, capsys, "--all", "--root", root)
    assert code == 1
    assert not (tmp_path / "logs").exists()
    assert not (tmp_path / "project").exists()
    run(tmp_path, capsys, "--all", "--root", root, "--apply")
    assert (tmp_path / "logs" / "migrate_session_layout.log").is_file()


def test_include_pending_moves_decisions_and_the_journal_marker_unchanged(
    tmp_path, capsys
):
    """The owner override converts both ways and loses nothing."""
    root = make_root(tmp_path)
    recording = build_flat(root, "rec")
    request = recording / NATIVE_DECISIONS.name / "speaker-1-SPEAKER_00.json"
    request.write_bytes(b'{"request_id": "r"}')
    (recording / ARCHIVE_TURN_SPANS_INCOMPLETE.name).write_bytes(b"writer active\n")
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 1 and "refused" in line_for(lines, "rec")
    assert_same(snapshot(root), before)
    code, lines = run(tmp_path, capsys, recording, "--include-pending", "--apply")
    assert code == 0, lines
    state = recording / STATE_DIR_NAME
    moved = state / NATIVE_DECISIONS.name / "speaker-1-SPEAKER_00.json"
    assert moved.read_bytes() == b'{"request_id": "r"}'
    assert (
        state / ARCHIVE_TURN_SPANS_INCOMPLETE.name
    ).read_bytes() == b"writer active\n"
    assert not (recording / NATIVE_DECISIONS.name).exists()
    code, lines = run(
        tmp_path, capsys, "--to", "flat", recording, "--include-pending", "--apply"
    )
    assert code == 0, lines
    assert_same(snapshot(root), before)


@pytest.mark.parametrize(
    "blocker", [".active", "audio.wav.partial", "phone_import.json"]
)
def test_include_pending_relaxes_nothing_else(tmp_path, capsys, blocker):
    root = make_root(tmp_path)
    recording = build_flat(root, "rec")
    (recording / blocker).write_bytes(b"")
    before = snapshot(root)
    code, lines = run(tmp_path, capsys, recording, "--include-pending", "--apply")
    assert code == 1 and "refused" in line_for(lines, "rec")
    assert_same(snapshot(root), before)


def test_a_recording_without_a_document_converts_and_keeps_its_summary(
    tmp_path, capsys, monkeypatch
):
    """An old recording with no transcript.jsonl has nothing to publish or verify."""
    monkeypatch.undo()  # real publisher and real verification
    monkeypatch.setattr(mig, "PROJECT_ROOT", tmp_path / "project")
    root = make_root(tmp_path)
    recording = root / "old"
    recording.mkdir()
    (recording / "audio.flac").write_bytes(b"flac")
    (recording / "transcript.txt").write_bytes(b"legacy text")
    (recording / "summary.md").write_bytes(b"legacy original")
    (recording / "audio_compaction.json").write_bytes(b"{}")
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 0, lines
    assert "converted to hidden (1 entries); no recording document" in line_for(
        lines, "old"
    )
    state = recording / STATE_DIR_NAME
    assert sorted(p.name for p in state.iterdir()) == ["audio_compaction.json"]
    assert (recording / "summary.md").read_bytes() == b"legacy original"
    code, lines = run(tmp_path, capsys, recording, "--apply")
    assert code == 0 and "already hidden" in line_for(lines, "old")

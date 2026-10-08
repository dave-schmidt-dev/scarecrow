"""
System-audio segment detection, and main()'s logging/chmod setup (log level,
RotatingFileHandler config, debug-log permissions, legacy-log migration, recordings-root
chmod), via the isolated-main-run helper.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import stat
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# 5. _detect_sys_audio handles WAV-only sessions (uncompressed, pre-Phase-2)
# ---------------------------------------------------------------------------


def test_detect_sys_audio_wav_single_segment(tmp_path: Path) -> None:
    """WAV-only sys audio (no .flac) must be detected as present."""
    from scarecrow import __main__

    (tmp_path / "audio_sys.wav").touch()
    assert __main__._detect_sys_audio(tmp_path, 1) is True


def test_detect_sys_audio_wav_multi_segment(tmp_path: Path) -> None:
    """WAV seg2 file must be detected when n_segments=2."""
    from scarecrow import __main__

    (tmp_path / "audio_sys_seg2.wav").touch()
    assert __main__._detect_sys_audio(tmp_path, 2) is True


def test_detect_sys_audio_no_sys_files(tmp_path: Path) -> None:
    """Session with no sys audio files must return False."""
    from scarecrow import __main__

    (tmp_path / "audio_mic.flac").touch()
    assert __main__._detect_sys_audio(tmp_path, 1) is False


# ---------------------------------------------------------------------------
# 6. Logging hygiene + startup permissions (Task 5.1 / 5.2)
# ---------------------------------------------------------------------------


def _run_main_isolated(tmp_path: Path, argv: list[str]) -> None:
    """Run actual worker startup with test-owned paths and a synthetic server."""
    from scarecrow.config import config
    from scarecrow.native_bridge import supervisor

    fake_server = MagicMock()
    fake_server.serve_forever.side_effect = KeyboardInterrupt()
    with (
        patch.object(config, "DEFAULT_RECORDINGS_DIR", tmp_path / "recordings"),
        patch(
            "scarecrow.native_bridge.logging_setup._bridge_log_path",
            return_value=tmp_path / ".logs" / "scarecrow.log",
        ),
        patch.object(supervisor, "NativeBridgeServer", return_value=fake_server),
    ):
        supervisor.main(
            [
                "--worker",
                "--socket",
                str(tmp_path / "bridge.sock"),
                *(["--debug"] if "--debug" in argv else []),
            ]
        )
    fake_server.close.assert_called_once()


def test_main_default_log_level_is_warning(tmp_path: Path) -> None:
    """Without --debug, the root logger must default to WARNING."""
    _run_main_isolated(tmp_path, ["scarecrow"])
    assert logging.getLogger().level == logging.WARNING


def test_main_debug_flag_raises_log_level_to_debug(tmp_path: Path) -> None:
    """--debug must raise the root logger to DEBUG and be stripped from argv
    before the recording-option flags (--no-sys-audio etc.) are parsed."""
    argv = ["scarecrow", "--debug"]
    _run_main_isolated(tmp_path, argv)
    assert logging.getLogger().level == logging.DEBUG
    # Native argparse consumes its input without mutating the caller list.
    assert argv == ["scarecrow", "--debug"]


def test_main_uses_rotating_file_handler_with_expected_config(tmp_path: Path) -> None:
    """debug.log must be handled by a RotatingFileHandler (1 MiB / 2 backups),
    matching the log-rotation policy from Task 5.1."""
    _run_main_isolated(tmp_path, ["scarecrow"])

    handlers = [
        h
        for h in logging.getLogger().handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
    ]
    assert len(handlers) == 1
    handler = handlers[0]
    assert handler.maxBytes == 1_048_576
    assert handler.backupCount == 2
    assert handler.baseFilename == str(tmp_path / ".logs" / "scarecrow.log")


def test_main_chmods_debug_log_to_0o600(tmp_path: Path) -> None:
    """debug.log must be restricted to owner read/write after the handler
    opens it — it can capture stack traces and paths even with transcript
    content scrubbed at the individual call sites."""
    _run_main_isolated(tmp_path, ["scarecrow"])

    log_path = tmp_path / ".logs" / "scarecrow.log"
    assert log_path.exists()
    mode = stat.S_IMODE(log_path.stat().st_mode)
    assert mode == 0o600


def test_main_copies_legacy_debug_log_without_deleting_or_renaming_source(
    tmp_path: Path,
    capsys,
) -> None:
    """First migration copies ~/.cache/scarecrow/debug.log into .logs/ and
    leaves the legacy file in place (neither deleted nor renamed)."""
    legacy = tmp_path / ".cache" / "scarecrow" / "debug.log"
    legacy.parent.mkdir(parents=True)
    payload = "legacy-debug-log-unique-line\n"
    legacy.write_text(payload, encoding="utf-8")
    rotation = legacy.with_name("debug.log.1")
    rotation.write_text("older\n", encoding="utf-8")

    from scarecrow import __main__

    with (
        patch.object(__main__, "_project_root", return_value=tmp_path),
        patch.object(__main__.Path, "home", return_value=tmp_path),
    ):
        assert __main__._prepare_debug_log() == tmp_path / ".logs" / "scarecrow.log"

    copied = tmp_path / ".logs" / "scarecrow.log"
    assert copied.exists()
    assert payload in copied.read_text(encoding="utf-8")
    assert copied.with_name("scarecrow.log.1").read_text(encoding="utf-8") == "older\n"
    assert legacy.exists(), "legacy source must be retained"
    assert rotation.exists(), "legacy rotation must be retained"
    assert legacy.read_text(encoding="utf-8") == payload
    assert {p.name for p in legacy.parent.iterdir()} == {"debug.log", "debug.log.1"}
    notice = capsys.readouterr().err
    assert "copied 2 old log file" in notice
    assert "left in place" in notice


def test_main_does_not_overwrite_existing_project_log_from_legacy(
    tmp_path: Path,
) -> None:
    """If .logs/scarecrow.log already exists, a leftover cache log is not copied
    over it."""
    project_log = tmp_path / ".logs" / "scarecrow.log"
    project_log.parent.mkdir(parents=True)
    project_log.write_text("already-project-local\n", encoding="utf-8")
    legacy = tmp_path / ".cache" / "scarecrow" / "debug.log"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("should-not-replace\n", encoding="utf-8")

    from scarecrow import __main__

    with (
        patch.object(__main__, "_project_root", return_value=tmp_path),
        patch.object(__main__.Path, "home", return_value=tmp_path),
    ):
        assert __main__._prepare_debug_log() == tmp_path / ".logs" / "scarecrow.log"

    contents = project_log.read_text(encoding="utf-8")
    assert "already-project-local" in contents
    assert "should-not-replace" not in contents
    assert legacy.read_text(encoding="utf-8") == "should-not-replace\n"


@pytest.mark.parametrize(
    "raw",
    [
        b"{}",
        b'{"version":1,"embedding_model":"synthetic","thresholds":'
        b'{"T_high":0.7,"T_low":0.55},"speakers":{}}',
        b'{"version":99,"unsupported":"retained"}',
    ],
)
def test_main_startup_chmods_recordings_root_and_library_file_only(
    tmp_path: Path,
    raw: bytes,
) -> None:
    """The idempotent startup chmod must restrict the recordings root and
    the library file, WITHOUT recursing into historical per-session dirs —
    a pre-existing loosely-permissioned session directory must be left
    untouched.
    """
    # Explicit chmod after mkdir (not mkdir(mode=...)) — same umask caveat
    # this task is guarding against — so the fixture's starting mode is
    # reliable regardless of the test runner's umask.
    recordings_dir = tmp_path / "recordings"
    recordings_dir.mkdir()
    os.chmod(recordings_dir, 0o755)
    library_path = recordings_dir / "known_speakers.json"
    library_path.write_bytes(raw)
    os.chmod(library_path, 0o644)

    # A historical session dir with loose permissions — proves the startup
    # chmod does not walk into it.
    old_session_dir = recordings_dir / "2026-01-01_00-00-00"
    old_session_dir.mkdir()
    os.chmod(old_session_dir, 0o755)

    from scarecrow.speaker_library import SpeakerLibrary

    before = library_path.stat()
    _run_main_isolated(tmp_path, ["scarecrow"])
    _run_main_isolated(tmp_path, ["scarecrow"])
    assert library_path.read_bytes() == raw
    after = library_path.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )
    assert stat.S_IMODE(library_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(recordings_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(old_session_dir.stat().st_mode) == 0o755
    fresh = recordings_dir / "synthetic-library.json"
    library = SpeakerLibrary.load(fresh)
    library.save()
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o600


@pytest.mark.parametrize("existing_root", [False, True])
def test_native_startup_permissions_missing_paths_do_not_create(
    tmp_path: Path, existing_root: bool
):
    root = tmp_path / "recordings"
    if existing_root:
        root.mkdir()
    _run_main_isolated(tmp_path, ["scarecrow"])
    assert root.exists() is existing_root
    assert not (root / "known_speakers.json").exists()


@pytest.mark.parametrize("kind", ["symlink", "dangling", "directory", "fifo"])
def test_native_startup_refuses_nonregular_library_without_following(
    tmp_path: Path, kind: str
):
    root = tmp_path / "recordings"
    root.mkdir()
    path = root / "known_speakers.json"
    outside = tmp_path / "outside-library.json"
    if kind == "symlink":
        outside.write_bytes(b"retained synthetic outside bytes")
        outside.chmod(0o644)
        path.symlink_to(outside)
    elif kind == "dangling":
        path.symlink_to(outside)
    elif kind == "directory":
        path.mkdir()
        path.chmod(0o755)
        (path / "historical.json").write_bytes(b"unchanged")
    else:
        os.mkfifo(path, 0o644)
        path.chmod(0o644)
    before = path.lstat()
    _run_main_isolated(tmp_path, ["scarecrow"])
    after = path.lstat()
    assert (after.st_ino, after.st_mode) == (before.st_ino, before.st_mode)
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    if kind == "symlink":
        assert outside.read_bytes() == b"retained synthetic outside bytes"
        assert stat.S_IMODE(outside.stat().st_mode) == 0o644
    elif kind == "dangling":
        assert not outside.exists() and path.is_symlink()
    elif kind == "directory":
        assert (path / "historical.json").read_bytes() == b"unchanged"
    assert (
        "speaker library permissions"
        in (tmp_path / ".logs" / "scarecrow.log").read_text()
    )


def test_native_startup_refuses_symlink_recordings_root(tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    outside.chmod(0o755)
    library = outside / "known_speakers.json"
    library.write_bytes(b"unsupported but retained")
    library.chmod(0o644)
    (tmp_path / "recordings").symlink_to(outside, target_is_directory=True)
    _run_main_isolated(tmp_path, ["scarecrow"])
    assert stat.S_IMODE(outside.stat().st_mode) == 0o755
    assert stat.S_IMODE(library.stat().st_mode) == 0o644
    assert library.read_bytes() == b"unsupported but retained"
    assert (
        "recordings root permissions"
        in (tmp_path / ".logs" / "scarecrow.log").read_text()
    )


@pytest.mark.parametrize("failure_target", ["root", "library"])
def test_native_startup_permission_failure_visible_and_descriptors_closed(
    tmp_path: Path, monkeypatch, failure_target: str
):
    from scarecrow.native_bridge import supervisor

    root = tmp_path / "recordings"
    root.mkdir()
    root.chmod(0o755)
    library = root / "known_speakers.json"
    library.write_bytes(b"unsupported bytes retained through permission failure")
    library.chmod(0o644)
    descriptors = []
    fchmod = os.fchmod

    def restrict(fd, mode):
        descriptors.append(fd)
        directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        if directory == (failure_target == "root"):
            raise PermissionError("synthetic permission failure")
        fchmod(fd, mode)

    monkeypatch.setattr(supervisor.os, "fchmod", restrict)
    _run_main_isolated(tmp_path, ["scarecrow"])
    assert (
        library.read_bytes() == b"unsupported bytes retained through permission failure"
    )
    assert stat.S_IMODE(root.stat().st_mode) == (
        0o755 if failure_target == "root" else 0o700
    )
    assert stat.S_IMODE(library.stat().st_mode) == (
        0o644 if failure_target == "library" else 0o600
    )
    assert len(descriptors) == 2
    for descriptor in descriptors:
        with pytest.raises(OSError):
            os.fstat(descriptor)
    assert "Could not restrict" in (tmp_path / ".logs" / "scarecrow.log").read_text()


@pytest.mark.integration
def test_transcriber_prepare_with_real_daemon() -> None:
    """Legacy name: actual prepare/preload with a synthetic external daemon RPC.

    The shared client method sends the real warm-ping buffer and records its
    completion. The RPC is synthetic; this does not qualify a live daemon.
    """

    from scarecrow.transcriber import Transcriber

    t = Transcriber()
    t.prepare()
    assert t.is_ready
    with patch("scarecrow.transcriber.client.stt_pcm", return_value="") as rpc:
        t.preload_batch_model()
    rpc.assert_called_once()
    assert len(rpc.call_args.args[0]) == t._cfg.SAMPLE_RATE
    assert t._warmed
    t.shutdown()

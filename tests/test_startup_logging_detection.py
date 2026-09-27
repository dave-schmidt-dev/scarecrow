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
    """Run scarecrow.__main__.main() with argv, HOME, and recordings root all
    pointed at *tmp_path* so it never touches the real user environment.

    Everything downstream of the CLI/model layer is mocked; main() runs
    until ``app.run()`` raises ``KeyboardInterrupt`` (simulating Ctrl+C),
    then proceeds through its (also-mocked) cleanup path.
    """
    from scarecrow import __main__

    fake_transcriber = MagicMock()
    fake_transcriber.prepare.return_value = None
    fake_transcriber.preload_batch_model.return_value = None
    fake_app = MagicMock()
    fake_app.run.side_effect = KeyboardInterrupt()
    fake_app._discard_mode = False
    fake_app._shutdown_summary = ""

    with (
        patch("sys.argv", argv),
        patch("scarecrow.config.DEFAULT_RECORDINGS_DIR", tmp_path / "recordings"),
        patch("scarecrow.__main__.Path.home", return_value=tmp_path),
        patch("scarecrow.__main__._project_root", return_value=tmp_path),
        patch("scarecrow.capture_factories.aggregate_factory", return_value=None),
        patch("scarecrow.transcriber.Transcriber", return_value=fake_transcriber),
        patch("scarecrow.app.ScarecrowApp", return_value=fake_app),
        patch("scarecrow.__main__._wait_for_enter_or_timeout"),
    ):
        __main__.main()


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
    assert "--debug" not in argv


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

    _run_main_isolated(tmp_path, ["scarecrow"])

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

    _run_main_isolated(tmp_path, ["scarecrow"])

    contents = project_log.read_text(encoding="utf-8")
    assert "already-project-local" in contents
    assert "should-not-replace" not in contents
    assert legacy.read_text(encoding="utf-8") == "should-not-replace\n"


def test_main_startup_chmods_recordings_root_and_library_file_only(
    tmp_path: Path,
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
    library_path.write_text("{}", encoding="utf-8")
    os.chmod(library_path, 0o644)

    # A historical session dir with loose permissions — proves the startup
    # chmod does not walk into it.
    old_session_dir = recordings_dir / "2026-01-01_00-00-00"
    old_session_dir.mkdir()
    os.chmod(old_session_dir, 0o755)

    _run_main_isolated(tmp_path, ["scarecrow"])

    assert stat.S_IMODE(recordings_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(library_path.stat().st_mode) == 0o600
    # Untouched — no recursive walk over historical session directories.
    assert stat.S_IMODE(old_session_dir.stat().st_mode) == 0o755


@pytest.mark.integration
def test_transcriber_prepare_with_real_daemon() -> None:
    """Preparation and preload must succeed against the real speech daemon.

    This is the most realistic startup smoke test — it exercises the actual
    daemon-client startup path that runs when the user launches `scarecrow`.
    Daemon availability is a mandatory standing-gate requirement, so this
    integration test intentionally has no local-model or hermetic fallback.
    """

    from scarecrow.transcriber import Transcriber

    t = Transcriber()
    t.prepare()
    assert t.is_ready

    # The warm ping must reach the real daemon and preload its resident model.
    t.preload_batch_model()
    t.shutdown()

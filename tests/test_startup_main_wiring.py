"""
main()'s startup orchestration: app cleanup hook, SIGTERM handler, mic-tap/AEC aggregate
prebuild ordering and its failure warnings, preload_batch_model call.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def test_main_finally_uses_app_cleanup_hook(tmp_path: Path) -> None:
    """The entrypoint finally block must delegate shutdown to the app cleanup hook."""
    from scarecrow import __main__

    fake_transcriber = MagicMock()
    fake_transcriber.prepare.return_value = None
    fake_app = MagicMock()
    fake_app.run.side_effect = KeyboardInterrupt()
    fake_app._discard_mode = False
    fake_app._shutdown_summary = ""

    with (
        # main() now chmods the recordings root/library + debug.log (Task
        # 5.2) — isolate to tmp_path so this doesn't touch the real
        # ~/recordings or <repo>/.logs on the machine running tests.
        patch("scarecrow.config.DEFAULT_RECORDINGS_DIR", tmp_path / "recordings"),
        patch("scarecrow.__main__.Path.home", return_value=tmp_path),
        patch("scarecrow.__main__._project_root", return_value=tmp_path),
        patch("scarecrow.capture_factories.aggregate_factory", return_value=None),
        patch("scarecrow.transcriber.Transcriber", return_value=fake_transcriber),
        patch("scarecrow.app.ScarecrowApp", return_value=fake_app),
        patch("scarecrow.__main__._wait_for_enter_or_timeout"),
    ):
        __main__.main()

    fake_app.cleanup_after_exit.assert_called_once_with()
    fake_app.post_exit_cleanup.assert_called_once_with()


def test_main_registers_sigterm_handler_that_triggers_cleanup(tmp_path: Path) -> None:
    """SIGTERM (a plain `kill`, or a terminal window closing) must trigger the
    same clean-shutdown path as Ctrl+C, not Python's default immediate-kill
    disposition, which skips the `finally` block entirely.

    2026-08-02 incident: a live `scarecrow` process survived its terminal
    window closing, got silently re-parented to launchd, and kept recording
    for ~50 minutes with the WAV files never finalized -- root cause was
    SIGTERM having no handler at all.
    """
    import signal

    from scarecrow import __main__

    fake_transcriber = MagicMock()
    fake_transcriber.prepare.return_value = None
    fake_app = MagicMock()
    fake_app._discard_mode = False
    fake_app._shutdown_summary = ""

    captured_handlers = {}

    def fake_signal(sig, handler):
        captured_handlers[sig] = handler

    def fake_run():
        # Simulate an external `kill`/window-close arriving mid-run.
        captured_handlers[signal.SIGTERM](signal.SIGTERM, None)

    fake_app.run.side_effect = fake_run

    with (
        patch("scarecrow.config.DEFAULT_RECORDINGS_DIR", tmp_path / "recordings"),
        patch("scarecrow.__main__.Path.home", return_value=tmp_path),
        patch("scarecrow.__main__._project_root", return_value=tmp_path),
        patch("scarecrow.capture_factories.aggregate_factory", return_value=None),
        patch("scarecrow.transcriber.Transcriber", return_value=fake_transcriber),
        patch("scarecrow.app.ScarecrowApp", return_value=fake_app),
        patch("scarecrow.__main__._wait_for_enter_or_timeout"),
        patch(
            "scarecrow.__main__.signal.signal", side_effect=fake_signal
        ) as mock_signal,
    ):
        __main__.main()  # must not raise -- the handler's KeyboardInterrupt is caught

    registered_signals = {call.args[0] for call in mock_signal.call_args_list}
    assert signal.SIGTERM in registered_signals
    if hasattr(signal, "SIGHUP"):
        assert signal.SIGHUP in registered_signals

    # The SIGTERM-triggered exit must go through the exact same cleanup path
    # as a normal quit (same assertions as the KeyboardInterrupt test above).
    fake_app.cleanup_after_exit.assert_called_once_with()
    fake_app.post_exit_cleanup.assert_called_once_with()


def test_main_builds_mic_tap_aggregate_before_scarecrow_app(tmp_path: Path) -> None:
    """The mic+tap aggregate (signal-level AEC) must be built and its
    sounddevice index resolved BEFORE ScarecrowApp is constructed — i.e.
    before any sounddevice stream can be opened.

    Regression guard (2026-07-22 sys-audio-silence postmortem): building
    this aggregate later, inside ScarecrowApp._start_recording (after the
    raw mic + system-tap streams are already open), lets
    create_mic_tap_aggregate's own PortAudio index-resolution reinit
    silently kill those already-open streams with no error surfaced. This
    asserts the ORDERING invariant via call-order tracking, not just that
    the call happens somewhere.
    """
    from scarecrow import __main__

    call_order: list[str] = []
    sentinel_handle = object()

    def _fake_create_mic_tap(*args, **kwargs):
        call_order.append("create_mic_tap_aggregate")
        return sentinel_handle

    fake_transcriber = MagicMock()
    fake_transcriber.prepare.return_value = None
    fake_transcriber.preload_batch_model.return_value = None
    fake_app = MagicMock()
    fake_app.run.side_effect = KeyboardInterrupt()
    fake_app._discard_mode = False
    fake_app._shutdown_summary = ""

    def _fake_app_ctor(*args, **kwargs):
        call_order.append("ScarecrowApp")
        return fake_app

    with (
        patch("scarecrow.config.DEFAULT_RECORDINGS_DIR", tmp_path / "recordings"),
        patch("scarecrow.__main__.Path.home", return_value=tmp_path),
        patch("scarecrow.__main__._project_root", return_value=tmp_path),
        patch(
            "scarecrow.capture_factories.aggregate_factory",
            side_effect=_fake_create_mic_tap,
        ) as mock_create_tap,
        patch("scarecrow.transcriber.Transcriber", return_value=fake_transcriber),
        patch("scarecrow.app.ScarecrowApp", side_effect=_fake_app_ctor) as mock_app_cls,
        patch("scarecrow.__main__._wait_for_enter_or_timeout"),
    ):
        __main__.main()

    mock_create_tap.assert_called_once_with(mic_uid="BuiltInMicrophoneDevice")
    assert call_order == ["create_mic_tap_aggregate", "ScarecrowApp"], (
        "mic+tap aggregate must be fully built before ScarecrowApp is "
        f"constructed, got order: {call_order}"
    )
    _, kwargs = mock_app_cls.call_args
    assert kwargs["mic_tap_handle"] is sentinel_handle


def test_main_warns_when_sys_audio_creation_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """P2·2.3 / plan item 9: create_mic_tap_aggregate() returning None (e.g. because
    _find_sounddevice_index() hit a PortAudio reinit failure) must now
    surface a user-visible warning on the startup banner, not just a
    file-only log.warning(). Regression guard for the silent-degradation
    gap: before this fix, sys audio silently fell back to mic-only with no
    signal on stdout/stderr at all — the "System audio: Process Tap" line
    was simply omitted from the banner.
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
        patch("sys.argv", ["scarecrow"]),
        patch("scarecrow.config.DEFAULT_RECORDINGS_DIR", tmp_path / "recordings"),
        patch("scarecrow.__main__.Path.home", return_value=tmp_path),
        patch("scarecrow.__main__._project_root", return_value=tmp_path),
        patch("scarecrow.capture_factories.aggregate_factory", return_value=None),
        patch("scarecrow.transcriber.Transcriber", return_value=fake_transcriber),
        patch("scarecrow.app.ScarecrowApp", return_value=fake_app),
        patch("scarecrow.__main__._wait_for_enter_or_timeout"),
    ):
        __main__.main()

    captured = capsys.readouterr()
    assert "System audio: unavailable" in captured.err


def test_main_no_sys_audio_still_prebuilds_aec_aggregate_without_sys_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--no-sys-audio disables archival output, but AEC still uses the
    pre-created mic+tap aggregate and must not emit a sys-output warning."""
    from scarecrow import __main__

    fake_transcriber = MagicMock()
    fake_transcriber.prepare.return_value = None
    fake_transcriber.preload_batch_model.return_value = None
    fake_app = MagicMock()
    fake_app.run.side_effect = KeyboardInterrupt()
    fake_app._discard_mode = False
    fake_app._shutdown_summary = ""

    with (
        patch("sys.argv", ["scarecrow", "--no-sys-audio"]),
        patch("scarecrow.config.DEFAULT_RECORDINGS_DIR", tmp_path / "recordings"),
        patch("scarecrow.__main__.Path.home", return_value=tmp_path),
        patch("scarecrow.__main__._project_root", return_value=tmp_path),
        patch("scarecrow.capture_factories.aggregate_factory") as mock_create_tap,
        patch("scarecrow.transcriber.Transcriber", return_value=fake_transcriber),
        patch("scarecrow.app.ScarecrowApp", return_value=fake_app),
        patch("scarecrow.__main__._wait_for_enter_or_timeout"),
    ):
        __main__.main()

        mock_create_tap.assert_called_once_with(mic_uid="BuiltInMicrophoneDevice")
    captured = capsys.readouterr()
    assert "System audio: unavailable" not in captured.err


def test_main_warns_when_mic_tap_creation_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """P2·2.3 / plan item 9: create_mic_tap_aggregate() returning None (the
    same _find_sounddevice_index() failure mode as the sys-tap case above)
    must also surface a user-visible startup warning, distinct from the sys
    audio one, since AEC remains active and retries the aggregate build
    mid-session, but loses the safer pre-build path.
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
        patch("sys.argv", ["scarecrow"]),
        patch("scarecrow.config.DEFAULT_RECORDINGS_DIR", tmp_path / "recordings"),
        patch("scarecrow.__main__.Path.home", return_value=tmp_path),
        patch("scarecrow.__main__._project_root", return_value=tmp_path),
        patch("scarecrow.capture_factories.aggregate_factory", return_value=None),
        patch("scarecrow.transcriber.Transcriber", return_value=fake_transcriber),
        patch("scarecrow.app.ScarecrowApp", return_value=fake_app),
        patch("scarecrow.__main__._wait_for_enter_or_timeout"),
    ):
        __main__.main()

    captured = capsys.readouterr()
    assert "Signal-level AEC: mic+tap pre-build unavailable" in captured.err


def test_main_calls_preload_batch_model(tmp_path: Path) -> None:
    """main() must call transcriber.preload_batch_model() during startup."""
    from scarecrow import __main__

    fake_transcriber = MagicMock()
    fake_transcriber.prepare.return_value = None
    fake_transcriber.preload_batch_model.return_value = None
    fake_app = MagicMock()
    fake_app.run.side_effect = KeyboardInterrupt()
    fake_app._shutdown_summary = ""

    with (
        patch("scarecrow.config.DEFAULT_RECORDINGS_DIR", tmp_path / "recordings"),
        patch("scarecrow.__main__.Path.home", return_value=tmp_path),
        patch("scarecrow.__main__._project_root", return_value=tmp_path),
        patch("scarecrow.capture_factories.aggregate_factory", return_value=None),
        patch("scarecrow.transcriber.Transcriber", return_value=fake_transcriber),
        patch("scarecrow.app.ScarecrowApp", return_value=fake_app),
        patch("scarecrow.__main__._wait_for_enter_or_timeout"),
    ):
        __main__.main()

    fake_transcriber.preload_batch_model.assert_called_once()

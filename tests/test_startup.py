"""Startup smoke tests — catch failures that the rest of the suite misses.

These tests guard against the classes of failure that have burned us in
production but slipped past unit tests:

1. 55-second startup delays because HF Hub makes network requests instead of
   loading cached models offline.
2. The console-script entry point (`main`) not being importable at all.
3. `Transcriber` not being constructable without crashing on import.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import stat
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import scarecrow.__main__ as scarecrow_main

#: Captured at import, before the autouse fixture below replaces it. The
#: test that checks where the log actually lands has to call the real
#: implementation; through the patched name it would only ever confirm
#: that the fixture works.
_REAL_RESOLVE_LOG_PATH = scarecrow_main._resolve_log_path

# ---------------------------------------------------------------------------
# 1. Package importability
# ---------------------------------------------------------------------------


def test_scarecrow_package_is_importable() -> None:
    """The top-level `scarecrow` package must be importable."""
    import scarecrow  # noqa: F401


def test_scarecrow_config_is_importable() -> None:
    """scarecrow.config must be importable (required by almost every module)."""
    import scarecrow.config  # noqa: F401


def test_scarecrow_transcriber_is_importable() -> None:
    """scarecrow.transcriber must be importable without loading any models."""
    import scarecrow.transcriber  # noqa: F401


def test_scarecrow_app_is_importable() -> None:
    """scarecrow.app must be importable without launching any UI."""
    import scarecrow.app  # noqa: F401


def test_scarecrow_recorder_does_not_import_sounddevice() -> None:
    """Importing scarecrow.recorder must not trigger sounddevice import.

    sounddevice initializes PortAudio at import time, spawning CoreAudio
    background threads that crash the interpreter during test-suite teardown.
    recorder.py must use lazy imports — sounddevice only loads inside
    AudioRecorder.start(), never at module level.
    """
    import scarecrow.recorder

    assert not hasattr(scarecrow.recorder, "sd"), (
        "scarecrow.recorder must not bind 'sd' at module level"
    )


# ---------------------------------------------------------------------------
# 2. Console-script entry point
# ---------------------------------------------------------------------------


def test_main_function_is_importable() -> None:
    """scarecrow.__main__.main must exist and be callable.

    This is the function wired to the `scarecrow` console script in
    pyproject.toml.  If it can't be imported, the script entry point crashes
    before printing a single line.
    """
    from scarecrow.__main__ import main

    assert callable(main)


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
        # ~/recordings or ~/.cache/scarecrow on the machine running tests.
        patch("scarecrow.config.DEFAULT_RECORDINGS_DIR", tmp_path / "recordings"),
        patch("scarecrow.__main__.Path.home", return_value=tmp_path),
        patch("scarecrow.audio_tap.create_mic_tap_aggregate", return_value=None),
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
        patch("scarecrow.audio_tap.create_mic_tap_aggregate", return_value=None),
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
        patch(
            "scarecrow.audio_tap.create_mic_tap_aggregate",
            side_effect=_fake_create_mic_tap,
        ),
        patch("scarecrow.transcriber.Transcriber", return_value=fake_transcriber),
        patch("scarecrow.app.ScarecrowApp", side_effect=_fake_app_ctor) as mock_app_cls,
        patch("scarecrow.__main__._wait_for_enter_or_timeout"),
    ):
        __main__.main()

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
        patch("scarecrow.audio_tap.create_mic_tap_aggregate", return_value=None),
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
        patch("scarecrow.audio_tap.create_mic_tap_aggregate") as mock_create_tap,
        patch("scarecrow.transcriber.Transcriber", return_value=fake_transcriber),
        patch("scarecrow.app.ScarecrowApp", return_value=fake_app),
        patch("scarecrow.__main__._wait_for_enter_or_timeout"),
    ):
        __main__.main()

    mock_create_tap.assert_called_once_with()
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
        patch("scarecrow.audio_tap.create_mic_tap_aggregate", return_value=None),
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
        patch("scarecrow.audio_tap.create_mic_tap_aggregate", return_value=None),
        patch("scarecrow.transcriber.Transcriber", return_value=fake_transcriber),
        patch("scarecrow.app.ScarecrowApp", return_value=fake_app),
        patch("scarecrow.__main__._wait_for_enter_or_timeout"),
    ):
        __main__.main()

    fake_transcriber.preload_batch_model.assert_called_once()


# ---------------------------------------------------------------------------
# 3. HF Hub offline flags set at module level
# ---------------------------------------------------------------------------


def test_hf_hub_offline_set_by_main_module() -> None:
    """HF_HUB_OFFLINE must be set to '1' by __main__ module-level code.

    Without this, HuggingFace Hub tries to fetch model metadata from the
    network on every startup, adding 30-60s of delay even when models are
    cached locally.
    """
    import importlib

    importlib.import_module("scarecrow.__main__")
    assert os.environ.get("HF_HUB_OFFLINE") == "1", (
        "HF_HUB_OFFLINE must be set to '1' at __main__ module level to prevent "
        "network requests during model loading"
    )


def test_hf_hub_disable_implicit_token_set_by_main_module() -> None:
    """HF_HUB_DISABLE_IMPLICIT_TOKEN must be set by __main__ module-level code."""
    import importlib

    importlib.import_module("scarecrow.__main__")
    assert os.environ.get("HF_HUB_DISABLE_IMPLICIT_TOKEN") == "1"


def test_runtime_sets_macos_weasyprint_library_fallback(monkeypatch) -> None:
    """macOS startup must expose Homebrew GLib to WeasyPrint imports."""
    from scarecrow import runtime

    monkeypatch.delenv("DYLD_FALLBACK_LIBRARY_PATH", raising=False)
    monkeypatch.setattr(runtime.sys, "platform", "darwin")

    runtime.configure_runtime_environment()

    assert os.environ["DYLD_FALLBACK_LIBRARY_PATH"] == "/opt/homebrew/lib"


def test_runtime_preserves_existing_macos_library_fallback(monkeypatch) -> None:
    """An explicit loader configuration must take precedence over the default."""
    from scarecrow import runtime

    monkeypatch.setenv("DYLD_FALLBACK_LIBRARY_PATH", "/custom/lib")
    monkeypatch.setattr(runtime.sys, "platform", "darwin")

    runtime.configure_runtime_environment()

    assert os.environ["DYLD_FALLBACK_LIBRARY_PATH"] == "/custom/lib"


def test_resummarize_configures_runtime_before_summarizer_import() -> None:
    """The direct re-summarization script configures PDF runtime dependencies first."""
    source = (Path(__file__).parent.parent / "scripts" / "resummarize.py").read_text(
        encoding="utf-8"
    )

    assert source.index("configure_runtime_environment()") < source.index(
        "from scarecrow.summarizer import summarize_session"
    )


def test_runtime_does_not_set_macos_library_fallback_on_other_platforms(
    monkeypatch,
) -> None:
    """The Homebrew loader fallback must remain macOS-specific."""
    from scarecrow import runtime

    monkeypatch.delenv("DYLD_FALLBACK_LIBRARY_PATH", raising=False)
    monkeypatch.setattr(runtime.sys, "platform", "linux")

    runtime.configure_runtime_environment()

    assert "DYLD_FALLBACK_LIBRARY_PATH" not in os.environ


# ---------------------------------------------------------------------------
# 4. Transcriber construction
# ---------------------------------------------------------------------------


def test_transcriber_can_be_instantiated() -> None:
    """Transcriber() must construct without raising or loading models.

    Catches import-time errors (missing deps, ONNX model not found, etc.)
    that would crash the app before prepare() is even called.
    """
    from scarecrow.transcriber import Transcriber

    t = Transcriber()
    assert not t.is_ready


def test_main_handles_preload_batch_model_failure(tmp_path: Path) -> None:
    """main() must handle preload_batch_model() failures with a clean exit."""
    from scarecrow import __main__

    fake_transcriber = MagicMock()
    fake_transcriber.prepare.return_value = None
    fake_transcriber.preload_batch_model.side_effect = RuntimeError("MLX OOM")

    with (
        patch("scarecrow.config.DEFAULT_RECORDINGS_DIR", tmp_path / "recordings"),
        patch("scarecrow.__main__.Path.home", return_value=tmp_path),
        patch("scarecrow.audio_tap.create_mic_tap_aggregate", return_value=None),
        patch("scarecrow.transcriber.Transcriber", return_value=fake_transcriber),
        patch("scarecrow.__main__._wait_for_enter_or_timeout"),
        pytest.raises(SystemExit) as exc_info,
    ):
        __main__.main()

    assert exc_info.value.code == 1


def test_reprocess_review_loop_accepts_immediately(tmp_path: Path) -> None:
    """Reprocess review loop should stop after the first satisfied answer."""
    from scarecrow import __main__

    summary = tmp_path / "summary.md"
    summary.write_text("## Summary\n\nDraft.\n", encoding="utf-8")

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            return_value=(True, False),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk"),
        patch("builtins.input", return_value="y"),
    ):
        result = __main__._review_reprocessed_summary(
            tmp_path,
            n_segments=1,
            backend=None,
            model=None,
            initial_result=summary,
        )

    assert result == summary


def test_reprocess_review_loop_can_review_again_then_accept(tmp_path: Path) -> None:
    """Reprocess review loop should allow another review pass before accept."""
    from scarecrow import __main__

    summary = tmp_path / "summary.md"
    summary.write_text("## Summary\n\nDraft.\n", encoding="utf-8")

    answers = iter(["e", "y"])
    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            return_value=(True, False),
        ) as review_mock,
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk"),
        patch("builtins.input", side_effect=lambda _: next(answers)),
    ):
        result = __main__._review_reprocessed_summary(
            tmp_path,
            n_segments=1,
            backend=None,
            model=None,
            initial_result=summary,
        )

    assert result == summary
    assert review_mock.call_count == 2


def test_reprocess_review_loop_renders_html_pdf_without_obsidian_on_no_edits(
    tmp_path: Path,
) -> None:
    """No manual edit, no task rewrite → render once with obsidian_dir=None."""
    from scarecrow import __main__

    summary = tmp_path / "summary.md"
    summary.write_text("## Summary\n\nDraft.\n", encoding="utf-8")

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            return_value=(True, False),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk") as render_mock,
        patch("builtins.input", return_value="y"),
    ):
        __main__._review_reprocessed_summary(
            tmp_path,
            n_segments=1,
            backend=None,
            model=None,
            initial_result=summary,
        )

    assert render_mock.call_count == 1
    _, kwargs = render_mock.call_args
    assert kwargs["obsidian_dir"] is None


def test_reprocess_review_loop_renders_with_obsidian_on_manual_edit(
    tmp_path: Path,
) -> None:
    """Manual edit during review → render passes Obsidian dir for re-sync."""
    from scarecrow import __main__

    summary = tmp_path / "summary.md"
    summary.write_text("## Summary\n\nDraft.\n", encoding="utf-8")

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            return_value=(True, True),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(None, False),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk") as render_mock,
        patch("scarecrow.config.OBSIDIAN_VAULT_DIR", Path("/tmp/fake-vault")),
        patch("builtins.input", return_value="y"),
    ):
        __main__._review_reprocessed_summary(
            tmp_path,
            n_segments=1,
            backend=None,
            model=None,
            initial_result=summary,
        )

    assert render_mock.call_count == 1
    _, kwargs = render_mock.call_args
    assert kwargs["obsidian_dir"] == Path("/tmp/fake-vault")


def test_reprocess_review_loop_renders_with_obsidian_on_tasks_rewritten(
    tmp_path: Path,
) -> None:
    """Task rewrite during review → render passes Obsidian dir for re-sync."""
    from scarecrow import __main__

    summary = tmp_path / "summary.md"
    summary.write_text("## Summary\n\nDraft.\n", encoding="utf-8")

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            return_value=(True, False),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            return_value=(["task A"], True),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk") as render_mock,
        patch("scarecrow.config.OBSIDIAN_VAULT_DIR", Path("/tmp/fake-vault")),
        patch("builtins.input", return_value="y"),
    ):
        __main__._review_reprocessed_summary(
            tmp_path,
            n_segments=1,
            backend=None,
            model=None,
            initial_result=summary,
        )

    assert render_mock.call_count == 1
    _, kwargs = render_mock.call_args
    assert kwargs["obsidian_dir"] == Path("/tmp/fake-vault")


def test_reprocess_review_loop_accumulates_edit_flags_across_iterations(
    tmp_path: Path,
) -> None:
    """First iter has manual edit; second iter has none → still re-sync Obsidian."""
    from scarecrow import __main__

    summary = tmp_path / "summary.md"
    summary.write_text("## Summary\n\nDraft.\n", encoding="utf-8")

    summary_review_returns = iter([(True, True), (True, False)])
    task_review_returns = iter([(None, False), (None, False)])
    answers = iter(["e", "y"])

    with (
        patch(
            "scarecrow.summary_review.prompt_for_summary_review",
            side_effect=lambda *a, **kw: next(summary_review_returns),
        ),
        patch(
            "scarecrow.task_review.prompt_for_task_review",
            side_effect=lambda *a, **kw: next(task_review_returns),
        ),
        patch("scarecrow.summarizer.render_html_and_pdf_from_disk") as render_mock,
        patch("scarecrow.config.OBSIDIAN_VAULT_DIR", Path("/tmp/fake-vault")),
        patch("builtins.input", side_effect=lambda _: next(answers)),
    ):
        __main__._review_reprocessed_summary(
            tmp_path,
            n_segments=1,
            backend=None,
            model=None,
            initial_result=summary,
        )

    assert render_mock.call_count == 1
    _, kwargs = render_mock.call_args
    assert kwargs["obsidian_dir"] == Path("/tmp/fake-vault")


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


@pytest.fixture(autouse=True)
def _isolate_the_log_file(tmp_path, monkeypatch):
    """Point the log at tmp_path for every test in this file.

    Autouse rather than a patch inside `_run_main_isolated`, because nine
    separate call sites in this file run `main()` and only one goes through
    that helper. The log used to live under HOME, so patching `Path.home`
    isolated it for free at all nine; it is now project-relative, and a
    per-site patch would silently miss the sites it was not added to -- each
    of which would append to the repo's own `.logs/scarecrow.log` on every
    suite run, including the next test somebody adds here.

    Also blocks the legacy-log migration, which would otherwise copy the real
    ~/.cache/scarecrow logs into tmp_path on the first test that runs main().
    """
    monkeypatch.setattr(
        scarecrow_main,
        "_resolve_log_path",
        lambda: tmp_path / ".logs" / "scarecrow.log",
    )
    monkeypatch.setattr(
        scarecrow_main, "LEGACY_LOG_PATH", tmp_path / "absent" / "debug.log"
    )


def _run_main_isolated(tmp_path: Path, argv: list[str]) -> None:
    """Run scarecrow.__main__.main() with argv, HOME, recordings root and the
    log path all pointed at *tmp_path* so it never touches the real user
    environment.

    The log path is patched explicitly. It used to live under HOME, so
    patching ``Path.home`` isolated it for free; it is now project-relative,
    and without this patch every run of this suite would append to the repo's
    own ``.logs/scarecrow.log``.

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
        patch("scarecrow.audio_tap.create_mic_tap_aggregate", return_value=None),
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


def _legacy_tree(tmp_path: Path, monkeypatch) -> Path:
    """A stand-in ~/.cache/scarecrow with a rotated log set."""
    legacy_dir = tmp_path / "cache" / "scarecrow"
    legacy_dir.mkdir(parents=True)
    for name, body in (
        ("debug.log", "current\n"),
        ("debug.log.1", "older\n"),
        ("debug.log.2", "oldest\n"),
    ):
        path = legacy_dir / name
        path.write_text(body)
        # 0o600 to match the real files, which main() already chmodded. Left at
        # the umask default these would arrive as 0644 and the chmod under test
        # would be doing the work in the test that `copy2` does in production
        # -- passing for a reason that never happens on the real machine. The
        # world-readable case is covered separately below.
        os.chmod(path, 0o600)
    monkeypatch.setattr(scarecrow_main, "LEGACY_LOG_PATH", legacy_dir / "debug.log")
    return legacy_dir


def test_the_legacy_log_is_migrated_with_its_rotations(tmp_path, monkeypatch) -> None:
    """The old log is the only record of past runs and several analysis
    scripts key on it, so the move copies rather than starting fresh -- and
    carries the rotations, since `.1`/`.2` hold the bulk of the history."""
    _legacy_tree(tmp_path, monkeypatch)
    destination = tmp_path / ".logs" / "scarecrow.log"
    destination.parent.mkdir(parents=True)

    scarecrow_main._migrate_legacy_debug_log(destination)

    assert destination.read_text() == "current\n"
    assert destination.with_name("scarecrow.log.1").read_text() == "older\n"
    assert destination.with_name("scarecrow.log.2").read_text() == "oldest\n"


def test_migrated_logs_keep_the_0o600_restriction(tmp_path, monkeypatch) -> None:
    """A log can hold stack traces and paths even with transcript content
    scrubbed at the call sites, so relocating it must not widen its mode."""
    _legacy_tree(tmp_path, monkeypatch)
    destination = tmp_path / ".logs" / "scarecrow.log"
    destination.parent.mkdir(parents=True)

    scarecrow_main._migrate_legacy_debug_log(destination)

    for name in ("scarecrow.log", "scarecrow.log.1", "scarecrow.log.2"):
        mode = stat.S_IMODE((destination.parent / name).stat().st_mode)
        assert mode == 0o600, name


def test_the_migration_runs_once_and_never_overwrites_live_logs(
    tmp_path, monkeypatch
) -> None:
    """Guarded on the destination not existing.

    This is the case that would actually hurt: main() calls the migration on
    every launch, so a version that re-copied would overwrite the running
    log with a stale snapshot from ~/.cache on every single start, silently
    destroying whatever had been written since the move.
    """
    _legacy_tree(tmp_path, monkeypatch)
    destination = tmp_path / ".logs" / "scarecrow.log"
    destination.parent.mkdir(parents=True)
    destination.write_text("live log, written after the migration\n")

    scarecrow_main._migrate_legacy_debug_log(destination)

    assert destination.read_text() == "live log, written after the migration\n"
    assert not destination.with_name("scarecrow.log.1").exists()


def test_no_legacy_log_is_not_an_error(tmp_path, monkeypatch) -> None:
    """A fresh install has nothing to migrate; that is normal, not a failure."""
    monkeypatch.setattr(
        scarecrow_main, "LEGACY_LOG_PATH", tmp_path / "absent" / "debug.log"
    )
    destination = tmp_path / ".logs" / "scarecrow.log"
    destination.parent.mkdir(parents=True)

    scarecrow_main._migrate_legacy_debug_log(destination)

    assert not destination.exists()


def test_the_log_path_is_project_local_not_home_or_cwd(monkeypatch) -> None:
    """The whole point of the move: `.logs/` beside the package, per the
    self-containment convention.

    Asserted against a changed cwd, because a `Path.cwd()`-based
    implementation passes a naive check run from the repo root and then
    scatters a `.logs/` wherever the user happened to launch from.
    """
    resolved = _REAL_RESOLVE_LOG_PATH()
    monkeypatch.chdir(Path(scarecrow_main.__file__).resolve().parent)

    assert _REAL_RESOLVE_LOG_PATH() == resolved
    assert resolved.parent.name == ".logs"
    assert resolved.name == "scarecrow.log"
    assert (
        resolved.parent.parent == Path(scarecrow_main.__file__).resolve().parent.parent
    )


def test_a_world_readable_legacy_log_is_tightened_on_arrival(
    tmp_path, monkeypatch
) -> None:
    """`copy2` preserves mode, so a legacy log that predates the 0o600 chmod
    would arrive still world-readable and stay that way.

    This is the case the explicit chmod exists for; the fixture above uses
    0o600 because that is what the real files are, which means without this
    test the chmod could be deleted with nothing failing.
    """
    legacy_dir = _legacy_tree(tmp_path, monkeypatch)
    os.chmod(legacy_dir / "debug.log", 0o644)
    destination = tmp_path / ".logs" / "scarecrow.log"
    destination.parent.mkdir(parents=True)

    scarecrow_main._migrate_legacy_debug_log(destination)

    assert stat.S_IMODE(destination.stat().st_mode) == 0o600


def test_the_migration_leaves_the_originals_and_says_so(tmp_path, monkeypatch, capsys):
    """The copy is not a move, and the difference is stated rather than assumed.

    Both halves matter. Deleting the legacy tree would be an unprompted delete
    of the user's only record of past runs, so it must not happen; but a copy
    that says nothing leaves the same files in two places with nothing ever
    reporting it, which is the scattering the move existed to end.
    """
    legacy_dir = _legacy_tree(tmp_path, monkeypatch)
    destination = tmp_path / ".logs" / "scarecrow.log"
    destination.parent.mkdir(parents=True)

    scarecrow_main._migrate_legacy_debug_log(destination)

    assert (legacy_dir / "debug.log").exists(), "the migration must not delete"
    err = capsys.readouterr().err
    assert str(legacy_dir) in err
    assert "left in place" in err


def test_the_notice_counts_only_the_files_it_actually_copied(
    tmp_path, monkeypatch, capsys
):
    """The count names files copied, not files found -- and gates the notice.

    Two rotations are already at the destination and only the live log is
    missing, so the loop runs three times and copies once. A count taken from
    the glob rather than from the copies would say 3, and the user would go
    looking for two files that were never written on this launch.

    This shape also reaches the `if copied:` guard through the per-file
    `continue`, which the `log_path.exists()` early return does not: a
    quietness test written against that return would pass with the guard
    deleted, asserting silence from a branch that was never going to speak.
    """
    _legacy_tree(tmp_path, monkeypatch)
    destination = tmp_path / ".logs" / "scarecrow.log"
    destination.parent.mkdir(parents=True)
    for suffix in (".1", ".2"):
        (destination.parent / f"scarecrow.log{suffix}").write_text("already here\n")

    scarecrow_main._migrate_legacy_debug_log(destination)

    # debug.log itself is still absent from the destination, so it does copy --
    # guard against the scenario silently becoming a no-op at the loop level.
    assert destination.exists()
    assert "copied 1 old log file" in capsys.readouterr().err

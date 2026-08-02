"""Entry point for `python -m scarecrow` and the `scarecrow` console script."""

from __future__ import annotations

import contextlib
import logging
import logging.handlers
import os
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

from scarecrow.runtime import configure_runtime_environment
from scarecrow.segments import _count_segments, _max_ondisk_segment
from scarecrow.session import resolve_audio_path

configure_runtime_environment()

# ``_max_ondisk_segment``/``_count_segments`` now live in the stdlib-only leaf
# ``scarecrow.segments`` (was: local copies here). Re-exported to preserve the
# module attributes external callers use (e.g. ``scripts/resummarize.py`` and
# tests import ``scarecrow.__main__._count_segments``). ``__all__`` keeps
# ``_max_ondisk_segment`` — used only transitively by the leaf — from being
# stripped as an unused import by ruff ``--fix``/vulture.
__all__ = ["_count_segments", "_max_ondisk_segment"]


# ---------------------------------------------------------------------------
# Subcommands — dispatched before any TUI/model setup
# ---------------------------------------------------------------------------


def _resolve_session_dir(args: list[str]) -> Path:
    """Resolve a session directory from args: explicit path or --latest."""
    from scarecrow import config

    if "--latest" in args:
        args.remove("--latest")
        recordings = config.DEFAULT_RECORDINGS_DIR
        if not recordings.is_dir():
            print(f"  Recordings directory not found: {recordings}", file=sys.stderr)
            sys.exit(1)
        # Find most recent session by modification time
        sessions = sorted(
            (d for d in recordings.iterdir() if d.is_dir()),
            key=lambda d: d.stat().st_mtime,
            reverse=True,
        )
        if not sessions:
            print(f"  No sessions found in {recordings}", file=sys.stderr)
            sys.exit(1)
        return sessions[0]

    # Remaining args after flags are stripped should be [session-dir]
    dirs = [a for a in args if not a.startswith("-")]
    if len(dirs) != 1:
        print(
            "Usage: scarecrow reprocess <session-dir> | --latest "
            "[--no-diarize] [--model X] [--backend X]",
            file=sys.stderr,
        )
        sys.exit(1)
    path = Path(dirs[0]).resolve()
    if not path.is_dir():
        print(f"  Not a directory: {path}", file=sys.stderr)
        sys.exit(1)
    return path


def _detect_sys_audio(session_dir: Path, n_segments: int) -> bool:
    """Check whether the session has system audio files."""
    return any(
        resolve_audio_path(session_dir, "sys", seg) is not None
        for seg in range(1, n_segments + 1)
    )


def _print_progress(msg: str) -> None:
    print(f"  {msg}", flush=True)


def _output_name_for_model(model: str | None) -> str:
    """Compute the summary filename for a given ``--model`` override.

    Shared by every reprocess-flow call site (summarize, targeted-edit
    regenerate, render) so a session's summary is always written to and read
    from the SAME filename — a model override produces ``summary_<model>.md``
    instead of silently defaulting to ``summary.md`` at some call sites while
    another site used the model-derived name (the split-brain bug this
    helper exists to prevent).
    """
    return f"summary_{model}.md" if model else "summary.md"


def _summarize_existing_session(
    session_dir: Path,
    *,
    n_segments: int,
    backend: str | None,
    model: str | None,
):
    """Generate a summary for an existing session directory."""
    from scarecrow.config import OBSIDIAN_VAULT_DIR
    from scarecrow.summarizer import summarize_session, summarize_session_segments

    output_name = _output_name_for_model(model)
    if n_segments > 1:
        return summarize_session_segments(
            session_dir,
            n_segments,
            obsidian_dir=OBSIDIAN_VAULT_DIR,
            model=model,
            output_name=output_name,
            backend=backend,
            progress_callback=_print_progress,
        )
    return summarize_session(
        session_dir,
        obsidian_dir=OBSIDIAN_VAULT_DIR,
        model=model,
        output_name=output_name,
        backend=backend,
        progress_callback=_print_progress,
    )


def _review_reprocessed_summary(
    session_dir: Path,
    *,
    n_segments: int,
    backend: str | None,
    model: str | None,
    initial_result: Path | None,
) -> Path | None:
    """Loop summary/task review for `reprocess` until accepted or quit.

    Delegates the actual review pass(es) + render to
    ``scarecrow.pipeline.run_summary_task_review``, supplying the
    interactive "Happy with the reviewed summary/tasks? [Y/e/q]" hook that
    resolves fork (a) documented in ``scarecrow/pipeline.py``: reprocess
    loops the review pass until accepted/quit, where the live path
    (``app.post_exit_cleanup``) runs it exactly once.
    """
    from scarecrow.config import OBSIDIAN_VAULT_DIR
    from scarecrow.pipeline import run_summary_task_review

    result = initial_result
    if result is None:
        return None

    def _regenerate(rounds: list[str] | None = None) -> Path | None:
        print(flush=True)
        print("  Applying targeted edits…", flush=True)
        from scarecrow.summarizer import apply_targeted_edits

        return apply_targeted_edits(
            session_dir,
            rounds or [],
            obsidian_dir=OBSIDIAN_VAULT_DIR,
            output_name=_output_name_for_model(model),
            backend=backend,
            progress_callback=_print_progress,
        )

    def _keep_reviewing() -> bool:
        answer = (
            input(
                "  Happy with the reviewed summary/tasks? "
                "[Y=done / e=review again / q=quit] "
            )
            .strip()
            .lower()
        )
        if answer in {"", "y", "yes", "q", "quit"}:
            return False
        if answer in {"e", "edit", "review", "again", "n", "no"}:
            return True
        # Invalid input falls through to another full review pass — matches
        # the old while-loop's fallthrough (no `continue`, just re-enters
        # the top of the loop body) rather than just re-asking the question.
        print("  Invalid choice. Use Enter/y, e, or q.", flush=True)
        return True

    # Mirror app.py's post-task-review pipeline: always re-render HTML + PDF
    # from disk so the reprocess flow's artifacts stay in sync with the final
    # summary.md.  Re-sync Obsidian only when the user actually changed the
    # summary body or the task list — otherwise the initial summarization's
    # Obsidian sync is already current. (Handled inside
    # run_summary_task_review, shared with the live path.)
    result, _any_manual_edit, _any_tasks_rewritten = run_summary_task_review(
        session_dir,
        result,
        regenerate_fn=_regenerate,
        obsidian_dir=OBSIDIAN_VAULT_DIR,
        progress_callback=_print_progress,
        should_continue_review=_keep_reviewing,
    )
    return result


def _cmd_reprocess(args: list[str]) -> None:
    """Re-run diarization and/or summarization on an existing session."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    no_diarize = "--no-diarize" in args
    if no_diarize:
        args.remove("--no-diarize")

    model = None
    if "--model" in args:
        idx = args.index("--model")
        if idx + 1 >= len(args):
            print("--model requires a value", file=sys.stderr)
            sys.exit(1)
        model = args[idx + 1]
        del args[idx : idx + 2]

    backend = None
    if "--backend" in args:
        idx = args.index("--backend")
        if idx + 1 >= len(args):
            print("--backend requires a value", file=sys.stderr)
            sys.exit(1)
        backend = args[idx + 1]
        del args[idx : idx + 2]

    session_dir = _resolve_session_dir(args)
    transcript = session_dir / "transcript.jsonl"
    if not transcript.exists():
        print(f"  No transcript.jsonl in {session_dir}", file=sys.stderr)
        sys.exit(1)

    n_segments = _count_segments(transcript)
    print(flush=True)
    print(f"  Reprocessing: {session_dir.name}", flush=True)
    print(f"  Segments: {n_segments}", flush=True)
    print(flush=True)

    t0 = time.monotonic()

    def _diarize() -> tuple[bool, list[dict], float]:
        from scarecrow.diarizer import diarize_session
        from scarecrow.diarizer import read_events as _diar_read_events

        events = _diar_read_events(transcript)
        sys_audio = _detect_sys_audio(session_dir, n_segments)

        diar_t0 = time.monotonic()
        diar_ran = diarize_session(
            session_dir,
            n_segments,
            events,
            sys_audio_enabled=sys_audio,
            progress_callback=_print_progress,
        )
        diar_elapsed = time.monotonic() - diar_t0
        print(flush=True)
        return diar_ran, events, diar_elapsed

    def _summarize() -> Path | None:
        return _summarize_existing_session(
            session_dir,
            n_segments=n_segments,
            backend=backend,
            model=model,
        )

    def _review(result: Path) -> Path | None:
        return _review_reprocessed_summary(
            session_dir,
            n_segments=n_segments,
            backend=backend,
            model=model,
            initial_result=result,
        )

    from scarecrow.pipeline import run_post_session_pipeline

    post_result = run_post_session_pipeline(
        session_dir,
        progress_callback=_print_progress,
        diarize_fn=_diarize if not no_diarize else None,
        summarize_fn=_summarize,
        review_fn=_review if sys.stdin.isatty() else None,
    )

    total = time.monotonic() - t0
    print(flush=True)
    if not no_diarize:
        print(f"  Diarization: {post_result.diar_elapsed:.1f}s", flush=True)
    if post_result.summary_path:
        print(f"  Summary: {post_result.summary_path}", flush=True)
    else:
        print("  Summarization failed. Check summary.md for details.", file=sys.stderr)
    print(f"  Total: {total:.1f}s", flush=True)


def _cmd_speakers(args: list[str]) -> None:
    """Speakers library management (precompute / label / list / show / prune)."""
    from scarecrow.speaker_bootstrap import cli_speakers

    sys.exit(cli_speakers(args))


_SUBCOMMANDS = {
    "reprocess": _cmd_reprocess,
    "speakers": _cmd_speakers,
}


def _wait_for_enter_or_timeout(timeout: int = 30) -> None:
    """Wait for Enter key or timeout, whichever comes first."""
    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    old_settings = None
    try:
        old_settings = termios.tcgetattr(fd)
        tty.setcbreak(fd)
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
        if ready:
            sys.stdin.read(1)
    except (termios.error, OSError, ValueError):
        time.sleep(timeout)
    finally:
        if old_settings is not None:
            with contextlib.suppress(termios.error, OSError, ValueError):
                termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


_HELP = """\
usage: scarecrow [subcommand] [options]

Live captions TUI — launch with no arguments to start recording.

subcommands:
  reprocess <dir> | --latest   Re-run diarization and/or summarization
  speakers precompute ...       Precompute diarization + embeddings sidecars

recording options:
  --no-sys-audio               Disable system audio capture
  --mic-only                   Start with system audio muted
  --sys-only                   Start with microphone muted
  --no-aec                     Disable signal-level echo cancellation
  --debug                      Raise debug.log level to DEBUG (default: WARNING)

reprocess options:
  --latest                     Use most recent session in ~/recordings
  --no-diarize                 Skip diarization, summarize only
  --model <name>               Summarizer model (e.g. gemma4)
  --backend <gguf|mlx>         Summarizer backend

examples:
  scarecrow                    Launch TUI with mic + system audio
  scarecrow reprocess --latest Re-diarize + re-summarize latest session
  scarecrow --help             Show this help
"""


def main() -> None:
    # Help flag
    if len(sys.argv) > 1 and sys.argv[1] in ("--help", "-h"):
        print(_HELP)
        return

    # Dispatch subcommands before any TUI/model setup
    if len(sys.argv) > 1 and sys.argv[1] in _SUBCOMMANDS:
        _SUBCOMMANDS[sys.argv[1]](sys.argv[2:])
        return

    # --debug raises the file-log level to DEBUG; default is WARNING so
    # routine runs don't accumulate verbose per-utterance chatter.
    debug_mode = "--debug" in sys.argv
    if debug_mode:
        sys.argv.remove("--debug")

    log_path = Path.home() / ".cache" / "scarecrow" / "debug.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    file_handler = logging.handlers.RotatingFileHandler(
        str(log_path), maxBytes=1_048_576, backupCount=2
    )
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")
    )
    logging.basicConfig(
        level=logging.DEBUG if debug_mode else logging.WARNING,
        handlers=[file_handler],
        # force=True: reconfigure the root logger every call rather than
        # no-op when handlers are already present. main() should be the
        # single source of truth for the root logger's level/handlers on
        # every invocation (also makes --debug deterministic under a test
        # suite that calls main() more than once per process).
        force=True,
    )
    # chmod after the handler opens the file — restricts a log that can
    # capture stack traces / paths, even with content scrubbed elsewhere.
    with contextlib.suppress(OSError):
        os.chmod(log_path, 0o600)

    # System audio capture is on by default; --no-sys-audio disables it
    if "--no-sys-audio" in sys.argv:
        sys_audio = False
        sys.argv.remove("--no-sys-audio")
    else:
        sys_audio = True
    # Remove legacy flag if present
    if "--sys-audio" in sys.argv:
        sys.argv.remove("--sys-audio")

    # Signal-level AEC is off by default (SCARECROW_AEC); --no-aec is the
    # permanent escape hatch, forcing it off regardless of the env var even
    # after the default eventually flips on (Phase 4 owner gate).
    if "--no-aec" in sys.argv:
        sys.argv.remove("--no-aec")
        os.environ["SCARECROW_AEC"] = "false"

    # Launch with one source muted
    mic_muted = False
    sys_muted = False
    if "--mic-only" in sys.argv:
        sys.argv.remove("--mic-only")
        sys_muted = True
    if "--sys-only" in sys.argv:
        sys.argv.remove("--sys-only")
        mic_muted = True

    # Create the system audio tap BEFORE importing anything that touches
    # sounddevice.  PortAudio snapshots the device list at first init and
    # never rescans, so the tap aggregate must exist before that happens.
    #
    # sys_audio_requested + sys_audio_degraded (P2·2.3 / plan item 9): the
    # create_system_tap()/revalidate_tap_index() failure branches below
    # (including a _find_sounddevice_index() PortAudio-reinit failure) only
    # ever log.warning() to the file-only debug.log — nothing prior surfaced
    # this to the user.  These two flags let the startup banner below print
    # an explicit "unavailable" line ONLY when sys audio was actually
    # attempted-and-failed, not when the user opted out via --no-sys-audio.
    tap_handle = None
    sys_audio_requested = sys_audio
    sys_audio_degraded = False
    if sys_audio:
        from scarecrow.audio_tap import create_system_tap

        tap_handle = create_system_tap()
        if tap_handle is None:
            sys_audio = False  # degrade to mic-only
            sys_audio_degraded = True

    from scarecrow import config

    # Signal-level AEC's mic+tap aggregate must ALSO be created here, before
    # any sounddevice stream opens — same rationale as the system tap above.
    # Built later (inside ScarecrowApp._start_recording, which by then has
    # already opened the raw-mic and system-tap streams), its own PortAudio
    # index resolution can force a device re-init that silently kills those
    # already-open streams with no error surfaced anywhere (2026-07-22
    # sys-audio-silence postmortem: debug.log showed "Device '...' not in
    # PortAudio cache, forcing re-init" from THIS aggregate's construction,
    # immediately followed by system audio going permanently silent for the
    # rest of the session). Building it here, before either of those streams
    # exists, means any re-init this triggers has nothing live to kill.
    mic_tap_attempted = config.config.AEC_ENABLED
    mic_tap_handle = None
    # mic_tap_degraded (P2·2.3 / plan item 9): mirrors sys_audio_degraded
    # above for create_mic_tap_aggregate()'s own _find_sounddevice_index()
    # call. A None here is not fatal to AEC (EchoCancelledCapture.start()
    # retries the aggregate build mid-session — see aec_capture.py) but it
    # does mean the mid-session retry inherits the exact PortAudio-reinit
    # hazard this pre-build exists to avoid (see comment below), so it is
    # still worth an explicit startup warning.
    mic_tap_degraded = False
    if mic_tap_attempted:
        from scarecrow.audio_tap import create_mic_tap_aggregate

        mic_tap_handle = create_mic_tap_aggregate()
        if mic_tap_handle is None:
            mic_tap_degraded = True

    # Creating the mic+tap aggregate above may have forced its own PortAudio
    # re-init (fresh UUID, essentially never already cached — see the
    # comment above). That re-init rebuilds PortAudio's device list from
    # scratch, which can silently renumber tap_handle's already-resolved
    # device_index too (confirmed via headless repro 2026-07-22: a system
    # tap resolved at index 7 ended up with index 7 reassigned to the NEW
    # mic+tap device, with the tap itself silently relocated to index 8 —
    # opening tap_handle.device_index unchanged would have recorded the
    # WRONG device with no error surfaced). Revalidate rather than trust it.
    if tap_handle is not None and mic_tap_attempted:
        from scarecrow.audio_tap import revalidate_tap_index

        tap_handle = revalidate_tap_index(tap_handle)
        if tap_handle is None:
            sys_audio = False  # degrade to mic-only; tap vanished post-reinit
            sys_audio_degraded = True

    from scarecrow.app import ScarecrowApp
    from scarecrow.speaker_library import SpeakerLibrary
    from scarecrow.transcriber import Transcriber

    print(flush=True)
    print("  Scarecrow", flush=True)
    print("  " + "─" * 40, flush=True)

    print("  Backend:      parakeet-mlx (Apple Silicon GPU)", flush=True)
    print(f"  Model:        {config.PARAKEET_MODEL}", flush=True)
    print("  Chunking:     VAD (drains at speech pauses)", flush=True)

    recordings_dir = config.DEFAULT_RECORDINGS_DIR.resolve()
    # Idempotent startup hygiene: restrict the recordings root + the speaker
    # library file if they already exist from a prior run (e.g. one created
    # before this permissions hardening landed). Touches ONLY these two
    # paths — no walk over historical per-session directories.
    if recordings_dir.is_dir():
        with contextlib.suppress(OSError):
            os.chmod(recordings_dir, 0o700)
    library_path = SpeakerLibrary.default_path(recordings_dir)
    if library_path.exists():
        with contextlib.suppress(OSError):
            os.chmod(library_path, 0o600)

    # Compute the session's directory basename ONCE here and thread it into
    # ScarecrowApp (→ Session) below, so the path advertised on the next line
    # is the exact directory that gets created — not a separate datetime.now()
    # that races this one across a second boundary.
    session_dir_name = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    print(f"  Recordings:   {recordings_dir}/", flush=True)
    print(f"  This session: {recordings_dir}/{session_dir_name}/", flush=True)
    print(flush=True)

    print("  Preparing…", flush=True)
    t0 = time.monotonic()

    transcriber = Transcriber()
    try:
        transcriber.prepare()
    except Exception as exc:
        print(f"Failed to prepare batch transcriber: {exc}", file=sys.stderr)
        sys.exit(1)

    print("  Loading Parakeet model…", flush=True)
    try:
        transcriber.preload_batch_model()
    except Exception as exc:
        print(f"  Failed to load Parakeet model: {exc}", file=sys.stderr)
        sys.exit(1)

    if sys_audio:
        print("  System audio: Process Tap (macOS 14.2+)", flush=True)
    elif sys_audio_requested and sys_audio_degraded:
        # Same precedent as the "Summarization failed" warning above (both
        # print a non-fatal degraded-capability message to stderr and keep
        # going): sys audio was requested but create_system_tap()/
        # revalidate_tap_index() couldn't hand back a usable device index —
        # see debug.log for the specific cause. Falling back to mic-only.
        print(
            "  System audio: unavailable — falling back to mic-only (see debug.log)",
            file=sys.stderr,
        )
    if mic_tap_degraded:
        print(
            "  Signal-level AEC: mic+tap pre-build unavailable — will retry "
            "mid-session (see debug.log)",
            file=sys.stderr,
        )

    t1 = time.monotonic()
    print(f"  Ready ({t1 - t0:.1f}s)", flush=True)
    print("  Starting TUI…", flush=True)
    print(flush=True)

    app = ScarecrowApp(
        transcriber=transcriber,
        sys_audio=sys_audio,
        mic_muted=mic_muted,
        sys_muted=sys_muted,
        tap_handle=tap_handle,
        mic_tap_handle=mic_tap_handle,
        session_dir_name=session_dir_name,
        debug=debug_mode,
    )

    # SIGTERM/SIGHUP (a plain `kill`, or a terminal window closing) have no
    # handler by default, so Python kills the process immediately -- the
    # `finally` block below (which flushes audio, finalizes the session, and
    # closes the WAV files) never runs, and if the parent shell already
    # exited the process just gets silently re-parented to launchd instead
    # of dying at all, left recording indefinitely. Ctrl+C (SIGINT) already
    # works correctly because Python's *default* SIGINT handler raises
    # KeyboardInterrupt, which unwinds out of `app.run()`'s asyncio loop into
    # the `except`/`finally` below -- mirror that exact behavior for
    # SIGTERM/SIGHUP instead of adding a second, different shutdown path.
    def _raise_keyboard_interrupt(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _raise_keyboard_interrupt)

    try:
        app.run()
    except KeyboardInterrupt:
        pass
    finally:
        if getattr(app, "_discard_mode", False):
            print("\n  Session discarded.", flush=True)
            if app._shutdown_summary:
                print(app._shutdown_summary, flush=True)
        else:
            if getattr(app, "_skip_summary", False):
                print("\n  Shutting down (quick quit)…", flush=True)
            else:
                print("\n  Shutting down…", flush=True)
            try:
                app.cleanup_after_exit()  # Phase 1: flush + finalize
            except Exception:
                logging.getLogger(__name__).exception("Phase 1 cleanup failed")
            try:
                app.post_exit_cleanup()  # Phase 2: compress + maybe summarize
            except Exception:
                logging.getLogger(__name__).exception("Phase 2 cleanup failed")
                print(
                    "  ⚠ Post-processing failed (details in debug.log) — your "
                    "recording and transcript are safe.",
                    flush=True,
                )
            # Re-collect metrics after compression so FLAC sizes are shown
            app._shutdown_summary = app._collect_shutdown_metrics()
            if app._shutdown_summary:
                print(app._shutdown_summary, flush=True)
            if getattr(app, "_summary_path", None):
                print(f"  Summary: {app._summary_path}", flush=True)
            print("  Done.", flush=True)
        print(flush=True)
        print("  Press Enter to close (auto-close in 30s)…", flush=True)
        _wait_for_enter_or_timeout(30)


if __name__ == "__main__":
    main()

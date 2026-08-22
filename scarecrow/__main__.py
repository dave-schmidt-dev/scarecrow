"""Entry point for `python -m scarecrow` and the `scarecrow` console script."""

from __future__ import annotations

import contextlib
import logging
import logging.handlers
import os
import shutil
import signal
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from scarecrow.runtime import configure_runtime_environment
from scarecrow.segments import _count_segments, _max_ondisk_segment
from scarecrow.session import resolve_audio_path, session_is_protected

if TYPE_CHECKING:
    from scarecrow.app import ScarecrowApp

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
        # Reprocess is the recovery path for a session whose phase-2 run was
        # interrupted, so a successful one completes the work the stale
        # ``.active`` marker is still advertising as unfinished. Clearing it
        # here is what stops the next-launch warning from repeating forever
        # after the user has actually recovered the session.
        #
        # Guarded on liveness, and that guard is INV-5 itself, not politeness:
        # nothing stops `scarecrow reprocess <dir>` being pointed at a session
        # the TUI is recording RIGHT NOW (transcript.jsonl exists from the
        # first segment, so the early-exit above won't catch it). The marker
        # is the only thing making session_is_protected() true, and
        # scripts/cleanup.py gates shutil.move() on exactly that — so
        # unlinking a *live* marker would leave a running recorder's directory
        # eligible to be moved out from under it. A live session has nothing
        # to recover anyway; leave its marker alone.
        #
        # The recordings root is passed explicitly because this is the one
        # call site where ``session_dir.parent`` is not it: reprocess takes an
        # arbitrary path, and a session copied out of the recordings root has
        # a parent with no ``.device_id``. Defaulting there would read this
        # Mac's own marker as another device's, protect it, and reinstate
        # exactly the forever-repeating warning this block exists to end.
        from scarecrow import config as _cfg

        if session_is_protected(session_dir, _cfg.DEFAULT_RECORDINGS_DIR):
            print(
                f"  {session_dir.name} is still being recorded or owned by "
                f"another device — leaving its active marker in place",
                file=sys.stderr,
            )
        else:
            with contextlib.suppress(OSError):
                (session_dir / ".active").unlink(missing_ok=True)
    else:
        print("  Summarization failed. Check summary.md for details.", file=sys.stderr)
    print(f"  Total: {total:.1f}s", flush=True)


def _cmd_speakers(args: list[str]) -> None:
    """Speakers library management (precompute / label / list / show / prune)."""
    from scarecrow.speaker_bootstrap import cli_speakers

    sys.exit(cli_speakers(args))


def _cmd_inspect(args: list[str]) -> None:
    """Report what receiver-side inspection finds in a transferred session.

    Read-only, and the only consumer of ``inspect_session()`` that does not
    presuppose a transfer path. It takes a directory a human names on argv,
    which is the input the reader already documents: R7/§P7 put a transferred
    session in a *staging* area outside the recordings root, so "some
    directory, stated" is the shape, not a special case.

    Exit status is a tri-state so this is usable from a script: 0 ingestible,
    1 something blocks it, 2 the command could not look.
    """
    from scarecrow import config
    from scarecrow.ingest import SEVERITY_ERROR, inspect_session

    paths = [a for a in args if not a.startswith("-")]
    if len(paths) != 1 or len(paths) != len(args):
        print("Usage: scarecrow inspect <session-dir>", file=sys.stderr)
        sys.exit(2)

    session_dir = Path(paths[0]).expanduser()
    if not session_dir.is_dir():
        # Checked here and not left to the reader. `inspect_session` answers a
        # missing directory with `no_transcript`, which is correct for the
        # library -- it reports in findings and never raises -- but that
        # finding's text says the recording failed before it began. Printed
        # for a mistyped path it would tell the user a recording they never
        # named had failed: the reader manufacturing a claim about a session
        # out of an input it could not resolve. Two different questions, and
        # only this one can distinguish them.
        print(f"  Not a directory: {session_dir}", file=sys.stderr)
        sys.exit(2)

    # From config, never from `session_dir.parent`. The parameter is required
    # precisely so a caller states the device instead of inferring it from
    # where a directory sits, and a staged session does not sit in its home
    # directory -- inferring here would resolve this Mac's identity from the
    # staging area and report every `.active` marker as foreign.
    report = inspect_session(
        session_dir.resolve(), recordings_dir=config.DEFAULT_RECORDINGS_DIR
    )

    print()
    print(f"  Directory:  {report.session_dir}")
    if report.session_id:
        print(f"  Session:    {report.session_id}")
    if report.producer_kind or report.device_id:
        producer = report.producer_kind or "unknown"
        if report.device_id:
            producer = f"{producer} ({report.device_id})"
        print(f"  Producer:   {producer}")
    if report.started_at:
        print(f"  Started:    {report.started_at}")
    if report.sources:
        how = "defaulted" if report.sources_defaulted else "declared"
        print(f"  Sources:    {', '.join(report.sources)}  ({how})")
    if report.terminal_kind:
        print(f"  Terminal:   {report.terminal_kind}")

    if report.measured_bytes:
        print("  Audio:")
        for name, size in sorted(report.measured_bytes.items()):
            flag = "  (incomplete)" if name in report.incomplete_files else ""
            print(f"    {name}  {size:,} bytes{flag}")

    if report.unreadable_files:
        # Printed separately from the findings because it is the *sender's*
        # damage, and a reader scanning findings alone would not learn which
        # file the reason belongs to.
        print("  Unreadable at sender:")
        for name, reason in sorted(report.unreadable_files.items()):
            print(f"    {name}  ({reason})")

    if report.findings:
        print("  Findings:")
        for f in report.findings:
            label = "ERROR  " if f.severity == SEVERITY_ERROR else "WARNING"
            print(f"    {label}  {f.code}: {f.detail}")

    print()
    print(f"  Verdict:    {'ingestible' if report.eligible else 'NOT ingestible'}")
    print()
    sys.exit(0 if report.eligible else 1)


_SUBCOMMANDS = {
    "inspect": _cmd_inspect,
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
  inspect <session-dir>        Report what a transferred session contains
  reprocess <dir> | --latest   Re-run diarization and/or summarization
  speakers precompute ...       Precompute diarization + embeddings sidecars

recording options:
  --no-sys-audio               Disable system audio capture
  --mic-only                   Start with system audio muted
  --sys-only                   Start with microphone muted
  --debug                      Raise debug.log level to DEBUG (default: WARNING)

reprocess options:
  --latest                     Use most recent session in ~/recordings
  --no-diarize                 Skip diarization, summarize only
  --model <name>               Summarizer model (e.g. gemma4)
  --backend <gguf|mlx>         Summarizer backend

examples:
  scarecrow                    Launch TUI with mic + system audio
  scarecrow reprocess --latest Re-diarize + re-summarize latest session
  scarecrow inspect ~/staged/2026-08-21_15-04-05
                               Inspect a transferred session (0 ok, 1 blocked,
                               2 could not look)
  scarecrow --help             Show this help
"""


def run_console_teardown(app: ScarecrowApp) -> None:
    """Print the post-TUI shutdown output, running both cleanup phases.

    Lifted out of ``main()``'s ``finally`` block so the order it implements is
    reachable by a test. Metrics are collected *twice* on a normal quit, and
    the second collect -- after both phases -- is the summary the user
    actually reads: phase 2 compresses the WAV away and ``resolve_audio_path``
    then prefers the FLAC, so the earlier collect names files that no longer
    exist by print time. Reordering these steps, or dropping the re-collect,
    changes what the user sees and nothing else would catch it.

    The two phases are guarded separately on purpose. A phase 1 failure must
    not skip phase 2, since phase 1 is the flush and phase 2 is what releases
    the ``.active`` marker (INV-5); swallowing either into one ``try`` would
    leave a session marked live after a crash in the other.

    ``main()`` keeps the "Press Enter to close" wait -- only the branch lives
    here, so a test never has to stand in for the terminal.
    """
    if getattr(app, "_discard_mode", False):
        print("\n  Session discarded.", flush=True)
        if app._shutdown_summary:
            print(app._shutdown_summary, flush=True)
        return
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


LEGACY_LOG_PATH = Path.home() / ".cache" / "scarecrow" / "debug.log"


def _resolve_log_path() -> Path:
    """The project-local log file, per the self-containment convention.

    Resolved from this package's own location rather than from ``Path.cwd()``:
    scarecrow is launched from arbitrary directories and a cwd-relative path
    would scatter a `.logs/` wherever the user happened to be standing, which
    is the same class of mess as the `~/.cache` path this replaces.

    Package-relative also keeps it patchable in one place -- tests point this
    function at a tmp_path instead of monkeypatching ``Path.home``, which no
    longer isolates anything now that the log is not under HOME.
    """
    return Path(__file__).resolve().parent.parent / ".logs" / "scarecrow.log"


def _migrate_legacy_debug_log(log_path: Path) -> None:
    """Copy ``~/.cache/scarecrow/debug.log*`` to *log_path* once, then stop.

    Copy rather than start fresh: the old log is the only record of past runs,
    and several analysis scripts key on its contents. Guarded on the
    destination not existing, so this is a one-time migration and not a cost
    paid on every launch.

    Deliberately best-effort. A failure to relocate an old log must not stop
    scarecrow from starting -- and must not be silent either, so it goes to
    stderr rather than the logger, which is not configured yet at this point.

    Copies and leaves the originals in place. Deleting them would be the only
    way to actually finish the self-containment this move is for, but it is an
    unprompted delete of the user's only record of past runs, on a path this
    function infers rather than is told. So it says what it left behind and
    where, which is the part that would otherwise be a silent decision: without
    the notice the old tree just quietly stays scattered and nothing ever says
    so.
    """
    if log_path.exists() or not LEGACY_LOG_PATH.exists():
        return
    copied = 0
    try:
        for legacy in sorted(LEGACY_LOG_PATH.parent.glob("debug.log*")):
            # debug.log -> scarecrow.log, debug.log.1 -> scarecrow.log.1
            suffix = legacy.name[len("debug.log") :]
            destination = log_path.with_name(log_path.name + suffix)
            if destination.exists():
                continue
            shutil.copy2(legacy, destination)
            copied += 1
            with contextlib.suppress(OSError):
                os.chmod(destination, 0o600)
    except OSError as exc:  # pragma: no cover - depends on the real filesystem
        print(
            f"warning: could not migrate the legacy log at {LEGACY_LOG_PATH}: {exc}",
            file=sys.stderr,
        )
        return
    if copied:
        print(
            f"note: copied {copied} old log file(s) from {LEGACY_LOG_PATH.parent} "
            f"into {log_path.parent}. The originals were left in place; remove "
            f"that directory yourself when you no longer want the duplicate.",
            file=sys.stderr,
        )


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

    log_path = _resolve_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _migrate_legacy_debug_log(log_path)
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

    # Launch with one source muted
    mic_muted = False
    sys_muted = False
    if "--mic-only" in sys.argv:
        sys.argv.remove("--mic-only")
        sys_muted = True
    if "--sys-only" in sys.argv:
        sys.argv.remove("--sys-only")
        mic_muted = True

    from scarecrow import config

    # Build the single mic+tap aggregate before any sounddevice stream opens.
    # Its discovery may reinitialize PortAudio, so absorbing that work before
    # recording starts prevents it from killing a live stream. The same
    # aggregate backs both AEC and the archived system-audio writer.
    sys_audio_requested = sys_audio
    sys_audio_degraded = False

    # Signal-level AEC consumes this same pre-created handle. If creation
    # fails, system audio is unavailable for this session; there is no second
    # capture path to fall back to.
    mic_tap_handle = None
    # A None handle is not fatal to raw-mic recording: AEC can retry its own
    # aggregate start later, but the requested system-audio archive remains
    # unavailable until a shared aggregate exists.
    mic_tap_degraded = False
    from scarecrow.audio_tap import create_mic_tap_aggregate

    mic_tap_handle = create_mic_tap_aggregate()
    if mic_tap_handle is None:
        mic_tap_degraded = True
        if sys_audio_requested:
            sys_audio_degraded = True
            sys_audio = False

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
        print("  System audio: mic+tap aggregate", flush=True)
    elif sys_audio_requested and sys_audio_degraded:
        # Same precedent as the "Summarization failed" warning above (both
        # print a non-fatal degraded-capability message to stderr and keep
        # going): sys audio was requested but the mic+tap aggregate could not
        # be prepared — see debug.log for the specific cause. Falling back to
        # mic-only.
        print(
            "  System audio: unavailable — falling back to mic-only (see debug.log)",
            file=sys.stderr,
        )
    if mic_tap_degraded:
        print(
            "  Signal-level AEC: mic+tap pre-build unavailable — will retry "
            "when recording starts (see debug.log)",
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
        run_console_teardown(app)
        print(flush=True)
        print("  Press Enter to close (auto-close in 30s)…", flush=True)
        _wait_for_enter_or_timeout(30)


if __name__ == "__main__":
    main()

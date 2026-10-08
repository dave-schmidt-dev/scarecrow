"""Entry point for `python -m scarecrow` and the `scarecrow` console script."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import sys
import time
from pathlib import Path

from scarecrow.runtime import configure_runtime_environment
from scarecrow.segments import _count_segments, _max_ondisk_segment

configure_runtime_environment()

# ``_max_ondisk_segment``/``_count_segments`` now live in the stdlib-only leaf
# ``scarecrow.segments`` (was: local copies here). Re-exported to preserve the
# module attributes external callers use (e.g. ``scripts/resummarize.py`` and
# tests import ``scarecrow.__main__._count_segments``). ``__all__`` keeps
# ``_max_ondisk_segment`` — used only transitively by the leaf — from being
# stripped as an unused import by ruff ``--fix``/vulture.
__all__ = ["_count_segments", "_max_ondisk_segment"]


def _project_root() -> Path:
    """Repository root (parent of the ``scarecrow`` package)."""
    return Path(__file__).resolve().parent.parent


def _debug_log_path() -> Path:
    """Project-local runtime debug log (``<repo>/.logs/scarecrow.log``)."""
    return _project_root() / ".logs" / "scarecrow.log"


def _legacy_debug_log_path() -> Path:
    """Pre-migration location; left in place after a copy."""
    return Path.home() / ".cache" / "scarecrow" / "debug.log"


def _prepare_debug_log() -> Path:
    """Return the project-local log path, copying the legacy rotation once.

    New runs write to ``<repo>/.logs/scarecrow.log``. If that file does not
    exist yet and ``~/.cache/scarecrow/debug.log`` does, the legacy file is
    and its rotations are copied into place. Sources are left unchanged — not
    deleted or renamed — and the one-time notice says so explicitly.
    """
    log_path = _debug_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(log_path.parent, 0o700)
    if log_path.exists():
        return log_path
    legacy = _legacy_debug_log_path()
    if not legacy.is_file():
        return log_path
    copied = 0
    try:
        for source in sorted(legacy.parent.glob("debug.log*")):
            suffix = source.name[len("debug.log") :]
            destination = log_path.with_name(log_path.name + suffix)
            if destination.exists():
                continue
            shutil.copy2(source, destination)
            copied += 1
            with contextlib.suppress(OSError):
                os.chmod(destination, 0o600)
    except OSError as exc:
        print(
            f"warning: could not copy the legacy log at {legacy}: {exc}",
            file=sys.stderr,
        )
        return log_path
    if copied:
        print(
            f"note: copied {copied} old log file(s) from {legacy.parent} into "
            f"{log_path.parent}. The originals were left in place; remove that "
            "directory yourself when you no longer want the duplicate.",
            file=sys.stderr,
        )
    return log_path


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
    from scarecrow.session import resolve_audio_path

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
            legacy=True,
            progress_callback=_print_progress,
        )
    return summarize_session(
        session_dir,
        obsidian_dir=OBSIDIAN_VAULT_DIR,
        model=model,
        output_name=output_name,
        backend=backend,
        legacy=True,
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
            legacy=True,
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
        legacy=True,
        regenerate_fn=_regenerate,
        obsidian_dir=OBSIDIAN_VAULT_DIR,
        progress_callback=_print_progress,
        should_continue_review=_keep_reviewing,
    )
    return result


def _cmd_reprocess(args: list[str]) -> None:
    """Re-run diarization and/or summarization on an existing session."""
    from scarecrow.session import session_is_live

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
        # is the only thing making session_is_live() true, and
        # scripts/cleanup.py gates shutil.move() on exactly that — so
        # unlinking a *live* marker would leave a running recorder's directory
        # eligible to be moved out from under it. A live session has nothing
        # to recover anyway; leave its marker alone.
        if session_is_live(session_dir):
            print(
                f"  {session_dir.name} is still being recorded — leaving its "
                f"active marker in place",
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


_SUBCOMMANDS = {
    "reprocess": _cmd_reprocess,
    "speakers": _cmd_speakers,
}


_HELP = """\
usage: scarecrow [subcommand] [options]

Maintenance CLI. Use the native macOS app for recording.

subcommands:
  reprocess <dir> | --latest   Re-run diarization and/or summarization
  speakers precompute ...       Precompute diarization + embeddings sidecars

reprocess options:
  --latest                     Use most recent session in ~/recordings
  --no-diarize                 Skip diarization, summarize only
  --model <name>               Summarizer model (e.g. gemma4)
  --backend <gguf|mlx>         Summarizer backend

examples:
  scarecrow reprocess --latest Re-diarize + re-summarize latest session
  scarecrow --help             Show this help
"""


def main() -> None:
    # Help flag
    if len(sys.argv) > 1 and sys.argv[1] in ("--help", "-h"):
        print(_HELP)
        return

    # Dispatch maintenance commands before any recording or model setup
    if len(sys.argv) > 1 and sys.argv[1] in _SUBCOMMANDS:
        _SUBCOMMANDS[sys.argv[1]](sys.argv[2:])
        return

    print(
        "Scarecrow's terminal recorder has retired. Use the native macOS app "
        "for recording; this CLI supports reprocess and speakers maintenance. "
        "Run scarecrow --help for usage.",
        file=sys.stderr,
    )
    raise SystemExit(2)


if __name__ == "__main__":
    main()

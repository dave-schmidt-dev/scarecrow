"""Top-level speakers CLI dispatcher and the precompute command."""

from __future__ import annotations

import logging
import time
from datetime import date
from pathlib import Path

from scarecrow import config as _cfg

from .cmd_labeling import _cmd_calibrate, _cmd_label
from .cmd_library import _cmd_list, _cmd_prune, _cmd_show
from .cmd_rebuild import _cmd_rebuild
from .discovery import discover_sessions, log
from .precompute import PrecomputeOutcome, PrecomputeResult, precompute_session
from .usage import _USAGE


def cli_speakers(argv: list[str]) -> int:
    """Dispatch ``scarecrow speakers <verb>`` subcommands.

    Supported verbs: ``precompute``, ``label``.  Unknown verbs print usage
    and return exit code 2.

    Args:
        argv: Arguments after ``speakers`` (i.e. ``sys.argv[2:]``).

    Returns:
        Process exit code (0 = success, 1 = partial failure, 2 = usage error).
    """
    import sys

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    if not argv or argv[0] in ("--help", "-h"):
        print(_USAGE)
        return 0

    verb = argv[0]
    if verb == "precompute":
        return _cmd_precompute(argv[1:])
    elif verb == "label":
        return _cmd_label(argv[1:])
    elif verb == "calibrate":
        return _cmd_calibrate(argv[1:])
    elif verb == "list":
        return _cmd_list(argv[1:])
    elif verb == "show":
        return _cmd_show(argv[1:])
    elif verb == "prune":
        return _cmd_prune(argv[1:])
    elif verb == "rebuild":
        return _cmd_rebuild(argv[1:])
    else:
        print(f"Unknown speakers verb: {verb!r}", file=sys.stderr)
        print(_USAGE, file=sys.stderr)
        return 2


def _cmd_precompute(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers precompute``."""
    import sys

    # --- Parse flags ---
    force = False
    use_all = False
    since: date | None = None
    recordings_dir = _cfg.DEFAULT_RECORDINGS_DIR
    explicit_dirs: list[Path] = []

    remaining: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--force":
            force = True
        elif arg == "--all":
            use_all = True
        elif arg == "--since":
            i += 1
            if i >= len(argv):
                print("--since requires a date argument (YYYY-MM-DD)", file=sys.stderr)
                return 2
            try:
                since = date.fromisoformat(argv[i])
            except ValueError:
                print(
                    f"Invalid --since date: {argv[i]!r} (expected YYYY-MM-DD)",
                    file=sys.stderr,
                )
                return 2
        elif arg == "--recordings-dir":
            i += 1
            if i >= len(argv):
                print("--recordings-dir requires a path argument", file=sys.stderr)
                return 2
            recordings_dir = Path(argv[i]).expanduser().resolve()
        elif arg.startswith("-"):
            print(f"Unknown option: {arg!r}", file=sys.stderr)
            print(_USAGE, file=sys.stderr)
            return 2
        else:
            remaining.append(arg)
        i += 1

    # Treat positional args as explicit directories
    for d in remaining:
        explicit_dirs.append(Path(d).expanduser().resolve())

    # --- Validate selection ---
    has_selection = use_all or since is not None or explicit_dirs
    if not has_selection:
        print("Specify --all, --since DATE, or one or more DIR paths.", file=sys.stderr)
        print(_USAGE, file=sys.stderr)
        return 2

    # --- Discover sessions ---
    if explicit_dirs:
        sessions = discover_sessions(
            recordings_dir,
            explicit_dirs=explicit_dirs,
        )
    elif since is not None:
        sessions = discover_sessions(recordings_dir, since=since)
    else:
        sessions = discover_sessions(recordings_dir)

    total = len(sessions)
    if total == 0:
        print("No eligible sessions found.")
        return 0

    print(f"Found {total} session(s) to process.")

    # --- Process sessions ---
    n_done = 0
    n_skipped = 0
    n_failed = 0
    failed_names: list[str] = []
    wall_times: list[float] = []

    for idx, session_dir in enumerate(sessions, 1):
        remaining_count = total - idx
        if wall_times and remaining_count > 0:
            mean_time = sum(wall_times) / len(wall_times)
            eta_s = mean_time * remaining_count
            eta_str = f" ETA {eta_s:.0f}s"
        else:
            eta_str = ""

        print(f"[{idx}/{total}] {session_dir.name}{eta_str}", flush=True)

        t0 = time.monotonic()
        try:
            result = precompute_session(
                session_dir,
                force=force,
                progress_callback=lambda msg: print(f"  {msg}", flush=True),
            )
        except Exception:
            log.exception("Unexpected error processing session %s", session_dir)
            result = PrecomputeResult(
                outcome=PrecomputeOutcome.FAILED,
                detail="Unexpected exception (see log).",
            )

        elapsed = time.monotonic() - t0

        if result.outcome == PrecomputeOutcome.DONE:
            n_done += 1
            wall_times.append(elapsed)
            print(f"  done ({elapsed:.1f}s)", flush=True)
        elif result.outcome == PrecomputeOutcome.SKIPPED:
            n_skipped += 1
            print(f"  skipped — {result.detail}", flush=True)
        else:
            n_failed += 1
            failed_names.append(session_dir.name)
            print(f"  FAILED — {result.detail}", flush=True)

    # --- Summary ---
    print()
    print(f"Summary: {n_done}/{total} done, {n_skipped} skipped, {n_failed} failed.")
    if failed_names:
        print("Failed sessions:")
        for name in failed_names:
            print(f"  {name}")

    return 1 if n_failed > 0 else 0

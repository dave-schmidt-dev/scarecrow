"""CLI commands for interactive labeling and post-label calibration."""

from __future__ import annotations

from pathlib import Path

from scarecrow import config as _cfg
from scarecrow.diarizer import (
    _SEG_OVERRIDES_FILENAME,
)
from scarecrow.speaker_library import (
    SpeakerLibrary,
)

from . import calibration
from .discovery import _CURRENT_MODEL, discover_sessions, has_coherent_artifacts, log
from .labeling import label_session
from .usage import _USAGE


def _discover_pending_label_sessions(recordings_dir: Path) -> list[Path]:
    """Return sessions that have coherent sidecars but no provenance sidecar yet.

    A session is "pending label" when:
    - It is an eligible completed session (audio + transcript + session_end).
    - It has coherent diarization + embeddings sidecars (precompute was run).
    - It does NOT have a ``speakers_segments.json`` yet (not yet labeled).

    Args:
        recordings_dir: Root directory to scan.

    Returns:
        Sorted list of eligible session directories.
    """
    candidates = discover_sessions(recordings_dir)
    pending: list[Path] = []
    for sess in candidates:
        if (sess / _SEG_OVERRIDES_FILENAME).exists():
            continue
        if has_coherent_artifacts(sess, _CURRENT_MODEL):
            pending.append(sess)
    return pending


def _cmd_label(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers label``."""
    import sys

    recordings_dir = _cfg.DEFAULT_RECORDINGS_DIR
    use_all_pending = False
    no_play = False
    no_calibrate = False
    explicit_dirs: list[Path] = []

    remaining: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--all-pending":
            use_all_pending = True
        elif arg == "--no-play":
            no_play = True
        elif arg == "--no-calibrate":
            no_calibrate = True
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

    for d in remaining:
        explicit_dirs.append(Path(d).expanduser().resolve())

    has_selection = use_all_pending or explicit_dirs
    if not has_selection:
        print("Specify --all-pending or one or more DIR paths.", file=sys.stderr)
        print(_USAGE, file=sys.stderr)
        return 2

    # Discover sessions
    if use_all_pending:
        sessions = _discover_pending_label_sessions(recordings_dir)
    else:
        # Validate explicit dirs
        sessions = []
        for d in explicit_dirs:
            if not d.is_dir():
                print(f"Not a directory: {d}", file=sys.stderr)
                continue
            sessions.append(d)

    if not sessions:
        print("No sessions to label.")
        return 0

    print(f"Found {len(sessions)} session(s) to label.")

    library_path = SpeakerLibrary.default_path(recordings_dir)
    library = SpeakerLibrary.load(library_path)

    play_fn = None if not no_play else (lambda *_a: None)  # type: ignore[assignment]

    total_admitted = 0
    total_conflicts = 0
    failed_sessions: list[str] = []

    for idx, session_dir in enumerate(sessions, 1):
        print(f"\n[{idx}/{len(sessions)}] {session_dir.name}", flush=True)
        try:
            label_result = label_session(
                session_dir,
                library,
                play_fn=play_fn,
            )
        except Exception:
            log.exception("label_session failed for %s", session_dir)
            failed_sessions.append(session_dir.name)
            continue

        n_admitted = len(label_result.admitted_samples)
        n_conflicts = len(label_result.conflict_warnings)
        n_skipped = len(label_result.skipped_clusters)
        total_admitted += n_admitted
        total_conflicts += n_conflicts
        print(
            f"  admitted={n_admitted} conflicts={n_conflicts} skipped={n_skipped}",
            flush=True,
        )

        if label_result.quit_requested:
            remaining = len(sessions) - idx
            print(
                f"\nQuit requested — stopping batch. {remaining} session(s) "
                f"remain unlabeled (re-run --all-pending to resume).",
                flush=True,
            )
            break

    # Final summary
    print()
    print(
        f"Labeling complete: {len(sessions)} session(s), "
        f"{total_admitted} total admission(s), "
        f"{total_conflicts} conflict(s)."
    )
    if failed_sessions:
        print("Failed sessions:")
        for name in failed_sessions:
            print(f"  {name}")

    # Post-label calibration (D6) — skipped when --no-calibrate is passed.
    if not no_calibrate:
        try:
            calibration.run_calibration(recordings_dir, library)
        except Exception:
            log.exception("Calibration failed after labeling")
            print("  Warning: post-label calibration failed (see log).")

    return 1 if failed_sessions else 0


def _cmd_calibrate(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers calibrate``.

    Loads the speaker library, verifies model match, collects labeled embeddings
    from on-disk sidecars, computes same/diff-speaker distributions, prints a
    calibration report, and (unless ``--dry-run``) updates the library thresholds.

    Returns exit code 1 on model mismatch so that callers can detect the error
    programmatically without writing stale thresholds.
    """
    import sys

    recordings_dir = _cfg.DEFAULT_RECORDINGS_DIR
    dry_run = False

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--dry-run":
            dry_run = True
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
        i += 1

    library_path = SpeakerLibrary.default_path(recordings_dir)
    library = SpeakerLibrary.load(library_path)

    if not library.model_matches():
        print(
            "Error: library embedding model does not match the current model."
            " Rebuild the library before calibrating.",
            file=sys.stderr,
        )
        return 1

    calibration.run_calibration(recordings_dir, library, dry_run=dry_run)
    return 0

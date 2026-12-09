#!/usr/bin/env python3
"""Dry-run and apply debug retention for settled hidden recordings.

Usage:
    uv run python scripts/debug_retention.py --root DIR
    uv run python scripts/debug_retention.py REC...
    uv run python scripts/debug_retention.py --root DIR --apply

Default is a dry run that writes nothing, its log included. Removes only
allowlisted files under ``legacy_derivatives/legacy-*`` and the live
transcript display cache. Never prints file contents. ``--apply`` refuses
while a Scarecrow runtime is listening, rechecks before every recording, and
holds each recording's fence and document lock through removal; keep the app
closed and do not run ``scarecrow reprocess`` or ``speakers`` during an apply.
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import sys
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from scarecrow.config import config  # noqa: E402
from scarecrow.recording_document import (  # noqa: E402
    DocumentCapacityError,
    RecordingDocumentError,
)
from scripts._debug_retention import (  # noqa: E402
    CATEGORY_DISPLAY_CACHE,
    CATEGORY_LEGACY_AUDIO,
    RetentionApplyError,
    RetentionPlan,
    RetentionResult,
    apply_retention,
    plan_retention,
    recording_mutation,
)
from scripts._debug_retention_checks import (  # noqa: E402
    reader_snapshot,
    tree_manifest,
)
from scripts.migrate_session_layout import runtime_is_running  # noqa: E402

logger = logging.getLogger("debug_retention")

EXIT_FAILED = 1
EXIT_REFUSED_RUN = 2
_CATEGORIES = (CATEGORY_LEGACY_AUDIO, CATEGORY_DISPLAY_CACHE)
_KEEP_CLOSED = (
    "Keep the Scarecrow app closed and do not run scarecrow reprocess or "
    "speakers meanwhile."
)


def configure_logging(log_dir: Path) -> None:
    """Log apply runs to a rotating file under ``log_dir``."""
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        log_dir / "debug_retention.log", maxBytes=1_000_000, backupCount=3
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    for old in [h for h in root.handlers if isinstance(h, type(handler))]:
        root.removeHandler(old)
        old.close()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    handler.setLevel(logging.INFO)


def build_parser() -> argparse.ArgumentParser:
    """Return the command-line parser."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "recordings",
        nargs="*",
        type=Path,
        help="recording folders (default: every folder under --root)",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="recordings root (default: configured recordings directory)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=7,
        help="minimum age in days for removable candidates (default: 7)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="unlink planned files (default is a dry run)",
    )
    return parser


def _say(line: str) -> None:
    """Print one result line now (long runs show progress as they go)."""
    print(line, flush=True)


def _default_root() -> Path:
    return Path(config.DEFAULT_RECORDINGS_DIR)


def _targets(args: argparse.Namespace) -> list[Path]:
    """Return absolute recording paths from the arguments."""
    if args.recordings:
        return [Path(os.path.abspath(path)) for path in args.recordings]
    root = Path(os.path.abspath(args.root or _default_root()))
    found: list[Path] = []
    for name in sorted(os.listdir(root)):
        child = root / name
        if name.startswith("."):
            continue
        if child.is_dir() or child.is_symlink():
            found.append(child)
    return found


def _category_totals(
    plan: RetentionPlan,
) -> dict[str, tuple[int, int]]:
    """Return ``category -> (file count, total bytes)`` for planned removals."""
    totals = {category: [0, 0] for category in _CATEGORIES}
    for item in plan.removals:
        bucket = totals.setdefault(item.category, [0, 0])
        bucket[0] += 1
        bucket[1] += item.size
    return {key: (value[0], value[1]) for key, value in totals.items()}


def _print_plan(recording: Path, plan: RetentionPlan) -> None:
    """Print one recording block: refusals, removals, kept, and category totals."""
    name = recording.name
    if plan.refuse_reason is not None:
        _say(f"{name}: refused: {plan.refuse_reason}")
        return
    if not plan.removals and not plan.kept:
        _say(f"{name}: nothing to remove")
        return
    _say(f"{name}:")
    for item in plan.removals:
        _say(f"  remove {item.category} ({item.size} bytes): {item.relative_path}")
    for item in plan.kept:
        _say(f"  keep {item.relative_path}: {item.reason}")
    for category in _CATEGORIES:
        count, nbytes = _category_totals(plan)[category]
        _say(f"  totals {category}: {count} file(s), {nbytes} bytes")


def _manifest_expected(
    before: dict[str, tuple[str, int, int]],
    plan: RetentionPlan,
    result: RetentionResult,
) -> dict[str, tuple[str, int, int]]:
    """Build the post-apply manifest expectation (directory mtimes excepted)."""
    removed_files = {item.relative_path for item in plan.removals}
    kept_dirs = {item.relative_path for item in result.kept_directories}
    removed_dirs = {rel for rel in plan.rmdir_paths if rel not in kept_dirs}
    return {
        key: value
        for key, value in before.items()
        if key not in removed_files and key not in removed_dirs
    }


def _manifest_ok(
    before: dict[str, tuple[str, int, int]],
    after: dict[str, tuple[str, int, int]],
    plan: RetentionPlan,
    result: RetentionResult,
) -> bool:
    """Return True when ``after`` matches the planned removals (dirs excepted)."""
    expected = _manifest_expected(before, plan, result)
    normalized = dict(after)
    for key, (kind, size, mtime) in list(expected.items()):
        if kind == "dir" and key in normalized and normalized[key][0] == "dir":
            normalized[key] = (kind, size, mtime)
    return normalized == expected


def _apply_one(
    recording: Path,
    plan: RetentionPlan,
    *,
    apply: bool,
) -> str | None:
    """Apply one planned recording. Return an error message, or None when fine."""
    if plan.refuse_reason is not None or not apply or not plan.removals:
        return None
    try:
        before_manifest = tree_manifest(recording)
        before_reader = reader_snapshot(recording)
        result = apply_retention(recording, plan)
        after_manifest = tree_manifest(recording)
        after_reader = reader_snapshot(recording)
    except (RetentionApplyError, OSError) as exc:
        logger.error("%s: apply failed: %s", recording.name, exc)
        return f"{recording.name}: apply failed ({exc})"
    if after_reader != before_reader:
        logger.error("%s: reader snapshot changed after apply", recording.name)
        return f"{recording.name}: reader snapshot changed after apply"
    if not _manifest_ok(before_manifest, after_manifest, plan, result):
        logger.error("%s: tree manifest changed beyond the plan", recording.name)
        return f"{recording.name}: tree manifest changed beyond the plan"
    if str(before_reader.get("registry_digest", "")).startswith("error"):
        _say("  note: no readable audio registry; reader check covered the rest")
    logger.info(
        "%s: removed %s",
        recording.name,
        ", ".join(result.removed) if result.removed else "(nothing)",
    )
    _say(f"  removed {len(result.removed)} file(s)")
    for item in result.kept_directories:
        _say(f"  keep {item.relative_path}: {item.reason}")
    return None


def main(
    argv: Sequence[str] | None = None,
    *,
    runtime_running: Callable[[], bool] = runtime_is_running,
    log_dir: Path | None = None,
    now: datetime | None = None,
) -> int:
    """Run retention; ``runtime_running`` and ``now`` are injectable for tests."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error("--days must be at least 1")
    if args.apply:
        if runtime_running():
            _say(
                "refused: the Scarecrow runtime is running (a runtime socket "
                "accepted a connection). " + _KEEP_CLOSED
            )
            return EXIT_REFUSED_RUN
        configure_logging(log_dir or PROJECT_ROOT / ".logs")
        _say(_KEEP_CLOSED)
    elif not logging.getLogger().handlers:
        logging.getLogger().addHandler(logging.NullHandler())
    clock = now if now is not None else datetime.now()
    try:
        targets = _targets(args)
    except FileNotFoundError as exc:
        _say(f"refused: recordings root is missing ({exc.filename})")
        return EXIT_REFUSED_RUN
    except NotADirectoryError as exc:
        _say(f"refused: recordings root is not a directory ({exc.filename})")
        return EXIT_REFUSED_RUN
    mode = "apply" if args.apply else "dry run"
    _say(f"{mode}: {len(targets)} recording(s), days={args.days}")
    overall = {category: [0, 0] for category in _CATEGORIES}
    refused = planned = skipped = 0
    for recording in targets:
        if args.apply:
            try:
                with recording_mutation(recording.parent, recording.name):
                    if runtime_running():
                        _say(
                            "refused: the Scarecrow runtime is running (a runtime "
                            "socket accepted a connection). " + _KEEP_CLOSED
                        )
                        return EXIT_REFUSED_RUN
                    plan = plan_retention(recording, now=clock, days=args.days)
                    _print_plan(recording, plan)
                    refused += plan.refuse_reason is not None
                    planned += bool(plan.removals)
                    if plan.refuse_reason is None:
                        for category, (count, nbytes) in _category_totals(plan).items():
                            overall[category][0] += count
                            overall[category][1] += nbytes
                    error = _apply_one(recording, plan, apply=True)
            except (BlockingIOError, DocumentCapacityError):
                _say(f"{recording.name}: skipped: recording is in use")
                skipped += 1
                continue
            except RecordingDocumentError as exc:
                _say(
                    f"{recording.name}: skipped: recording is in use or "
                    f"quarantined ({exc})"
                )
                skipped += 1
                continue
            except OSError as exc:
                logger.error("%s: apply failed: %s", recording.name, exc)
                _say(f"{recording.name}: apply failed ({exc}); stopping")
                return EXIT_FAILED
        else:
            plan = plan_retention(recording, now=clock, days=args.days)
            _print_plan(recording, plan)
            refused += plan.refuse_reason is not None
            planned += bool(plan.removals)
            if plan.refuse_reason is None:
                for category, (count, nbytes) in _category_totals(plan).items():
                    overall[category][0] += count
                    overall[category][1] += nbytes
            error = None
        if error is not None:
            _say(error + "; stopping")
            return EXIT_FAILED
    for category in _CATEGORIES:
        count, nbytes = overall[category]
        _say(f"overall totals {category}: {count} file(s), {nbytes} bytes")
    _say(
        f"recordings: {planned} with removals, {refused} refused, "
        f"{skipped} skipped, "
        f"{len(targets) - planned - refused - skipped} with nothing to remove"
    )
    _say("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())

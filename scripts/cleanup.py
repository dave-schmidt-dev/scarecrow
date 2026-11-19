#!/usr/bin/env python3
"""Discard brief recording sessions that clutter the recordings directory.

Moves sessions with fewer than 200 words to .discarded/ (recoverable).
Sessions with action items are protected unless --force is used.

Usage:
    python3 scripts/cleanup.py                     # this week (default)
    python3 scripts/cleanup.py --week 2026-W14
    python3 scripts/cleanup.py --day 2026-04-03
    python3 scripts/cleanup.py --all                # all sessions
    python3 scripts/cleanup.py --dry-run            # list without moving
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import stat
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from scarecrow.recording_root_summary import legacy_root_summary
from scarecrow.session.audio_compaction import UNFINISHED_SUFFIXES
from scarecrow.session_layout import (
    RECORDING_DOCUMENT,
    RECORDING_DOCUMENT_LOCK,
    SUMMARY_VERSIONS,
    LayoutInTransitionError,
    recording_entries,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from report import (  # noqa: E402
    _NOTABLE_WORD_THRESHOLD,
    _week_range,
    action_item_details_from_text,
    extract_action_items,
    extract_transcript_preview,
    find_sessions,
    read_session_meta,
    session_awaits_decision,
    session_is_live,
)

# Owner work --force may discard (recoverably); every other reason always protects.
FORCEABLE_PROTECTIONS = frozenset({"archived Tasks", "human edits", "action items"})
UNREADABLE_SUMMARY_VERSIONS = "unreadable summary versions"
UNREADABLE_LAYOUT = "layout migration in progress"
_MAX_SUMMARY_VERSIONS = 256
_MAX_SUMMARY_BYTES = 8 * 1024 * 1024


def archived_task_protection(session_dir: Path) -> str | None:
    """Protect archive Tasks and human edits; unreadable evidence protects too."""
    from scarecrow.recording_document import (
        MAX_DOCUMENT_BYTES,
        parse_sidecar_data,
    )

    corrections: dict = {}
    has_sidecar_evidence = False
    for path in (RECORDING_DOCUMENT.at(session_dir),):
        if not path.exists() and not path.is_symlink():
            continue
        has_sidecar_evidence = True
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_DOCUMENT_BYTES:
                    return "unreadable correction sidecar"
                raw = source.read(MAX_DOCUMENT_BYTES + 1)
            _, _, parsed, _, _ = parse_sidecar_data(raw, session_dir.name)
            corrections.update(parsed)
        except (OSError, ValueError):
            return "unreadable correction sidecar"
        except Exception:
            # Canonical parser validation errors must not allow data loss.
            return "unreadable correction sidecar"
    sidecar_tasks = any(
        c.get("tag") == "TASK" and not c.get("is_deleted") for c in corrections.values()
    )
    transcript = session_dir / "transcript.jsonl"
    try:
        fd = os.open(transcript, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return "unreadable archived notes"
            for line_number, line in enumerate(source):
                if len(line) > 1024 * 1024 or line_number > 50_000:
                    return "unreadable archived notes"
                if not line.strip():
                    continue
                event = json.loads(line)
                if not isinstance(event, dict):
                    return "unreadable archived notes"
                if event.get("type") == "note" and event.get("tag") == "TASK":
                    # Preserve original Tasks, including prior annotations.
                    return "archived Tasks"
    except FileNotFoundError:
        # A dangling link is evidence, while a genuinely absent transcript is not.
        try:
            transcript.lstat()
        except FileNotFoundError:
            if not has_sidecar_evidence:
                return None
        except OSError:
            pass
        return "unreadable archived notes"
    except (OSError, ValueError):
        return "unreadable archived notes"
    if sidecar_tasks:
        return "archived Tasks"
    if _has_human_edits(corrections):
        return "human edits"
    return None


def _has_human_edits(corrections: dict) -> bool:
    """Transcript line corrections and saved summary/task drafts are owner work.

    Sidecar history is not: generation selects its summary automatically.
    """
    from scarecrow.recording_document_metadata import HUMAN_DRAFTS_KEY

    return any(
        key == HUMAN_DRAFTS_KEY or not key.startswith("__") for key in corrections
    )


def _summary_version_names(session_dir: Path) -> list[str] | None:
    """Published bundle names under ``summary_versions/``; None when unreadable."""
    try:
        root = SUMMARY_VERSIONS.at(session_dir)
        info = root.lstat()
    except FileNotFoundError:
        return []
    except (OSError, LayoutInTransitionError):
        return None
    if not stat.S_ISDIR(info.st_mode):
        return None
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return None
    # Hidden names are in-progress staging, never a published version.
    return [name for name in names if not name.startswith(".")]


def summary_versions_protection(session_dir: Path) -> str | None:
    """Protect action items that live only in a published summary version."""
    names = _summary_version_names(session_dir)
    if names is None or len(names) > _MAX_SUMMARY_VERSIONS:
        return UNREADABLE_SUMMARY_VERSIONS
    root = SUMMARY_VERSIONS.at(session_dir)
    for name in names:
        try:
            bundle = os.open(root / name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fd = os.open(
                    "summary.md",
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=bundle,
                )
            finally:
                os.close(bundle)
            with os.fdopen(fd, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_SUMMARY_BYTES:
                    return UNREADABLE_SUMMARY_VERSIONS
                text = source.read(_MAX_SUMMARY_BYTES + 1).decode("utf-8")
        except (OSError, ValueError):
            return UNREADABLE_SUMMARY_VERSIONS
        if action_item_details_from_text(text):
            return "action items"
    return None


def has_any_summary(session_dir: Path) -> bool:
    """A root ``summary.md`` or any published summary version counts."""
    try:
        if legacy_root_summary(session_dir) is not None:
            return True
    except LayoutInTransitionError:
        return True  # unreadable layout: never treat the recording as summary-less
    return _summary_version_names(session_dir) != []


def _is_phone_import(session_dir: Path) -> bool:
    return any(
        (session_dir / name).exists() or (session_dir / name).is_symlink()
        for name in ("phone_import.json", "iphone_events.jsonl")
    )


def cleanup_protection(session_dir: Path, *, force: bool) -> str | None:
    """Re-evaluate archive protection at proposal and immediately before move."""
    try:
        return _cleanup_protection(session_dir, force=force)
    except LayoutInTransitionError:
        return UNREADABLE_LAYOUT


def _cleanup_protection(session_dir: Path, *, force: bool) -> str | None:
    """Protection reasons for one recording; raises mid-migration."""
    if _is_phone_import(session_dir):
        # Only the app's Trash writes the tombstone that stops a phone re-import.
        return "phone import (use Scarecrow's Trash)"
    for reason in (
        archived_task_protection(session_dir),
        summary_versions_protection(session_dir),
        "action items"
        if extract_action_items(legacy_root_summary(session_dir))
        else None,
    ):
        if reason and (reason not in FORCEABLE_PROTECTIONS or not force):
            return reason
    try:
        entries = recording_entries(session_dir)
    except OSError:
        return "recording entries unreadable"
    if any(entry.name.endswith(UNFINISHED_SUFFIXES) for entry in entries):
        return "staging files present"
    return None


@contextlib.contextmanager
def _document_lock(session_dir: Path):
    """Hold the store's per-recording flock without waiting; raise if it is busy."""
    fd = os.open(
        RECORDING_DOCUMENT_LOCK.at(session_dir),
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
        0o600,
    )
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("document lock is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def discard_session(recordings_dir: Path, src: Path, *, force: bool) -> str | None:
    """Move one session to ``.discarded/`` under the app's fence and lock.

    Lock order mirrors the app's Trash: exclusive fence lease (drains readers),
    fence quarantine check, then the per-recording document lock. Protection is
    re-evaluated while both are held. Returns None on success, else the reason
    the session was left in place.
    """
    from scarecrow.atomic_io import fsync_directory
    from scarecrow.recording_document import RecordingDocumentError
    from scarecrow.session.rename_handoff import RecordingFence

    dest = recordings_dir / ".discarded" / src.name
    fence = RecordingFence(recordings_dir)
    try:
        with fence.lease(src.name, exclusive=True, timeout=1.0):
            fence.check(src.name)
            token = src / ".scarecrow-trash-action.json"
            if token.exists() or token.is_symlink():
                return "Trash recovery pending"
            if session_awaits_decision(src):
                return "a decision is pending"
            if session_is_live(src):
                return "recording is still active"
            with _document_lock(src):
                protection = cleanup_protection(src, force=force)
                if protection:
                    return f"{protection} (protected)"
                if dest.exists() or dest.is_symlink():
                    return "already present in .discarded/"
                os.rename(src, dest)
        fsync_directory(recordings_dir)
        fsync_directory(dest.parent)
    except BlockingIOError:
        return "recording is in use"
    except RecordingDocumentError as exc:
        return f"recording is in use or quarantined ({exc})"
    except LayoutInTransitionError:
        return UNREADABLE_LAYOUT
    except OSError as exc:
        return f"move failed: {exc}"
    return None


def _this_week() -> tuple[date, date]:
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    sunday = monday + timedelta(days=6)
    return monday, sunday


def _fmt_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s" if seconds > 0 else "0s"
    h, m = divmod(seconds // 60, 60)
    return f"{h}h {m}m" if h else f"{m}m"


def main() -> int:
    parser = argparse.ArgumentParser(description="Discard brief recording sessions")
    period = parser.add_mutually_exclusive_group()
    period.add_argument("--week", metavar="YYYY-WNN", help="ISO week")
    period.add_argument("--day", metavar="YYYY-MM-DD", help="Specific day")
    period.add_argument("--all", action="store_true", help="All sessions ever")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List candidates without discarding",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Include action items or archived Tasks "
            "(unreadable evidence stays protected)"
        ),
    )
    parser.add_argument(
        "--threshold",
        type=int,
        default=_NOTABLE_WORD_THRESHOLD,
        metavar="N",
        help=f"Word count threshold (default: {_NOTABLE_WORD_THRESHOLD})",
    )
    parser.add_argument(
        "--no-summary",
        action="store_true",
        help="Discard sessions that have no summary.md (quick-quit sessions)",
    )
    args = parser.parse_args()

    from scarecrow import config as cfg

    recordings_dir = cfg.config.DEFAULT_RECORDINGS_DIR

    if args.all:
        start = date(2000, 1, 1)
        end = date(2099, 12, 31)
    elif args.week:
        try:
            start, end = _week_range(args.week)
        except (ValueError, AttributeError):
            print(f"Invalid week: {args.week}", file=sys.stderr)
            return 1
    elif args.day:
        try:
            day = date.fromisoformat(args.day)
        except ValueError:
            print(f"Invalid date: {args.day}", file=sys.stderr)
            return 1
        start, end = day, day
    else:
        start, end = _this_week()

    sessions = find_sessions(recordings_dir, start, end)
    if not sessions:
        print("No sessions found.")
        return 0

    # Find discard candidates
    candidates: list[dict] = []
    action_protected = 0
    decision_pending = 0
    for sess_dir in sessions:
        if session_awaits_decision(sess_dir):
            print(f"  {sess_dir.name}: decision pending (protected)")
            decision_pending += 1
            continue
        meta = read_session_meta(sess_dir)
        if meta is None:
            continue

        has_summary = has_any_summary(sess_dir)
        below_threshold = meta["word_count"] < args.threshold

        # Match if below word threshold OR if --no-summary and no summary.md
        if not below_threshold and not (args.no_summary and not has_summary):
            continue

        protection = cleanup_protection(sess_dir, force=args.force)
        if protection:
            print(f"  {sess_dir.name}: {protection} (protected)")
            action_protected += 1
            continue

        preview = extract_transcript_preview(sess_dir)
        meta["preview"] = f'"{preview}"' if preview else "(no speech)"
        meta["reason"] = "no summary" if not below_threshold else "brief"
        candidates.append(meta)

    if not candidates:
        print("No sessions to discard.")
        if action_protected:
            print(
                f"  ({action_protected} session(s) protected — "
                "action items, archived Tasks or unreadable evidence)"
            )
        if decision_pending:
            print(f"  ({decision_pending} session(s) protected — decision pending)")
        return 0

    # Display candidates
    brief_count = sum(1 for m in candidates if m["reason"] == "brief")
    nosummary_count = sum(1 for m in candidates if m["reason"] == "no summary")
    parts = []
    if brief_count:
        parts.append(f"{brief_count} brief (<{args.threshold} words)")
    if nosummary_count:
        parts.append(f"{nosummary_count} without summary")
    print(f"Found {len(candidates)} sessions to discard ({', '.join(parts)}):")
    print()
    total_size = 0
    for meta in candidates:
        start_dt: datetime = meta["start_dt"]
        day_str = start_dt.strftime("%a %m/%d")
        time_str = start_dt.strftime("%H:%M")
        dur = _fmt_duration(meta["elapsed_seconds"])
        words = meta["word_count"]
        slug = meta["slug"]
        preview = meta["preview"]
        tag = " [no summary]" if meta["reason"] == "no summary" else ""

        label = slug.replace("-", " ") if slug else ""
        if label:
            print(f"  {day_str} {time_str}  {dur:>5}  {words:>4}w  {label}{tag}")
        else:
            print(f"  {day_str} {time_str}  {dur:>5}  {words:>4}w  {preview}{tag}")

        # Approximate disk usage
        try:
            entries = recording_entries(meta["dir"])
        except LayoutInTransitionError:
            entries = []
        for f in entries:
            if f.is_file():
                total_size += f.stat().st_size

    print()
    size_mb = total_size / (1024 * 1024)
    if action_protected:
        print(
            f"  ({action_protected} brief session(s) protected — "
            "action items, archived Tasks or unreadable evidence)"
        )
    if decision_pending:
        print(f"  ({decision_pending} session(s) protected — decision pending)")
    print(f"  {size_mb:.0f} MB would be freed")
    print()

    if args.dry_run:
        print("Dry run — no sessions moved. Use without --dry-run to discard.")
        return 0

    # Confirm
    try:
        answer = input(f"Move {len(candidates)} sessions to .discarded/? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.")
        return 0

    if answer.strip().lower() != "y":
        print("Cancelled.")
        return 0

    # Move to .discarded/
    discarded_dir = recordings_dir / ".discarded"
    discarded_dir.mkdir(exist_ok=True)
    moved = 0
    for meta in candidates:
        src = meta["dir"]
        skipped = discard_session(recordings_dir, src, force=args.force)
        if skipped:
            print(f"  Skipping {src.name}: {skipped}", file=sys.stderr)
            continue
        moved += 1

    print(f"Moved {moved} session(s) to .discarded/")
    return 0


if __name__ == "__main__":
    sys.exit(main())

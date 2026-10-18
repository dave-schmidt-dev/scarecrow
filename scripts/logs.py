#!/usr/bin/env python3
"""Merge the Mac app, bridge worker and supervisor logs into one UTC timeline.

Usage:
    uv run python scripts/logs.py                 # everything, oldest first
    uv run python scripts/logs.py --since 30m     # last 30 minutes
    uv run python scripts/logs.py --level WARN    # WARN and above only

Reads rotated files (``.1``, ``.2`` …) too. Legacy bridge lines (local time,
no zone) are converted to UTC so they sort with the rest. Traceback and other
continuation lines stay attached to the record above them.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scarecrow.log_format import LEVEL_ORDER, LogLine, parse_line  # noqa: E402

#: Where ``ScarecrowLog.defaultLogDirectory()`` puts the Mac app's file.
DEFAULT_APP_DIR = Path.home() / "Library" / "Application Support" / "Scarecrow" / "Logs"
DEFAULT_BRIDGE_DIR = PROJECT_ROOT / ".logs"

#: (source label, directory key, base file name)
SOURCES = (
    ("app", "app", "scarecrow.log"),
    ("bridge", "bridge", "scarecrow-bridge.log"),
    ("supervisor", "bridge", "scarecrow-bridge-supervisor.log"),
)

_DURATION = re.compile(r"^(\d+)([smhd])$")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


@dataclass
class Record:
    """One parsed line plus any continuation lines that followed it."""

    source: str
    line: LogLine
    continuation: list[str] = field(default_factory=list)


def rotated_files(directory: Path, name: str) -> list[Path]:
    """The base file and its numbered rotations, oldest rotation first."""
    rotations = []
    for path in directory.glob(f"{name}.*"):
        suffix = path.name[len(name) + 1 :]
        if suffix.isdigit():
            rotations.append((int(suffix), path))
    ordered = [path for _, path in sorted(rotations, reverse=True)]
    base = directory / name
    return [*ordered, base] if base.is_file() else ordered


def read_records(source: str, paths: Iterable[Path]) -> list[Record]:
    """Parse every file of one source; orphan leading continuations are dropped."""
    records: list[Record] = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"logs.py: cannot read {path}: {exc}", file=sys.stderr)
            continue
        current: Record | None = None
        for raw in text.splitlines():
            parsed = parse_line(raw)
            if parsed is not None:
                current = Record(source, parsed)
                records.append(current)
            elif current is not None and raw.strip():
                current.continuation.append(raw)
    return records


def merge(groups: Sequence[list[Record]]) -> list[Record]:
    """All records in stamp order; ties keep each file's own order."""
    merged = [record for group in groups for record in group]
    merged.sort(key=lambda record: record.line.stamp)
    return merged


def parse_since(value: str, now: datetime) -> datetime:
    """``30m``/``2h``/``1d`` relative to ``now``, or an ISO-8601 instant."""
    match = _DURATION.match(value.strip())
    if match is not None:
        return now - timedelta(**{_UNITS[match[2]]: int(match[1])})
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid --since value: {value!r}") from exc
    return (
        moment.astimezone(UTC) if moment.tzinfo else moment.astimezone().astimezone(UTC)
    )


def render(record: Record) -> str:
    """One merged line: UTC stamp, level, source, origin, logger, message."""
    line = record.line
    stamp = (
        line.stamp.strftime("%Y-%m-%dT%H:%M:%S.")
        + f"{line.stamp.microsecond // 1000:03d}Z"
    )
    logger = f"{line.logger} " if line.logger else ""
    origin = f"{record.source:<10} [{line.origin}]"
    head = f"{stamp} {line.level:<5} {origin} {logger}{line.message}"
    return "\n".join([head, *(f"    {extra}" for extra in record.continuation)])


def collect(app_dir: Path, bridge_dir: Path, sources: Sequence[str]) -> list[Record]:
    """Read and merge the selected sources."""
    directories = {"app": app_dir, "bridge": bridge_dir}
    groups = [
        read_records(label, rotated_files(directories[key], name))
        for label, key, name in SOURCES
        if label in sources
    ]
    return merge(groups)


def main(argv: Sequence[str] | None = None, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", help="30m, 2h, 1d, or an ISO-8601 instant")
    parser.add_argument(
        "--level", choices=LEVEL_ORDER, help="lowest level to show (default: all)"
    )
    parser.add_argument(
        "--source",
        action="append",
        choices=[label for label, _, _ in SOURCES],
        help="limit to one source; repeat for several (default: all)",
    )
    parser.add_argument("--app-dir", type=Path, default=DEFAULT_APP_DIR)
    parser.add_argument("--bridge-dir", type=Path, default=DEFAULT_BRIDGE_DIR)
    args = parser.parse_args(argv)

    since = parse_since(args.since, now or datetime.now(UTC)) if args.since else None
    floor = LEVEL_ORDER.index(args.level) if args.level else 0
    sources = args.source or [label for label, _, _ in SOURCES]
    shown = 0
    for record in collect(args.app_dir, args.bridge_dir, sources):
        if since is not None and record.line.stamp < since:
            continue
        level = record.line.level
        if level in LEVEL_ORDER and LEVEL_ORDER.index(level) < floor:
            continue
        print(render(record))
        shown += 1
    if shown == 0:
        print("logs.py: no matching log lines", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Remove test keys that earlier Mac test runs leaked into the app's defaults.

Unit tests that built a nearby keychain on the standard defaults left one
``com.zerodelta.scarecrow.tests.<uuid>.install-generation`` key per run in the
installed app's preferences domain. This script finds exactly those keys.

The default run is a dry run that prints the count and changes nothing.
``--apply`` first writes ``defaults export com.zerodelta.scarecrow.mac`` to
``.logs/defaults-backup-<UTC>.plist``, checks that the backup parses, and only
then runs ``defaults delete`` for each matching key. A key that does not match
the pattern exactly (another ``com.zerodelta.scarecrow.tests.`` name, or any
app key) is never touched.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

try:
    from scripts import native_defaults_guard as guard
except ModuleNotFoundError as error:
    if error.name != "scripts":
        raise
    import native_defaults_guard as guard

ROOT = Path(__file__).resolve().parents[1]
LEAKED_KEY = re.compile(
    r"^com\.zerodelta\.scarecrow\.tests\.[0-9A-Fa-f-]{36}\.install-generation$"
)
PROGRESS_EVERY = 100


def progress(message: str) -> None:
    print(f"[clean-defaults] {message}", file=sys.stderr, flush=True)


def leaked_keys(domain: dict[str, object]) -> list[str]:
    """Return the sorted keys of ``domain`` that match the leaked-key pattern."""
    return sorted(key for key in domain if LEAKED_KEY.fullmatch(key))


def write_backup(raw: bytes, backup_dir: Path, now: datetime) -> Path:
    """Write ``raw`` to a new owner-only backup file and return its path."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    path = backup_dir / f"defaults-backup-{now.strftime('%Y%m%dT%H%M%SZ')}.plist"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    return path


def apply(raw: bytes, keys: list[str], backup_dir: Path) -> int:
    """Back up ``raw``, then delete ``keys``; return the number of failed deletes."""
    backup = write_backup(raw, backup_dir, datetime.now(UTC))
    if guard.parse_domain(backup.read_bytes()) != guard.parse_domain(raw):
        raise guard.DefaultsGuardError(
            f"backup {backup} does not match the export; nothing deleted"
        )
    progress(f"backup written to {backup}")
    failures = 0
    for index, key in enumerate(keys, start=1):
        try:
            guard.run_defaults("delete", guard.APP_DOMAIN, key)
        except guard.DefaultsGuardError as error:
            failures += 1
            progress(f"could not delete {key}: {error}")
        if index % PROGRESS_EVERY == 0 or index == len(keys):
            progress(f"deleted {index - failures} of {len(keys)} keys")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--apply", action="store_true", help="back up, then delete the leaked keys"
    )
    parser.add_argument(
        "--backup-dir",
        type=Path,
        default=ROOT / ".logs",
        help="where --apply writes defaults-backup-<UTC>.plist (default: .logs)",
    )
    args = parser.parse_args(argv)
    raw = guard.export_domain(guard.APP_DOMAIN)
    keys = leaked_keys(guard.parse_domain(raw))
    if not args.apply:
        print(
            f"{len(keys)} leaked test keys in {guard.APP_DOMAIN} "
            "(dry run; pass --apply to delete)"
        )
        return 0
    if not keys:
        print(f"0 leaked test keys in {guard.APP_DOMAIN}; nothing to delete")
        return 0
    failures = apply(raw, keys, args.backup_dir)
    remaining = leaked_keys(guard.parse_domain(guard.export_domain(guard.APP_DOMAIN)))
    print(f"deleted {len(keys) - failures} leaked test keys; {len(remaining)} remain")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())

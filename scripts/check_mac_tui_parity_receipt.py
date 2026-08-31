#!/usr/bin/env python3
"""Fail closed unless a local Mac parity receipt matches this checkout."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

FIELDS = (
    "status",
    "git_revision",
    "app_build_identity",
    "candidate_executable_path",
    "candidate_executable_sha256",
)
FIELD_PATTERN = "|".join(FIELDS)
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


def parse_receipt(path: Path) -> dict[str, str]:
    if not path.is_file():
        raise ValueError("receipt is missing")
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.match(rf"^\s*({FIELD_PATTERN})\s*[:=]\s*(.*?)\s*$", line)
        if match:
            values[match.group(1)] = match.group(2).strip().strip("`\"'")
    missing = [field for field in FIELDS if not values.get(field)]
    if missing:
        raise ValueError("receipt has empty or missing fields: " + ", ".join(missing))
    return values


def current_revision(repository: Path) -> str:
    print(
        "Checking current Git revision for Mac parity receipt...",
        file=sys.stderr,
        flush=True,
    )
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return result.stdout.strip()


def executable_sha256(path: Path) -> str:
    """Return the SHA-256 digest of a candidate executable."""
    print("Hashing Mac parity candidate executable...", file=sys.stderr, flush=True)
    digest = hashlib.sha256()
    with path.open("rb") as executable:
        for chunk in iter(lambda: executable.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_candidate(values: dict[str, str]) -> None:
    """Fail closed unless candidate evidence identifies exact executable bytes."""
    raw_path = values["candidate_executable_path"]
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        raise ValueError("candidate executable path is not absolute and canonical")

    try:
        canonical = candidate.resolve(strict=True)
    except OSError as exc:
        raise ValueError("candidate executable does not exist") from exc
    if raw_path != str(canonical):
        raise ValueError("candidate executable path is not canonical")
    if not canonical.is_file() or not os.access(canonical, os.X_OK):
        raise ValueError("candidate executable is not an executable file")

    expected_digest = values["candidate_executable_sha256"]
    if not SHA256_PATTERN.fullmatch(expected_digest):
        raise ValueError("candidate executable SHA-256 is malformed")
    if executable_sha256(canonical) != expected_digest:
        raise ValueError("candidate executable SHA-256 does not match")


def validate_receipt(path: Path, repository: Path) -> None:
    values = parse_receipt(path)
    if values["status"] != "accepted":
        raise ValueError("receipt status is not accepted")
    if values["git_revision"] != current_revision(repository):
        raise ValueError("receipt revision does not match the current Git revision")
    validate_candidate(values)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("receipt", type=Path)
    parser.add_argument(
        "--repository",
        type=Path,
        default=Path(__file__).resolve().parents[1],
    )
    args = parser.parse_args()
    try:
        validate_receipt(args.receipt, args.repository)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Mac TUI parity receipt rejected: {exc}")
        return 1
    print("Mac TUI parity receipt accepted")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

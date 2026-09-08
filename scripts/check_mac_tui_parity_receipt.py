#!/usr/bin/env python3
"""Fail closed unless a local Mac parity receipt matches this checkout."""

from __future__ import annotations

import argparse
import hashlib
import os
import plistlib
import re
import subprocess
import sys
from collections.abc import Callable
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
BUILD_STAMP_KEY = "ScarecrowBuildStamp"
# scripts/build_install_mac_app.sh seals `git describe --always --long --dirty`
# into the bundle, appending "+untracked" when the build tree carried untracked
# files. Both markers name a candidate whose bytes no commit describes, so an
# acceptance receipt can never be replayed against it.
UNSEALED_STAMPS = frozenset({"unknown", "$(SCARECROW_BUILD_STAMP)"})
UNDESCRIBED_MARKERS = ("-dirty", "+untracked")
# `--long` yields "<tag>-<n>-g<abbrev>"; an untagged repository yields the bare
# abbreviated hash. Either way the revision is the trailing hex run.
STAMP_REVISION_PATTERN = re.compile(r"(?:^|-g)([0-9a-f]{7,40})$")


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


def current_revision(
    repository: Path, *, run: Callable[..., object] = subprocess.run
) -> str:
    print(
        "Checking current Git revision for Mac parity receipt...",
        file=sys.stderr,
        flush=True,
    )
    result = run(
        ["git", "rev-parse", "HEAD"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )
    return result.stdout.strip()


def candidate_bundle(executable: Path) -> Path:
    """Return the .app bundle whose signature seals ``executable``."""
    parents = executable.parents
    if (
        len(parents) < 3
        or parents[0].name != "MacOS"
        or parents[1].name != "Contents"
        or parents[2].suffix != ".app"
    ):
        raise ValueError("candidate executable is not inside a .app bundle")
    return parents[2]


def sealed_build_stamp(bundle: Path) -> str:
    """Read the build stamp the code signature seals into ``bundle``.

    Read with plistlib rather than PlistBuddy: parsing cannot write, so there
    is no path by which this check disturbs the signature it is about to
    verify.
    """
    info = bundle / "Contents" / "Info.plist"
    if not info.is_file():
        raise ValueError("candidate bundle has no Info.plist")
    try:
        with info.open("rb") as handle:
            contents = plistlib.load(handle)
    except (plistlib.InvalidFileException, ValueError, OSError) as exc:
        raise ValueError("candidate Info.plist is unreadable") from exc
    if not isinstance(contents, dict):
        raise ValueError("candidate Info.plist is not a dictionary")
    return str(contents.get(BUILD_STAMP_KEY, "")).strip()


def validate_sealed_stamp(bundle: Path, values: dict[str, str], revision: str) -> None:
    """Bind the receipt to the exact revision sealed inside the candidate.

    The receipt's own ``git_revision`` line is a claim the author typed; the
    stamp is a claim the build sealed under the signature. Requiring both to
    agree with HEAD is what stops an acceptance pass being replayed against a
    bundle built from other source.
    """
    stamp = sealed_build_stamp(bundle)
    if not stamp or stamp in UNSEALED_STAMPS:
        raise ValueError("candidate build stamp is unknown")
    for marker in UNDESCRIBED_MARKERS:
        if marker in stamp:
            raise ValueError(f"candidate build stamp is dirty ({marker})")
    if stamp != values["app_build_identity"]:
        raise ValueError(
            "receipt build identity does not match the sealed candidate stamp"
        )
    match = STAMP_REVISION_PATTERN.search(stamp)
    if match is None:
        raise ValueError("candidate build stamp names no Git revision")
    if not revision.startswith(match.group(1)):
        raise ValueError("candidate build stamp names a different Git revision")


def verify_signature(
    bundle: Path, *, run: Callable[..., object] = subprocess.run
) -> None:
    """Verify the candidate signature without altering it.

    Read-only by construction: ``--verify`` never writes, and this checker must
    never be handed ``-s``/``-f``, which would replace the signature the
    receipt exists to attest.
    """
    print("Verifying Mac parity candidate signature...", file=sys.stderr, flush=True)
    result = run(
        ["codesign", "--verify", "--strict", "--deep", str(bundle)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip().splitlines()
        raise ValueError(
            "candidate signature failed verification: "
            + (detail[-1] if detail else "codesign reported failure")
        )


def executable_sha256(path: Path) -> str:
    """Return the SHA-256 digest of a candidate executable."""
    print("Hashing Mac parity candidate executable...", file=sys.stderr, flush=True)
    digest = hashlib.sha256()
    with path.open("rb") as executable:
        for chunk in iter(lambda: executable.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_candidate(values: dict[str, str]) -> Path:
    """Fail closed unless candidate evidence identifies exact executable bytes.

    Returns the .app bundle the verified executable belongs to.
    """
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
    return candidate_bundle(canonical)


def validate_receipt(
    path: Path, repository: Path, *, run: Callable[..., object] = subprocess.run
) -> None:
    values = parse_receipt(path)
    if values["status"] != "accepted":
        raise ValueError("receipt status is not accepted")
    revision = current_revision(repository, run=run)
    if values["git_revision"] != revision:
        raise ValueError("receipt revision does not match the current Git revision")
    bundle = validate_candidate(values)
    validate_sealed_stamp(bundle, values, revision)
    verify_signature(bundle, run=run)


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

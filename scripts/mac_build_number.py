#!/usr/bin/env python3
"""Reserve a monotonic build number for the canonical Mac install checkout."""

from __future__ import annotations

import argparse
import fcntl
import os
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def read_declared_native_build(repo_root: Path) -> int:
    """Read the maximum declared build across both Mac configurations."""
    text = (repo_root / "native/ScarecrowMVP.xcodeproj/project.pbxproj").read_text()
    values = []
    for name in ("Mac Debug", "Mac Release"):
        match = re.search(
            r"/\*\s*"
            + name
            + r"\s*\*/\s*=\s*\{[^}]*?CURRENT_PROJECT_VERSION\s*=\s*(\d+);",
            text,
            re.S,
        )
        if not match or len(match[1]) > 20 or int(match[1]) <= 0:
            raise RuntimeError("invalid declared Mac build")
        values.append(int(match[1]))
    return max(values)


def read_installed_build() -> int:
    """Read the installed build floor using the installer's Applications root."""
    path = (
        Path(os.environ.get("SCARECROW_APPLICATIONS_DIR", "/Applications"))
        / "ScarecrowMac.app/Contents/Info.plist"
    )
    try:
        with path.open("rb") as stream:
            value = plistlib.load(stream).get("CFBundleVersion")
    except FileNotFoundError:
        return 0
    except (OSError, ValueError, plistlib.InvalidFileException) as exc:
        raise RuntimeError("cannot read installed Mac build") from exc
    if (
        not isinstance(value, (str, int))
        or len(str(value)) > 20
        or not str(value).isascii()
        or not str(value).isdigit()
        or int(value) <= 0
    ):
        raise RuntimeError("invalid installed Mac build")
    return int(value)


def read_persisted_build(path: Path) -> int:
    """Fail closed for corrupt or nonregular persisted state, without echoing it."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        raise RuntimeError("corrupt build state: regular file required") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RuntimeError("corrupt build state: regular file required")
        value = os.read(fd, 33).strip()
    finally:
        os.close(fd)
    if not value or len(value) > 20 or not value.isdigit() or int(value) <= 0:
        raise RuntimeError("corrupt build state: positive integer required")
    return int(value)


def resolve_build_state_file(repo_root: Path) -> Path:
    """Reject linked or mismatched checkouts and keep the issuer in .build."""
    if not (repo_root / ".git").is_dir() or (repo_root / ".git").is_symlink():
        raise RuntimeError("unsupported noncanonical install checkout")
    result = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    if Path(result.stdout.strip()).resolve() != repo_root.resolve():
        raise RuntimeError("unsupported noncanonical install checkout")
    directory = repo_root / ".build"
    if directory.is_symlink():
        raise RuntimeError("unsupported build state directory")
    directory.mkdir(exist_ok=True)
    return directory / "mac_build_number"


def reserve_build_number(repo_root: Path, timeout_seconds: float = 15.0) -> int:
    """Lock, reserve and durably persist before compilation; failures consume it."""
    state_file = resolve_build_state_file(repo_root)
    lock_fd = os.open(
        state_file.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
    )
    temporary = None
    try:
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            raise RuntimeError("invalid build counter lock")
        deadline = time.monotonic() + timeout_seconds
        announced = False
        while True:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not announced:
                    print(
                        "mac-build.counter waiting for lock (15 second limit)",
                        file=sys.stderr,
                    )
                    announced = True
                if time.monotonic() >= deadline:
                    raise TimeoutError("build counter lock timed out") from None
                time.sleep(0.05)
        number = (
            max(
                read_declared_native_build(repo_root),
                read_installed_build(),
                read_persisted_build(state_file),
            )
            + 1
        )
        if len(str(number)) > 20:
            raise RuntimeError("Mac build counter exhausted")
        fd, name = tempfile.mkstemp(prefix="mac_build_number.", dir=state_file.parent)
        temporary = Path(name)
        with os.fdopen(fd, "w") as stream:
            stream.write(f"{number}\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, state_file)
        temporary = None
        directory_fd = os.open(state_file.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        return number
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        os.close(lock_fd)


def main() -> None:
    """Reserve and print a build number, reporting errors without arbitrary data."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root", type=Path, default=Path(__file__).resolve().parents[1]
    )
    args = parser.parse_args()
    try:
        print(reserve_build_number(args.repo_root.resolve()))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        detail = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        print(f"mac-build.error {detail}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()

"""Native gate scratch hygiene: XCTest temp directories left behind by a run."""

from __future__ import annotations

import re
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

NATIVE_TEST_TEMP_DIRECTORY_PATTERN = re.compile(
    r"scarecrow-(?:import|mac)-[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}"
)


def progress(message: str) -> None:
    print(f"[native-gate] {message}", file=sys.stderr, flush=True)


def native_test_temp_directories(temp_root: Path | None = None) -> set[Path]:
    """Return Scarecrow Mac XCTest scratch directories directly under TMPDIR."""
    root = temp_root if temp_root is not None else Path(tempfile.gettempdir())
    if not root.exists():
        return set()
    return {
        child
        for child in root.iterdir()
        if NATIVE_TEST_TEMP_DIRECTORY_PATTERN.fullmatch(child.name)
        and child.is_dir()
        and not child.is_symlink()
    }


def _native_temp_leak_summary(leaked: set[Path]) -> str:
    """Format at most twenty path names so a broken run cannot flood logs."""
    names = [path.name for path in sorted(leaked)[:20]]
    if len(leaked) > len(names):
        names.append(f"... and {len(leaked) - len(names)} more")
    return ", ".join(names)


def run_with_native_temp_hygiene(
    test_command: Callable[[], None], *, temp_root: Path | None = None
) -> None:
    """Fail on new XCTest temp directories without masking an XCTest failure."""
    before = native_test_temp_directories(temp_root)
    try:
        test_command()
    except BaseException:
        try:
            leaked = native_test_temp_directories(temp_root) - before
        except BaseException as hygiene_error:
            progress(f"could not complete temp hygiene check: {hygiene_error}")
        else:
            if leaked:
                progress(
                    "TEMP_DIRECTORY_LEAK also found after XCTest failure; "
                    "preserving original failure: " + _native_temp_leak_summary(leaked)
                )
        raise

    leaked = native_test_temp_directories(temp_root) - before
    if leaked:
        raise SystemExit(
            "native gate TEMP_DIRECTORY_LEAK: new scarecrow-import-* or "
            "scarecrow-mac-* directories: " + _native_temp_leak_summary(leaked)
        )

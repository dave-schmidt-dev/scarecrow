#!/usr/bin/env python3
"""Report recordings whose owner is still running, for the Mac installer.

The installer must never stop a recording. Before it quits the running app it
asks this script, which reads each session's ``.active`` marker through
``session_is_live`` (the single INV-5 definition of "live"), so the installer
and the in-app recovery scan cannot disagree.

Roots, in the GUI app's own lookup order: ``SCARECROW_DEFAULT_RECORDINGS_DIR``,
the app's saved ``ScarecrowMacRecordingsDirectory`` preference, then
``~/recordings``. All three are scanned because the installer's shell
environment is not the app's. ``SCARECROW_INSTALL_RECORDINGS_ROOTS``
(``os.pathsep``-separated) replaces that list, for tests.

Exit status: 0 when nothing is active, 3 when a session is live (one
``<session>\\t<state>`` line each on stdout), 1 when liveness cannot be
determined. Callers must treat anything but 0 as "do not stop the app".
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from scarecrow.session.active_marker import (  # noqa: E402
    read_active_marker,
    session_awaits_decision,
    session_is_live,
)

APP_DOMAIN = "com.zerodelta.scarecrow.mac"
APP_ROOT_KEY = "ScarecrowMacRecordingsDirectory"
ROOTS_OVERRIDE = "SCARECROW_INSTALL_RECORDINGS_ROOTS"
EXIT_ACTIVE = 3


def _saved_app_root() -> str | None:
    """Return the Mac app's saved library folder, or None when unset."""
    try:
        result = subprocess.run(
            ["/usr/bin/defaults", "read", APP_DOMAIN, APP_ROOT_KEY],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def recording_roots() -> list[Path]:
    """Every recordings root the installed app could be writing to."""
    override = os.environ.get(ROOTS_OVERRIDE)
    if override is not None:
        candidates = [item for item in override.split(os.pathsep) if item]
    else:
        candidates = [
            os.environ.get("SCARECROW_DEFAULT_RECORDINGS_DIR") or "",
            _saved_app_root() or "",
            str(Path.home() / "recordings"),
        ]
    roots: list[Path] = []
    for candidate in candidates:
        if not candidate:
            continue
        root = Path(candidate).expanduser()
        if root not in roots:
            roots.append(root)
    return roots


def active_sessions(root: Path) -> list[tuple[Path, str]]:
    """Live sessions directly under *root*, as ``(directory, state)`` pairs.

    A missing root has nothing recording. A root that exists but cannot be
    listed raises ``OSError``: the caller cannot prove nothing is recording.
    A session awaiting a user decision is durable across relaunch, so it does
    not block an install.
    """
    if not root.exists():
        return []
    live: list[tuple[Path, str]] = []
    for session_dir in sorted(root.iterdir()):
        if not session_dir.is_dir() or not (session_dir / ".active").exists():
            continue
        if not session_is_live(session_dir) or session_awaits_decision(session_dir):
            continue
        phase = (read_active_marker(session_dir) or {}).get("phase")
        live.append((session_dir, phase if isinstance(phase, str) else "recording"))
    return live


def main() -> int:
    """Print live sessions and return the documented exit status."""
    found: list[tuple[Path, str]] = []
    for root in recording_roots():
        try:
            found.extend(active_sessions(root))
        except OSError as exc:
            print(
                f"active-recordings.error cannot scan {root}: {type(exc).__name__}",
                file=sys.stderr,
            )
            return 1
    for session_dir, state in found:
        print(f"{session_dir}\t{state}")
    return EXIT_ACTIVE if found else 0


if __name__ == "__main__":
    sys.exit(main())

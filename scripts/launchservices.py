"""Best-effort LaunchServices unregistration for temporary app bundles."""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

LSREGISTER = (
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
    "LaunchServices.framework/Support/lsregister"
)
UNREGISTER_TIMEOUT_SECONDS = 30

log = logging.getLogger(__name__)


def lsregister_path() -> str:
    """Return lsregister, honoring ``SCARECROW_LSREGISTER`` like the installer."""
    return os.environ.get("SCARECROW_LSREGISTER") or LSREGISTER


def unregister(path: Path | str) -> bool:
    """Run ``lsregister -u path`` and never raise.

    Returns:
        True when lsregister ran and exited 0. A missing, failing or timed-out
        tool logs one WARNING and returns False, so callers keep cleaning up.
    """
    tool = lsregister_path()
    if not (os.path.isfile(tool) and os.access(tool, os.X_OK)):
        log.warning("lsregister unavailable at %s; %s stays registered", tool, path)
        return False
    try:
        result = subprocess.run(
            [tool, "-u", str(path)],
            capture_output=True,
            text=True,
            timeout=UNREGISTER_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        log.warning("lsregister -u %s did not complete: %s", path, error)
        return False
    if result.returncode != 0:
        log.warning("lsregister -u %s exited %d", path, result.returncode)
        return False
    return True

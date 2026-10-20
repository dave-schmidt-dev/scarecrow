"""Best-effort LaunchServices unregistration for temporary app bundles."""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

LSREGISTER = (
    "/System/Library/Frameworks/CoreServices.framework/Frameworks/"
    "LaunchServices.framework/Support/lsregister"
)
UNREGISTER_TIMEOUT_SECONDS = 30
# kLSApplicationNotFoundErr: lsregister -u exits 1 with this on stderr when the
# bundle was never registered (the swiftc-built companion, for example).
NOT_REGISTERED = "-10814"

log = logging.getLogger(__name__)


def lsregister_path() -> str:
    """Return lsregister, honoring ``SCARECROW_LSREGISTER`` like the installer."""
    return os.environ.get("SCARECROW_LSREGISTER") or LSREGISTER


def unregister(path: Path | str) -> bool:
    """Run ``lsregister -u path`` and never raise.

    Returns:
        True when lsregister ran and exited 0, or reported the bundle was never
        registered. A missing, failing or timed-out tool logs one WARNING and
        returns False, so callers keep cleaning up.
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
    if result.returncode != 0 and NOT_REGISTERED in result.stderr:
        log.debug("lsregister -u %s: bundle was never registered", path)
        return True
    if result.returncode != 0:
        log.warning("lsregister -u %s exited %d", path, result.returncode)
        return False
    return True


def unregister_apps_in(directory: Path, progress: Callable[[str], object]) -> None:
    """Unregister each ``*.app`` directly inside *directory* before it is deleted.

    Symlinked bundles and bundles resolving outside *directory* are skipped, so
    a planted link can never unregister an installed app. Every bundle is
    attempted, then the first interruption is raised.
    """
    if not directory.is_dir():
        return
    root = directory.resolve()
    interrupted: BaseException | None = None
    for bundle in sorted(directory.glob("*.app")):
        try:
            if bundle.is_symlink() or not bundle.is_dir():
                continue
            if not bundle.resolve().is_relative_to(root):
                continue
            progress(f"unregistering temporary {bundle.name} from LaunchServices")
            unregister(bundle)
        except BaseException as error:
            if interrupted is None:
                interrupted = error
    if interrupted is not None:
        raise interrupted

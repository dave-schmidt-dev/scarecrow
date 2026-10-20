"""Strict signature check for the Mac test host the native gate builds.

The gate's Mac host is signed exactly as the installed app is, so a signing
regression (such as a requirement that an embedded framework cannot satisfy)
fails here instead of first surfacing in ``install_mac_app.sh``.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path

Runner = Callable[..., subprocess.CompletedProcess[str]]


def verify_mac_host_signature(app: Path, *, runner: Runner = subprocess.run) -> None:
    """Raise ``SystemExit`` unless ``app`` passes ``codesign --verify --deep --strict``.

    Args:
        app: The built ``ScarecrowMac.app`` test host.
        runner: Injection point for tests; defaults to ``subprocess.run``.
    """
    if not app.is_dir():
        raise SystemExit(f"native gate SIGNATURE_MISSING: no Mac host at {app}")
    result = runner(
        ["codesign", "--verify", "--deep", "--strict", str(app)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        reason = detail[-1] if detail else f"exit {result.returncode}"
        raise SystemExit(f"native gate SIGNATURE_INVALID: {app.name}: {reason}")

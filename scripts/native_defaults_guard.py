"""Fail the native Mac lane when a test leaks keys into the app's defaults.

The Mac unit tests run inside the app host, so ``UserDefaults.standard`` is the
installed app's preferences domain. A test that builds a keychain with a
``com.zerodelta.scarecrow.tests.<id>`` service and the standard defaults leaves
an ``<service>.install-generation`` key behind on every run. The gate counts
those keys before and after the lane and fails when the count rises, whether or
not the lane itself failed. ``defaults`` is looked up on ``PATH`` so tests can
substitute a fake command.
"""

from __future__ import annotations

import contextlib
import plistlib
import subprocess
import sys
from collections.abc import Iterator

APP_DOMAIN = "com.zerodelta.scarecrow.mac"
TEST_KEY_PREFIX = "com.zerodelta.scarecrow.tests."
DEFAULTS_TIMEOUT_SECONDS = 30.0


class DefaultsGuardError(SystemExit):
    """A guard failure; as a ``SystemExit`` it prints its message and exits 1."""


def run_defaults(*args: str) -> bytes:
    """Run ``defaults <args>`` and return its stdout.

    Raises:
        DefaultsGuardError: The command is missing, times out or exits non-zero.
    """
    command = ["defaults", *args]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            timeout=DEFAULTS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise DefaultsGuardError(
            f"defaults guard: {' '.join(command)} failed: {error}"
        ) from error
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise DefaultsGuardError(
            f"defaults guard: {' '.join(command)} exited {result.returncode}: {detail}"
        )
    return result.stdout


def export_domain(domain: str = APP_DOMAIN) -> bytes:
    """Return the raw plist that ``defaults export <domain> -`` prints."""
    return run_defaults("export", domain, "-")


def parse_domain(raw: bytes) -> dict[str, object]:
    """Parse an exported defaults plist into its top-level dictionary."""
    try:
        parsed = plistlib.loads(raw)
    except (plistlib.InvalidFileException, ValueError) as error:
        raise DefaultsGuardError(
            f"defaults guard: export is not a plist: {error}"
        ) from error
    if not isinstance(parsed, dict):
        raise DefaultsGuardError("defaults guard: export is not a dictionary plist")
    return parsed


def count_test_keys(domain: str = APP_DOMAIN) -> int:
    """Count the keys in ``domain`` that start with the test-key prefix."""
    return sum(
        1
        for key in parse_domain(export_domain(domain))
        if key.startswith(TEST_KEY_PREFIX)
    )


def _progress(message: str) -> None:
    print(f"[native-gate] {message}", file=sys.stderr, flush=True)


def require_no_new_test_keys(before: int, domain: str = APP_DOMAIN) -> int:
    """Fail when ``domain`` holds more test keys than ``before``.

    Returns:
        The change in the test-key count (zero or negative when the guard passes).

    Raises:
        DefaultsGuardError: The count rose; the message names the delta.
    """
    after = count_test_keys(domain)
    delta = after - before
    if delta > 0:
        raise DefaultsGuardError(
            f"defaults guard: the Mac lane leaked test keys into {domain}: "
            f"delta={delta} ({before} -> {after}). Give each test an isolated "
            "UserDefaults(suiteName:) and remove it in teardown; "
            "scripts/clean_leaked_test_defaults.py removes the old keys."
        )
    _progress(f"defaults guard: no new test keys in {domain} ({before} -> {after})")
    return delta


@contextlib.contextmanager
def no_new_test_keys(domain: str = APP_DOMAIN) -> Iterator[None]:
    """Count test keys before the body and check them after it, however it ends.

    A body that completes fails exactly as ``require_no_new_test_keys`` does. A
    body that raises has its own exception re-raised unchanged; a rise in the
    count (or an unreadable domain) is reported on stderr instead, so a failing
    lane can neither hide a leak nor be hidden by it.
    """
    before = count_test_keys(domain)
    try:
        yield
    except BaseException:
        try:
            require_no_new_test_keys(before, domain)
        except BaseException as guard_error:
            _progress(
                "defaults guard also failed after the lane failed; preserving "
                f"original failure: {str(guard_error) or type(guard_error).__name__}"
            )
        raise
    require_no_new_test_keys(before, domain)

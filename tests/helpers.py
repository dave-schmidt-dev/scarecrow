"""Shared test helpers — importable by any test module."""

from __future__ import annotations

import asyncio
import functools
import math
import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]


def _mock_sys_capture() -> MagicMock:
    """Return a mock SystemAudioCapture that doesn't touch hardware."""
    mock = MagicMock()
    mock.is_recording = True
    mock.is_paused = False
    mock.peak_level = 0.0
    mock.rms_level = 0.0
    mock.buffer_seconds = 0.0
    # INV-6 surfacing properties — real SystemAudioCapture returns bool/int here,
    # so mirror _mock_recorder's _disk_write_failed default and avoid MagicMock
    # attributes leaking into _check_recorder_warnings' `frames_dropped > 0`.
    mock.disk_write_failed = False
    mock.frames_dropped = 0
    mock.start.return_value = None
    mock.stop.return_value = None
    mock.pause.return_value = None
    mock.resume.return_value = None
    mock.drain_to_silence.return_value = None
    mock.drain_buffer.return_value = None
    # B1.3: pause_drain/_boundary_drain_unconditional/_boundary_drain_checked
    # now drain sys via drain_buffer_with_energies() instead of drain_buffer()
    # (flush_final's sys flush is the one deliberate exception — still
    # drain_buffer(), see batching.py). Default to "no buffered audio" so
    # tests that don't specifically exercise the B1.3 gate behave exactly as
    # they did when these sites called drain_buffer() — a bare MagicMock
    # auto-attribute would otherwise return a truthy, non-unpackable Mock and
    # crash _sys_gate_helper's callers.
    mock.drain_buffer_with_energies.return_value = None
    mock.is_durably_closed = True
    return mock


def _mock_recorder() -> MagicMock:
    """Return a mock AudioRecorder that doesn't touch hardware."""
    mock = MagicMock()
    mock.is_recording = True
    mock.is_paused = False
    mock.peak_level = 0.0
    mock.seconds_since_last_callback = 0.0
    mock.buffer_seconds = 0.0
    mock._last_warning = None
    mock._disk_write_failed = False
    mock.default_device_changed = False
    # _check_device_loss liveness surface — default "healthy" so tests not
    # exercising that watchdog aren't affected (mirrors _mock_sys_capture's
    # is_alive/has_received_callback/_start_monotonic defaults).
    mock.has_received_callback = True
    mock._start_monotonic = 0.0
    # #34 fast-detect surface — default "not dead" for the same reason: a
    # bare MagicMock auto-vivifies `.is_stream_dead` as a truthy child Mock,
    # which would defeat _check_device_loss's `and not stream_dead` guards
    # and force an unwanted restart in every test that doesn't set this
    # explicitly.
    mock.is_stream_dead = False
    # #37 fast-detect surface — default "positively active" so tests not
    # exercising the callback_stalled branch aren't affected. Combined with
    # the seconds_since_last_callback=0.0 default above (< _CALLBACK_STALL_
    # THRESHOLD), callback_stalled stays False by default regardless.
    mock.is_stream_active = True
    mock.start.return_value = None
    mock.stop.return_value = MagicMock()
    mock.drain_to_silence.return_value = None
    mock.drain_buffer.return_value = None
    # A1.3: pause_drain/_boundary_drain_unconditional/_boundary_drain_checked
    # now drain mic via drain_buffer_with_energies() instead of drain_buffer()
    # too (mirrors B1.3's identical sys fix above — flush_final's mic flush
    # is the one deliberate exception, still drain_buffer(), see
    # batching.py). Default to "no buffered audio" so tests that don't
    # specifically exercise the A1.3 gate behave exactly as they did when
    # these sites called drain_buffer() — a bare MagicMock auto-attribute
    # would otherwise return a truthy, non-unpackable Mock and crash
    # _mic_abs_floor_gate_helper's callers.
    mock.drain_buffer_with_energies.return_value = None
    return mock


def _read_jsonl(path) -> list[dict]:
    """Read a JSONL file and return a list of dicts."""
    import json

    lines = path.read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(line) for line in lines]


def timeout_scale() -> float:
    """Return the ``SCARECROW_TEST_TIMEOUT_SCALE`` multiplier (default 1).

    Raises:
        ValueError: The variable is set but is not a positive finite number.
    """
    raw = os.environ.get("SCARECROW_TEST_TIMEOUT_SCALE", "").strip()
    if not raw:
        return 1.0
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"SCARECROW_TEST_TIMEOUT_SCALE must be positive: {raw!r}")
    return value


def wait_until[T](
    predicate: Callable[[], T],
    timeout: float = 2.0,
    *,
    interval: float = 0.005,
    message: str = "timed out",
) -> T:
    """Poll ``predicate`` until it returns a truthy value, and return that value.

    The deadline is ``timeout`` times :func:`timeout_scale`, so a loaded host can
    stretch every wait at once instead of each test growing its own margin.

    Raises:
        AssertionError: ``predicate`` stayed falsy past the scaled deadline.
    """
    limit = timeout * timeout_scale()
    deadline = time.monotonic() + limit
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"{message} (after {limit:g}s)")
        time.sleep(interval)


async def wait_until_async[T](
    predicate: Callable[[], T],
    timeout: float = 2.0,
    *,
    interval: float = 0.005,
    message: str = "timed out",
) -> T:
    """:func:`wait_until` for event-loop tests: yields to the loop between polls."""
    limit = timeout * timeout_scale()
    deadline = time.monotonic() + limit
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"{message} (after {limit:g}s)")
        await asyncio.sleep(interval)


# macOS ``sun_path`` holds 104 bytes including the terminating NUL.
AF_UNIX_PATH_MAX = 104


def short_socket_dir(prefix: str = "scs-", *, name_budget: int = 56) -> Path:
    """Create a private directory whose socket paths fit the AF_UNIX limit.

    Candidates are tried in order: the runner's per-run scratch (removed with
    the run), the per-user temp directory, then ``/tmp``. The first one where
    ``<dir>/<prefix>XXXXXXXX/<name of name_budget bytes>`` stays under
    :data:`AF_UNIX_PATH_MAX` wins, so a sandbox that forbids ``/tmp`` still
    works whenever its own temp path is short enough. The directory is mode
    0700 and owned by this user, as the bridge requires. The caller removes it.

    Raises:
        RuntimeError: No candidate is short enough and writable.
    """
    candidates = (
        os.environ.get("SCARECROW_TEST_SCRATCH", ""),
        tempfile.gettempdir(),
        "/tmp",
    )
    for base in candidates:
        if not base or not os.path.isdir(base) or not os.access(base, os.W_OK):
            continue
        # mkdtemp appends eight random characters to the prefix.
        projected = os.path.join(base, prefix + "x" * 8, "x" * name_budget)
        if len(os.fsencode(projected)) < AF_UNIX_PATH_MAX:
            return Path(tempfile.mkdtemp(prefix=prefix, dir=base))
    raise RuntimeError(
        f"no writable directory leaves {name_budget} bytes for a socket name"
    )


@functools.cache
def suite_test_files() -> tuple[str, ...]:
    """Return the files ``scripts/run_test_suite.sh`` runs, as the runner lists them.

    Asks the runner itself (``SCARECROW_TEST_LIST=1``) so discovery and its
    excludes file have exactly one implementation.
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("SCARECROW_TEST_") and key != "SCARECROW_PYTEST_REPORT"
    }
    env["SCARECROW_TEST_LIST"] = "1"
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/run_test_suite.sh")],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return tuple(line for line in result.stdout.splitlines() if line)

"""Bridge log file path and handler configuration."""

from __future__ import annotations

import contextlib
import logging
import logging.handlers
import os
from pathlib import Path

from scarecrow.log_format import SlowWarningLimiter, UtcIsoFormatter

log = logging.getLogger("scarecrow.native_bridge")

#: Loggers recorded at INFO without ``--debug``: bridge lifecycle and the
#: native runtime's command handling, the evidence a stuck Start needs.
INFO_LOGGERS = ("scarecrow.native_bridge", "scarecrow.native_runtime")

_STARTUP_PHASES = frozenset(
    {
        "bridge_log_configuring",
        "supervisor_worker_launch",
        "worker_permission_repair",
        "worker_runtime_recovery",
        "worker_socket_bind",
        "worker_socket_bound",
    }
)


def _emit_startup_phase(phase: object) -> bool:
    """Write one allowlisted, content-free startup phase to inherited stderr."""
    if not isinstance(phase, str) or phase not in _STARTUP_PHASES:
        return False
    try:
        os.write(2, f"SCARECROW_STARTUP phase={phase}\n".encode("ascii"))
    except OSError:
        # Startup diagnostics must never turn a closed pipe into a startup error.
        return False
    return True


def _rotation_limits(*, debug: bool) -> tuple[int, int]:
    """``(maxBytes, backupCount)`` for the bridge log.

    A debug recording logs per-drain and per-result lines, so it keeps
    8 MiB x 3 to cover a whole meeting; normal runs keep 1 MiB x 2.
    """
    return (8 * 1_048_576, 3) if debug else (1_048_576, 2)


def _bridge_log_path(*, worker: bool) -> Path:
    """Project-local log for one bridge process.

    Supervisor and worker are separate processes; two ``RotatingFileHandler``s
    on one path race on rotation and interleave a truncated file, so each gets
    its own name.
    """
    name = "scarecrow-bridge.log" if worker else "scarecrow-bridge-supervisor.log"
    return Path(__file__).resolve().parent.parent.parent / ".logs" / name


def _configure_bridge_logging(*, worker: bool, debug: bool) -> Path | None:
    """Give the bridge a log file. Without this it has none at all.

    The Mac app routes this process's stderr to ``/dev/null``, so before this
    existed every Python-side warning the app produced — including which AEC
    failure branch fired — was unrecoverable, and the attended ``--debug``
    hardware gate had nothing to inspect. WARNING and above are always
    recorded, plus INFO from the bridge and runtime loggers (the lifecycle
    evidence a failed start needs); ``--debug`` (or ``SCARECROW_DEBUG``) adds
    everything else. Lines use the shared UTC format in
    :mod:`scarecrow.log_format`, tagged ``worker:<pid>`` or
    ``supervisor:<pid>``. Outside debug, repeated ``Slow …`` timing warnings
    are held to one per minute per message so they cannot rotate real evidence
    out; the lines kept are marked as sampled. Debug keeps every event, since
    its larger rotation exists for exactly the analysis sampling would skew.
    """
    path = _bridge_log_path(worker=worker)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(path.parent, 0o700)
        max_bytes, backups = _rotation_limits(debug=debug)
        handler = logging.handlers.RotatingFileHandler(
            str(path), maxBytes=max_bytes, backupCount=backups
        )
    except OSError:
        # A read-only or unwritable location must not stop the bridge from
        # serving; it only costs diagnostics.
        return None
    handler.setFormatter(UtcIsoFormatter("worker" if worker else "supervisor"))
    if not debug:
        handler.addFilter(SlowWarningLimiter())
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.WARNING,
        handlers=[handler],
        force=True,
    )
    # Child loggers below the root's WARNING still reach its handler:
    # propagation checks only the emitting logger's own level. Debug resets
    # them so they inherit the root's DEBUG again.
    for name in INFO_LOGGERS:
        logging.getLogger(name).setLevel(logging.NOTSET if debug else logging.INFO)
    # chmod after the handler opens the file: it can capture paths and stack
    # traces even with content scrubbed elsewhere.
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)
    return path


def _debug_requested(argv_debug: bool) -> bool:
    """``--debug`` on the command line, or ``SCARECROW_DEBUG`` in the env.

    The Mac app has no command line of its own for the bridge but forwards its
    ambient environment, so the variable is the only channel a GUI launch has.
    """
    if argv_debug:
        return True
    value = os.environ.get("SCARECROW_DEBUG", "").strip().lower()
    # Same falsey vocabulary as config.py's boolean variables, minus the raise:
    # an unparsable value here costs log verbosity, not a bridge that refuses
    # to serve.
    return value not in ("", "0", "false", "no", "off")

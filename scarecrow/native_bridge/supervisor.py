"""BridgeSupervisor worker respawn loop and the process entry point."""

from __future__ import annotations

import argparse
import contextlib
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO

from .framing import (
    DEFAULT_RESTART_LIMIT,
    DEFAULT_RESTART_WINDOW,
    default_socket_path,
)
from .logging_setup import (
    _configure_bridge_logging,
    _debug_requested,
    _emit_startup_phase,
    log,
)
from .server import NativeBridgeServer

# Allow the existing capture terminal budget plus process-cleanup margin.
_WORKER_STOP_GRACE = 32.0
# The worker process exits after its last close, which would cut off a teardown
# still running on another thread. Stays below the stop grace above.
WORKER_EXIT_WAIT_TIMEOUT = 30.0


def _restrict_recording_permissions(recordings_dir: Path) -> None:
    """Restrict existing root/library metadata without following final symlinks.

    Schema-independent permission repair never reads or rewrites library bytes,
    creates missing paths, or walks historical sessions. Failures are visible
    while preserving the original best-effort startup behavior.
    """
    try:
        root_fd = os.open(recordings_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    except OSError:
        log.warning("Could not restrict recordings root permissions")
        return
    try:
        try:
            os.fchmod(root_fd, 0o700)
        except OSError:
            log.warning("Could not restrict recordings root permissions")
        try:
            library_fd = os.open(
                "known_speakers.json",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=root_fd,
            )
        except FileNotFoundError:
            return
        except OSError:
            log.warning("Could not restrict speaker library permissions")
            return
        try:
            if not stat.S_ISREG(os.fstat(library_fd).st_mode):
                log.warning("Could not restrict nonregular speaker library permissions")
                return
            os.fchmod(library_fd, 0o600)
        except OSError:
            log.warning("Could not restrict speaker library permissions")
        finally:
            os.close(library_fd)
    finally:
        os.close(root_fd)


@contextlib.contextmanager
def _termination_signals():
    """Route terminal signals through existing cleanup without interrupting it."""
    requested = False

    def cleaning_up():
        nonlocal requested
        requested = True

    def terminate(_signum, _frame):
        if not requested:
            cleaning_up()
            raise KeyboardInterrupt

    previous = {}
    try:
        if threading.current_thread() is threading.main_thread():
            for name in ("SIGTERM", "SIGHUP"):
                termination = getattr(signal, name, None)
                if termination is not None:
                    prior = signal.getsignal(termination)
                    signal.signal(termination, terminate)
                    previous[termination] = prior
        yield cleaning_up
    finally:
        for termination, prior in previous.items():
            signal.signal(termination, prior)


class BridgeSupervisor:
    """Bounded child-process supervisor used outside a terminal shell."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        max_restarts: int = DEFAULT_RESTART_LIMIT,
        restart_window: float = DEFAULT_RESTART_WINDOW,
        backoff: float = 0.2,
        env: Mapping[str, str] | None = None,
        process_factory: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
        stdin_payload: bytes | None = None,
    ) -> None:
        if max_restarts < 0:
            raise ValueError("max_restarts must be non-negative")
        self.command = list(command)
        self.max_restarts = max_restarts
        self.restart_window = max(0.0, restart_window)
        self.backoff = max(0.0, backoff)
        self.env = dict(env) if env is not None else None
        self._process_factory = process_factory
        self._stdin_payload = stdin_payload
        self._stop = threading.Event()
        self.process: subprocess.Popen[Any] | None = None
        self.restart_count = 0

    def stop(self) -> None:
        self._stop.set()
        process = self.process
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=_WORKER_STOP_GRACE)
            except subprocess.TimeoutExpired:
                log.warning("forcing worker termination after graceful-stop deadline")
                process.kill()
                process.wait(timeout=2.0)

    def run(self) -> int:
        started: list[float] = []
        while not self._stop.is_set():
            try:
                _emit_startup_phase("supervisor_worker_launch")
                self.process = self._process_factory(
                    self.command,
                    env=self.env,
                    stdin=(
                        subprocess.DEVNULL
                        if self._stdin_payload is None
                        else subprocess.PIPE
                    ),
                    close_fds=True,
                )
            except OSError:
                # The command/environment can contain private paths; log only
                # the bounded lifecycle outcome, never child output or args.
                result = 127
                log.warning("bridge worker launch failed exit_status=%d", result)
            else:
                if self._stdin_payload is not None:
                    _deliver_stdin(self.process, self._stdin_payload)
                result = self.process.wait()
            if self._stop.is_set() or result == 0:
                return int(result or 0)
            log.warning(
                "bridge worker exited unexpectedly exit_status=%d restart_attempt=%d",
                result,
                self.restart_count + 1,
            )
            now = time.monotonic()
            started = [stamp for stamp in started if now - stamp <= self.restart_window]
            if len(started) >= self.max_restarts:
                log.error(
                    "bridge worker restart exhausted exit_status=%d restarts=%d",
                    result,
                    self.restart_count,
                )
                return int(result)
            started.append(now)
            self.restart_count += 1
            log.warning(
                "bridge worker restart scheduled attempt=%d", self.restart_count
            )
            if self._stop.wait(self.backoff * self.restart_count):
                return 0
        return 0


# The ownership token arrives as one line on stdin. Same-user processes can
# read another process's argv and initial environment (KERN_PROCARGS2), but
# not the contents of a pipe it inherited.
_OWNER_TOKEN_STDIN = "--owner-token-stdin"
_MAX_OWNER_TOKEN_BYTES = 1024
_EX_CONFIG = 78


def _read_owner_token(stream: BinaryIO) -> str | None:
    """Read the one-line ownership token its launcher wrote to ``stream``."""
    line = stream.readline(_MAX_OWNER_TOKEN_BYTES + 1)
    if len(line) > _MAX_OWNER_TOKEN_BYTES:
        return None
    return line.decode("utf-8", "replace").strip() or None


def _deliver_stdin(process: subprocess.Popen[Any], payload: bytes) -> None:
    """Write ``payload`` to a just-launched worker's stdin pipe, then close it."""
    pipe = process.stdin
    if pipe is None:
        return
    try:
        pipe.write(payload)
        pipe.flush()
    except OSError:
        # The worker already exited; ``wait`` reports its status.
        pass
    finally:
        with contextlib.suppress(OSError):
            pipe.close()


def _worker_command(
    socket_path: Path,
    *,
    owner_pids: Sequence[int] = (),
    owner_token_stdin: bool = False,
    debug: bool = False,
) -> list[str]:
    command = [
        sys.executable,
        "-m",
        "scarecrow.native_bridge",
        "--worker",
        "--socket",
        str(socket_path),
    ]
    for pid in owner_pids:
        command.extend(("--owner-pid", str(pid)))
    if owner_token_stdin:
        command.append(_OWNER_TOKEN_STDIN)
    if debug:
        command.append("--debug")
    return command


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scarecrow native bridge")
    parser.add_argument("--socket", type=Path, default=None)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--max-restarts", type=int, default=DEFAULT_RESTART_LIMIT)
    parser.add_argument("--owner-pid", action="append", type=int, default=[])
    parser.add_argument(_OWNER_TOKEN_STDIN, action="store_true")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)
    debug = _debug_requested(args.debug)
    _emit_startup_phase("bridge_log_configuring")
    _configure_bridge_logging(worker=args.worker, debug=debug)
    owner_token: str | None = None
    if args.owner_token_stdin:
        owner_token = _read_owner_token(sys.stdin.buffer)
        if owner_token is None:
            log.error("bridge owner token was not delivered on stdin")
            return _EX_CONFIG
    socket_path = args.socket or default_socket_path()
    owner_pids = list(args.owner_pid)
    app_pid: int | None = None
    with contextlib.suppress(ValueError):
        app_pid = int(os.environ.get("SCARECROW_BRIDGE_OWNER_PID", ""))
    if not owner_pids and app_pid is not None:
        owner_pids.append(app_pid)
    if args.worker:
        from scarecrow.config import config

        _emit_startup_phase("worker_permission_repair")
        _restrict_recording_permissions(config.DEFAULT_RECORDINGS_DIR)
        _emit_startup_phase("worker_runtime_recovery")
        # Phone-import admission is Mac-driven through phone_import_* bridge
        # commands into the shared imported processor. Do not start a second
        # index watcher or diarization owner here.
        server = NativeBridgeServer(
            socket_path,
            owner_token=owner_token,
            owner_pids=owner_pids,
            peer_pid=app_pid,
        )
        signaled = False
        failed = False
        with _termination_signals() as cleaning_up:
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                signaled = True
            except Exception:
                failed = True
                log.exception("bridge worker serve loop failed")
            finally:
                cleaning_up()
                try:
                    server.close(wait_timeout=WORKER_EXIT_WAIT_TIMEOUT)
                except Exception:
                    failed = True
                    log.exception("bridge worker shutdown failed")
        # A signal or an owner-gone shutdown is a normal stop: exiting nonzero
        # would make the supervisor restart a worker nobody wants.
        if signaled or getattr(server, "owner_exited", False):
            return 0
        return 1 if failed else 0
    supervisor = BridgeSupervisor(
        _worker_command(
            socket_path,
            owner_pids=[*owner_pids, os.getpid()],
            owner_token_stdin=owner_token is not None,
            debug=debug,
        ),
        max_restarts=args.max_restarts,
        env={
            **os.environ,
            "SCARECROW_BRIDGE_SOCKET": str(socket_path),
            "PYTHONUNBUFFERED": "1",
        },
        stdin_payload=None if owner_token is None else f"{owner_token}\n".encode(),
    )
    with _termination_signals() as cleaning_up:
        try:
            return supervisor.run()
        except KeyboardInterrupt:
            cleaning_up()
            supervisor.stop()
            return 0

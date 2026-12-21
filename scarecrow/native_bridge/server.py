"""NativeBridgeServer, composed: construction, accept/start/stop lifecycle, shutdown."""

from __future__ import annotations

import contextlib
import os
import socket
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from types import TracebackType

from scarecrow.capture_executor.capture_health import default_health_path
from scarecrow.decision_runtime import DurableDecisionAdapter
from scarecrow.native_runtime import RuntimeCoordinator, ScarecrowHeadlessCaptureOwner
from scarecrow.native_runtime.audio_compaction_trigger import (
    schedule_launch_compaction_repair,
)
from scarecrow.native_runtime.component_configuration import (
    production_component_configuration,
)
from scarecrow.runtime_protocol import (
    RuntimeEvent,
)

from . import framing
from .connection import ConnectionMixin
from .framing import (
    DEFAULT_CLIENT_IDLE_TIMEOUT,
    DEFAULT_HANDSHAKE_TIMEOUT,
    DEFAULT_OUTBOUND_CAPACITY,
    MAX_FRAME_BYTES,
    _process_is_alive,
    default_socket_path,
)
from .logging_setup import _emit_startup_phase, log
from .transport_guards import (
    open_private_directory,
    read_peer_credentials,
    secure_bound_socket,
)
from .writer import _SocketWriter


class NativeBridgeServer(ConnectionMixin):
    """Serve one native client at a time over a private Unix socket."""

    def __init__(
        self,
        socket_path: Path | str | None = None,
        *,
        runtime: RuntimeCoordinator | None = None,
        runtime_factory: Callable[
            [Callable[[RuntimeEvent], object]], RuntimeCoordinator
        ]
        | None = None,
        max_frame_bytes: int = MAX_FRAME_BYTES,
        outbound_capacity: int = DEFAULT_OUTBOUND_CAPACITY,
        handshake_timeout: float = DEFAULT_HANDSHAKE_TIMEOUT,
        idle_timeout: float = DEFAULT_CLIENT_IDLE_TIMEOUT,
        owner_token: str | None = None,
        owner_pids: Sequence[int] = (),
        process_is_alive: Callable[[int], bool] = _process_is_alive,
        peer_pid: int | None = None,
        peer_credentials: Callable[
            [socket.socket], tuple[int, int]
        ] = read_peer_credentials,
    ) -> None:
        self.socket_path = (
            Path(socket_path) if socket_path is not None else default_socket_path()
        )
        self.max_frame_bytes = max_frame_bytes
        self.outbound_capacity = outbound_capacity
        self.handshake_timeout = handshake_timeout
        self.idle_timeout = idle_timeout
        self.owner_token = owner_token
        self.owner_pids = tuple(pid for pid in owner_pids if pid > 1)
        self._process_is_alive = process_is_alive
        # Accepted peers must be this user and, when set, this exact process.
        self.peer_pid = peer_pid if peer_pid is not None and peer_pid > 1 else None
        self._peer_credentials = peer_credentials
        self._runtime_factory = runtime_factory
        # Transport and shutdown state exist before any runtime is built: a
        # runtime factory can emit events into _on_runtime_event.
        self._stop = threading.Event()
        self._server: socket.socket | None = None
        self._connection: socket.socket | None = None
        self._writer: _SocketWriter | None = None
        self._client_lock = threading.Lock()
        self._version: int | None = None
        self._owner_watchdog: threading.Thread | None = None
        # Set by the owner watchdog before it closes the server, so the worker
        # entry point can tell an owner-gone shutdown from a failure.
        self.owner_exited = False
        self._stop_finalizing = threading.Event()
        # ``stop`` only ends transport service.  ``close`` owns the terminal
        # runtime/writer/path teardown below, and concurrent callers either
        # observe that completed teardown or the same explicit cleanup error.
        self._shutdown_condition = threading.Condition(threading.RLock())
        self._shutdown_in_progress = False
        self._shutdown_owner: int | None = None
        self._shutdown_generation = 0
        self._shutdown_error: BaseException | None = None
        self._runtime_shutdown = False
        self._fully_stopped = False
        self._serving_thread: int | None = None
        if runtime is not None:
            self.runtime = runtime
            bind_event_sink = getattr(self.runtime, "bind_event_sink", None)
            if callable(bind_event_sink):
                bind_event_sink(self._on_runtime_event)
        elif runtime_factory is not None:
            self.runtime = runtime_factory(self._on_runtime_event)
        else:
            # The production bridge owns real capture.  A NullCaptureOwner is
            # reserved for protocol tests/status-only clients; using it here
            # would make a successful START response lie about recording.
            readiness, settings, processing_owner = production_component_configuration()
            self.runtime = RuntimeCoordinator(
                capture=ScarecrowHeadlessCaptureOwner(
                    health_path=default_health_path()
                ),
                decision_adapter=DurableDecisionAdapter(),
                event_sink=self._on_runtime_event,
                owner_id="native-bridge",
                readiness_service=readiness,
                component_settings_store=settings,
                component_processing_owner=processing_owner,
            )

    @property
    def endpoint(self) -> str:
        return str(self.socket_path)

    @property
    def running(self) -> bool:
        return not self._stop.is_set()

    @property
    def stopped(self) -> bool:
        """Whether terminal teardown, including endpoint removal, completed."""
        with self._shutdown_condition:
            return self._fully_stopped

    def start(self) -> None:
        """Bind the endpoint with owner-only permissions."""
        with self._shutdown_condition:
            if self._stop.is_set():
                raise RuntimeError("bridge cannot start after shutdown begins")
            if self._server is not None:
                return
            directory = self.socket_path.parent
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            dir_fd = open_private_directory(directory)
            try:
                self._bind(directory, dir_fd)
            finally:
                os.close(dir_fd)
            try:
                schedule_launch_compaction_repair(self.runtime)
            except Exception:
                log.debug("Could not schedule launch audio compression", exc_info=True)

    def _bind(self, directory: Path, dir_fd: int) -> None:
        name = self.socket_path.name
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=dir_fd)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            _emit_startup_phase("worker_socket_bind")
            server.bind(str(self.socket_path))
            secure_bound_socket(dir_fd, directory, name)
            server.listen(1)
            server.settimeout(0.5)
            if self._stop.is_set():
                raise RuntimeError("bridge cannot start after shutdown begins")
            self._server = server
            _emit_startup_phase("worker_socket_bound")
            if self.owner_pids:
                watchdog = threading.Thread(
                    target=self._watch_owners,
                    name="scarecrow-bridge-owner-watchdog",
                    daemon=True,
                )
                watchdog.start()
                self._owner_watchdog = watchdog
        except Exception:
            if self._server is server:
                self._server = None
            server.close()
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=dir_fd)
            raise

    def stop(self) -> None:
        """Request transport shutdown without claiming terminal cleanup.

        ``running`` becomes false immediately, but :attr:`stopped` remains
        false until ``close`` has shut down the runtime and removed the socket.
        """
        self._stop.set()
        with self._shutdown_condition:
            connection = self._connection
            server = self._server
        if connection is not None:
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
        if server is not None:
            with contextlib.suppress(OSError):
                server.close()

    def close(self, *, wait_timeout: float | None = None) -> None:
        """Perform one serialized terminal teardown.

        Args:
            wait_timeout: Seconds to wait for a teardown another thread owns.
                Defaults to ``framing.SHUTDOWN_WAIT_TIMEOUT``.

        A caller on the serving, writer, or owner-watchdog thread must never
        wait for a teardown it can itself unblock.  Those callers request the
        shutdown and return when another owner is already finalizing it.
        """
        self.stop()
        caller = threading.get_ident()
        with self._shutdown_condition:
            observed_generation = self._shutdown_generation
            if wait_timeout is None:
                wait_timeout = framing.SHUTDOWN_WAIT_TIMEOUT
            wait_deadline = time.monotonic() + wait_timeout
            while self._shutdown_in_progress:
                if self._shutdown_owner == caller or self._is_lifecycle_thread_locked():
                    return
                remaining = wait_deadline - time.monotonic()
                if remaining <= 0 or not self._shutdown_condition.wait(
                    timeout=remaining
                ):
                    raise TimeoutError(
                        "bridge shutdown did not complete before the deadline"
                    )
            if self._fully_stopped:
                return
            if (
                self._shutdown_generation != observed_generation
                and self._shutdown_error is not None
            ):
                raise self._shutdown_error
            if self._needs_async_shutdown_locked():
                self._shutdown_in_progress = True
                self._shutdown_owner = None
                shutdown_thread = threading.Thread(
                    target=self._finish_shutdown_from_lifecycle,
                    name="scarecrow-bridge-close",
                    daemon=True,
                )
                try:
                    shutdown_thread.start()
                except BaseException as exc:
                    self._shutdown_error = exc
                    self._shutdown_generation += 1
                    self._shutdown_in_progress = False
                    self._shutdown_owner = None
                    self._shutdown_condition.notify_all()
                    raise
                return
            self._shutdown_in_progress = True
            self._shutdown_owner = caller
            self._shutdown_error = None

        self._finish_shutdown()

    def _finish_shutdown_from_lifecycle(self) -> None:
        """Run terminal teardown asynchronously for a lifecycle caller."""
        try:
            self._finish_shutdown()
        except BaseException:
            # The original lifecycle caller cannot receive an asynchronous
            # cleanup failure; it remains visible to a later close caller and
            # is already logged by ``_finish_shutdown``.
            return

    def _finish_shutdown(self) -> None:
        """Finish a close claimed by :meth:`close` and wake waiting callers."""
        with self._shutdown_condition:
            self._shutdown_owner = threading.get_ident()
        try:
            # Runtime shutdown owns capture/writer lifecycle and must finish
            # before the bridge writer and discovery endpoint are released.
            with self._shutdown_condition:
                runtime_shutdown = self._runtime_shutdown
            if not runtime_shutdown:
                self.runtime.shutdown()
                with self._shutdown_condition:
                    self._runtime_shutdown = True
            with self._shutdown_condition:
                writer = self._writer
                connection = self._connection
            if writer is not None:
                writer.close()
                with self._shutdown_condition:
                    if self._writer is writer:
                        self._writer = None
            if connection is not None:
                with contextlib.suppress(OSError):
                    connection.close()
            try:
                self.socket_path.unlink(missing_ok=True)
            except OSError as exc:
                log.error(
                    "could not remove bridge socket %s: %s", self.socket_path, exc
                )
                raise
        except BaseException as exc:
            log.error("bridge terminal cleanup failed: %s", exc)
            with self._shutdown_condition:
                self._shutdown_error = exc
                self._shutdown_generation += 1
                self._shutdown_in_progress = False
                self._shutdown_owner = None
                self._shutdown_condition.notify_all()
            raise
        else:
            with self._shutdown_condition:
                self._server = None
                self._connection = None
                self._fully_stopped = True
                self._shutdown_generation += 1
                self._shutdown_in_progress = False
                self._shutdown_owner = None
                self._shutdown_condition.notify_all()

    def _is_lifecycle_thread_locked(self) -> bool:
        """Return whether waiting here could deadlock bridge teardown."""
        current = threading.current_thread()
        return (
            self._serving_thread == threading.get_ident()
            or self._owner_watchdog is current
            or (self._writer is not None and self._writer.runs_on_current_thread())
        )

    def _needs_async_shutdown_locked(self) -> bool:
        """Return whether terminal teardown must leave the current thread."""
        return self._writer is not None and self._writer.runs_on_current_thread()

    def _watch_owners(self) -> None:
        while not self._stop.wait(0.25):
            if not all(self._process_is_alive(pid) for pid in self.owner_pids):
                self.owner_exited = True
                try:
                    self.close()
                except Exception:
                    log.exception("bridge owner-exit shutdown failed")
                return

    def __enter__(self) -> NativeBridgeServer:
        self.start()
        return self

    def __exit__(
        self,
        _type: type[BaseException] | None,
        _value: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.close()

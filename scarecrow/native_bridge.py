"""Versioned bidirectional Unix-socket bridge for the headless runtime.

The bridge is deliberately a local control plane.  It accepts JSON objects
terminated by newlines, validates a single protocol version, forwards typed
commands to :mod:`scarecrow.native_runtime`, and returns responses plus
bounded live events.  It never reads a terminal, opens an editor, or owns a
second audio writer.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import logging.handlers
import math
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from queue import Empty, Full, Queue
from types import TracebackType
from typing import Any, TypeVar

from scarecrow.decision_runtime import DurableDecisionAdapter
from scarecrow.native_runtime import RuntimeCoordinator, ScarecrowHeadlessCaptureOwner
from scarecrow.runtime_protocol import (
    RUNTIME_PROTOCOL,
    RUNTIME_VERSION,
    CommandName,
    EventName,
    RuntimeEvent,
)

log = logging.getLogger(__name__)


def _bridge_log_path(*, worker: bool) -> Path:
    """Project-local log for one bridge process.

    Supervisor and worker are separate processes; two ``RotatingFileHandler``s
    on one path race on rotation and interleave a truncated file, so each gets
    its own name.
    """
    name = "scarecrow-bridge.log" if worker else "scarecrow-bridge-supervisor.log"
    return Path(__file__).resolve().parent.parent / ".logs" / name


def _configure_bridge_logging(*, worker: bool, debug: bool) -> Path | None:
    """Give the bridge a log file. Without this it has none at all.

    The Mac app routes this process's stderr to ``/dev/null``, so before this
    existed every Python-side warning the app produced — including which AEC
    failure branch fired — was unrecoverable, and the attended ``--debug``
    hardware gate had nothing to inspect. WARNING and above are always
    recorded; ``--debug`` (or ``SCARECROW_DEBUG``) adds the verbose watchdog
    lines. Mirrors ``scarecrow.__main__``'s handler, without importing it:
    that module pulls in the whole TUI stack.
    """
    path = _bridge_log_path(worker=worker)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(path.parent, 0o700)
        handler = logging.handlers.RotatingFileHandler(
            str(path), maxBytes=1_048_576, backupCount=2
        )
    except OSError:
        # A read-only or unwritable location must not stop the bridge from
        # serving; it only costs diagnostics.
        return None
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s")
    )
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.WARNING,
        handlers=[handler],
        force=True,
    )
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


BRIDGE_PROTOCOL = "scarecrow.native.bridge"
BRIDGE_VERSION = RUNTIME_VERSION
MAX_FRAME_BYTES = 256 * 1024
DEFAULT_HANDSHAKE_TIMEOUT = 10.0
DEFAULT_CLIENT_IDLE_TIMEOUT = 30.0
DEFAULT_OUTBOUND_CAPACITY = 256
DEFAULT_RESTART_LIMIT = 3
DEFAULT_RESTART_WINDOW = 60.0
SHUTDOWN_WAIT_TIMEOUT = 1.0
WRITER_JOIN_TIMEOUT = 1.0
METER_SERVICE_INTERVAL = 16

T = TypeVar("T")


class BridgeProtocolError(ValueError):
    """A malformed or incompatible bridge frame."""


def _process_is_alive(pid: int) -> bool:
    """Return whether a specific owner process still exists."""
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def encode_frame(
    message: Mapping[str, object], *, max_bytes: int = MAX_FRAME_BYTES
) -> bytes:
    """Encode one compact, bounded JSON frame."""
    try:
        encoded = (
            json.dumps(
                message, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            ).encode("utf-8")
            + b"\n"
        )
    except (TypeError, ValueError) as exc:
        raise BridgeProtocolError(f"frame is not JSON serializable: {exc}") from exc
    if len(encoded) > max_bytes:
        raise BridgeProtocolError(f"frame exceeds {max_bytes} bytes")
    return encoded


def decode_frame(
    line: bytes | str, *, max_bytes: int = MAX_FRAME_BYTES
) -> dict[str, object]:
    """Decode one newline-delimited JSON object and reject trailing data."""
    raw = line.encode("utf-8") if isinstance(line, str) else line
    if len(raw) > max_bytes:
        raise BridgeProtocolError(f"frame exceeds {max_bytes} bytes")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BridgeProtocolError(f"invalid JSON frame: {exc}") from exc
    if not isinstance(value, dict):
        raise BridgeProtocolError("frame must be a JSON object")
    return value


def default_socket_path(base_dir: Path | None = None) -> Path:
    """Return the private discovery endpoint used by the launcher."""
    configured = os.environ.get("SCARECROW_BRIDGE_SOCKET")
    if configured:
        return Path(configured).expanduser()
    runtime_dir = os.environ.get("SCARECROW_RUNTIME_DIR")
    if runtime_dir:
        return Path(runtime_dir).expanduser() / "native-bridge.sock"
    return (base_dir or Path.cwd()) / ".runtime" / "native-bridge.sock"


def _version_from_hello(message: Mapping[str, object]) -> int:
    protocol = message.get("protocol", message.get("name"))
    if protocol not in {BRIDGE_PROTOCOL, RUNTIME_PROTOCOL, None}:
        raise BridgeProtocolError(f"unsupported protocol: {protocol!r}")
    versions = message.get("versions")
    if versions is None:
        versions = [
            message.get("version", message.get("protocol_version", BRIDGE_VERSION))
        ]
    if not isinstance(versions, list):
        raise BridgeProtocolError("hello versions must be an array")
    candidates = [
        value
        for value in versions
        if isinstance(value, int) and not isinstance(value, bool)
    ]
    if BRIDGE_VERSION not in candidates:
        raise BridgeProtocolError(
            f"no mutually supported protocol version: {candidates!r}"
        )
    return BRIDGE_VERSION


class _SocketWriter:
    """Single outbound writer with a bounded queue."""

    def __init__(self, conn: socket.socket, *, capacity: int) -> None:
        self.conn = conn
        self.queue: Queue[bytes | None] = Queue(maxsize=capacity)
        self.dropped = 0
        self._meter_lock = threading.Lock()
        self._pending_meter: bytes | None = None
        self._meter_received = 0
        self._meter_delivered = 0
        self._meter_coalesced = 0
        self._meter_send_errors = 0
        self._meter_shutdown_dropped = 0
        self._meter_max_mic = 0.0
        self._meter_max_system = 0.0
        self._last_meter_log = time.monotonic()
        self._last_meter_snapshot = (0, 0, 0, 0, 0)
        self._stop = threading.Event()
        self._close_lock = threading.Lock()
        self._thread = threading.Thread(
            target=self._run, name="scarecrow-bridge-writer", daemon=True
        )

    def start(self) -> None:
        with self._close_lock:
            if not self._stop.is_set():
                self._thread.start()

    def send(
        self, message: Mapping[str, object], *, event_name: str | None = None
    ) -> bool:
        if self._stop.is_set():
            return False
        try:
            frame = encode_frame(message)
        except BridgeProtocolError:
            log.exception("failed to encode bridge message")
            return False
        if event_name == EventName.METER.value:
            with self._meter_lock:
                if self._stop.is_set():
                    return False
                self._meter_received += 1
                payload = message.get("payload")
                if isinstance(payload, Mapping):
                    self._meter_max_mic = max(
                        self._meter_max_mic, self._nonzero_level(payload.get("mic"))
                    )
                    self._meter_max_system = max(
                        self._meter_max_system,
                        self._nonzero_level(payload.get("system")),
                    )
                if self._pending_meter is not None:
                    self._meter_coalesced += 1
                    self.dropped += 1
                self._pending_meter = frame
            self._log_meter_stats()
            return True
        try:
            self.queue.put_nowait(frame)
            return True
        except Full:
            # Preserve the existing bounded-queue policy for non-meter events.
            with contextlib.suppress(Empty):
                self.queue.get_nowait()
            with self._meter_lock:
                self.dropped += 1
            try:
                self.queue.put_nowait(frame)
                return True
            except Full:
                return False

    def close(self) -> None:
        """Stop the writer without attempting to join its own thread."""
        with self._close_lock:
            with self._meter_lock:
                self._stop.set()
                if self._pending_meter is not None:
                    self._pending_meter = None
                    self._meter_shutdown_dropped += 1
                    self.dropped += 1
            join_writer = self._thread.is_alive()
            if join_writer:
                with contextlib.suppress(Full):
                    self.queue.put_nowait(None)
        if join_writer and self._thread is not threading.current_thread():
            self._thread.join(timeout=WRITER_JOIN_TIMEOUT)
            if self._thread.is_alive():
                raise TimeoutError("bridge writer did not stop before the deadline")
        self._log_meter_stats(force=True)

    def runs_on_current_thread(self) -> bool:
        """Return whether a caller is executing in this writer's thread."""
        return self._thread is threading.current_thread()

    def _run(self) -> None:
        nonmeter_frames_since_meter = 0
        while not self._stop.is_set():
            is_meter = False
            frame = None
            if nonmeter_frames_since_meter >= METER_SERVICE_INTERVAL:
                with self._meter_lock:
                    frame = self._pending_meter
                    self._pending_meter = None
                if frame is not None:
                    is_meter = True
                else:
                    nonmeter_frames_since_meter = 0
            if frame is None:
                try:
                    frame = self.queue.get(timeout=0.2)
                except Empty:
                    with self._meter_lock:
                        frame = self._pending_meter
                        self._pending_meter = None
                    if frame is None:
                        continue
                    is_meter = True
            if frame is None:
                return
            try:
                self.conn.sendall(frame)
            except OSError:
                if is_meter:
                    with self._meter_lock:
                        self._meter_send_errors += 1
                self._stop.set()
                self._log_meter_stats(force=True)
                return
            if is_meter:
                with self._meter_lock:
                    self._meter_delivered += 1
                self._log_meter_stats()
                nonmeter_frames_since_meter = 0
            else:
                nonmeter_frames_since_meter += 1

    def _log_meter_stats(self, *, force: bool = False) -> None:
        """Log aggregate numeric meter transport stats at most every 30 sec."""
        if not log.isEnabledFor(logging.DEBUG):
            return
        now = time.monotonic()
        with self._meter_lock:
            if not force and now - self._last_meter_log < 30.0:
                return
            snapshot = (
                self._meter_received,
                self._meter_delivered,
                self._meter_coalesced,
                self._meter_send_errors,
                self._meter_shutdown_dropped,
            )
            if snapshot == self._last_meter_snapshot:
                return
            self._last_meter_snapshot = snapshot
            self._last_meter_log = now
            pending = int(self._pending_meter is not None)
            max_mic = self._meter_max_mic
            max_system = self._meter_max_system
            self._meter_max_mic = 0.0
            self._meter_max_system = 0.0
        log.debug(
            "bridge meter transport received=%d delivered=%d coalesced=%d "
            "send_errors=%d shutdown_dropped=%d pending=%d "
            "max_mic_nonzero=%.6f max_system_nonzero=%.6f",
            *snapshot,
            pending,
            max_mic,
            max_system,
        )

    @staticmethod
    def _nonzero_level(value: object) -> float:
        """Return a finite positive level for aggregate diagnostics only."""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0.0
        level = float(value)
        return level if math.isfinite(level) and level > 0 else 0.0


class NativeBridgeServer:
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
        self._runtime_factory = runtime_factory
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
            self.runtime = RuntimeCoordinator(
                capture=ScarecrowHeadlessCaptureOwner(),
                decision_adapter=DurableDecisionAdapter(),
                event_sink=self._on_runtime_event,
                owner_id="native-bridge",
            )
            self.runtime.recover_postprocessing()
        self._stop = threading.Event()
        self._server: socket.socket | None = None
        self._connection: socket.socket | None = None
        self._writer: _SocketWriter | None = None
        self._client_lock = threading.Lock()
        self._version: int | None = None
        self._owner_watchdog: threading.Thread | None = None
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
            self.socket_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                os.chmod(self.socket_path.parent, 0o700)
            except OSError:
                log.warning("could not restrict bridge directory permissions")
            self.socket_path.unlink(missing_ok=True)
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                server.bind(str(self.socket_path))
                os.chmod(self.socket_path, 0o600)
                server.listen(1)
                server.settimeout(0.5)
                if self._stop.is_set():
                    raise RuntimeError("bridge cannot start after shutdown begins")
                self._server = server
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
                self.socket_path.unlink(missing_ok=True)
                raise

    def serve_forever(self) -> None:
        self.start()
        with self._shutdown_condition:
            self._serving_thread = threading.get_ident()
        try:
            while not self._stop.is_set():
                try:
                    conn, _ = (
                        self._server.accept()
                        if self._server is not None
                        else (None, None)
                    )
                except TimeoutError:
                    continue
                except OSError:
                    if self._stop.is_set():
                        break
                    log.exception("bridge accept failed")
                    continue
                if conn is None:
                    continue
                with self._client_lock:
                    if self._connection is not None:
                        conn.close()
                        continue
                    self._connection = conn
                try:
                    self.serve_connection(conn)
                finally:
                    with self._client_lock:
                        self._connection = None
        finally:
            try:
                self.close()
            finally:
                with self._shutdown_condition:
                    if self._serving_thread == threading.get_ident():
                        self._serving_thread = None

    def serve_connection(self, conn: socket.socket) -> None:
        """Serve a connected socket; exposed for socketpair tests."""
        conn.settimeout(self.handshake_timeout)
        reader = conn.makefile("rb")
        writer = _SocketWriter(conn, capacity=self.outbound_capacity)
        try:
            with self._shutdown_condition:
                if self._stop.is_set():
                    raise OSError("bridge shutdown is already in progress")
                self._writer = writer
            # Start before the handshake so a protocol error can still be
            # returned as a framed response before the connection closes.
            writer.start()
            hello = self._read(reader)
            version = _version_from_hello(hello)
            if (
                self.owner_token is not None
                and hello.get("owner_token") != self.owner_token
            ):
                raise BridgeProtocolError("bridge ownership mismatch")
            self._version = version
            acknowledgement: dict[str, object] = {
                "protocol": BRIDGE_PROTOCOL,
                "version": version,
                "type": "hello_ack",
                "capabilities": [
                    "commands",
                    "events",
                    "decisions",
                    "audio_controls",
                    "input_devices",
                    "processing_recovery",
                    "meters",
                    "transcripts",
                    "quick_stop",
                    "speaker_recall",
                ],
            }
            if self.owner_token is not None:
                acknowledgement["owner_token"] = self.owner_token
            writer.send(acknowledgement)
            buffered_decisions = self._send_pending_events()
            self.runtime.replay_pending_decisions(skip_ids=buffered_decisions)
            self.runtime.start_pending_postprocessing()
            conn.settimeout(self.idle_timeout)
            while not self._stop.is_set():
                try:
                    frame = self._read(reader)
                except TimeoutError:
                    self.runtime.emit_status(
                        "bridge client heartbeat timeout", warning=True
                    )
                    break
                if frame is None:
                    break
                if not self._handle_frame(frame):
                    break
        except (BridgeProtocolError, OSError) as exc:
            self._safe_send(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "version": self._version or BRIDGE_VERSION,
                    "type": "error",
                    "error": str(exc),
                }
            )
        finally:
            with contextlib.suppress(OSError):
                reader.close()
            writer.close()
            with self._shutdown_condition:
                if self._writer is writer:
                    self._writer = None
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                conn.close()

    def _read(self, reader) -> dict[str, object] | None:
        line = reader.readline(self.max_frame_bytes + 1)
        if not line:
            return None
        if not line.endswith(b"\n"):
            raise BridgeProtocolError("unterminated frame")
        return decode_frame(line, max_bytes=self.max_frame_bytes)

    def _handle_frame(self, frame: Mapping[str, object]) -> bool:
        frame_type = frame.get("type", frame.get("kind"))
        if frame_type in {"ping", "heartbeat"}:
            request_id = frame.get("request_id", frame.get("id"))
            self._safe_send(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "version": self._version or BRIDGE_VERSION,
                    "type": "pong",
                    "request_id": request_id,
                    "state": self.runtime.state.value,
                }
            )
            return True
        if frame_type in {"command", "request"}:
            command = frame.get("command", frame.get("name"))
            if self._stop_finalizing.is_set():
                self._send_stop_busy(frame)
                return True
            if command in {
                CommandName.STOP.value,
                CommandName.STOP_WITHOUT_SUMMARY.value,
            }:
                writer = self._writer
                if writer is not None:
                    self._stop_finalizing.set()
                    threading.Thread(
                        target=self._finalize_stop,
                        args=(dict(frame), writer),
                        name="scarecrow-bridge-stop",
                        daemon=True,
                    ).start()
                return True
            dispatch_operation = getattr(self.runtime, "dispatch_operation", None)
            if callable(dispatch_operation) and command not in {
                CommandName.STATUS.value,
                CommandName.HEARTBEAT.value,
            }:
                dispatch_operation(
                    frame,
                    on_complete=lambda outcome: self._send_operation_outcome(outcome),
                )
            else:
                response = self.runtime.dispatch(frame)
                self._safe_send({"protocol": BRIDGE_PROTOCOL, **response.to_message()})
                if response.ok and command == CommandName.SHUTDOWN.value:
                    self._stop.set()
            return True
        if frame_type == "decision":
            if self._stop_finalizing.is_set():
                self._send_stop_busy(frame, CommandName.DECISION.value)
                return True
            body = dict(frame)
            body["command"] = CommandName.DECISION.value
            body["payload"] = (
                dict(frame.get("payload", {}))
                if isinstance(frame.get("payload", {}), Mapping)
                else {}
            )
            for key in ("request_id", "id", "kind", "value", "accepted", "note"):
                if key in frame and key not in body["payload"]:
                    body["payload"][key] = frame[key]
            response = self.runtime.dispatch(body)
            self._safe_send({"protocol": BRIDGE_PROTOCOL, **response.to_message()})
            if response.ok:
                self.runtime.start_pending_postprocessing()
            return True
        self._safe_send(
            {
                "protocol": BRIDGE_PROTOCOL,
                "version": self._version or BRIDGE_VERSION,
                "type": "error",
                "error": f"unknown frame type: {frame_type!r}",
            }
        )
        return False

    def _send_stop_busy(
        self, frame: Mapping[str, object], command: str | None = None
    ) -> None:
        """Reject command concurrency while durable Stop closure is running.

        A refusal carries no payload, so a client cannot recognise it by shape
        the way it recognises a device list or an annotation snapshot.  Name
        the command it answers, exactly as :meth:`RuntimeResponse.to_message`
        does for every routed reply.
        """
        request_id = frame.get("request_id", frame.get("id", ""))
        if command is None:
            raw = frame.get("command", frame.get("name", ""))
            command = raw.strip()[:64] if isinstance(raw, str) else ""
        self._safe_send(
            {
                "protocol": BRIDGE_PROTOCOL,
                "version": self._version or BRIDGE_VERSION,
                "type": "response",
                "command": command,
                "request_id": str(request_id),
                "ok": False,
                "state": self.runtime.state.value,
                "payload": {},
                "error_code": "busy",
                "error": "stop finalization is in progress",
            }
        )

    def _send_operation_outcome(self, outcome) -> None:
        """Queue one asynchronous lifecycle response without blocking reader I/O."""
        response = getattr(outcome, "response", None)
        if response is not None and hasattr(response, "to_message"):
            self._safe_send({"protocol": BRIDGE_PROTOCOL, **response.to_message()})
            if (
                getattr(response, "ok", False)
                and response.command == CommandName.SHUTDOWN.value
            ):
                self._stop.set()
            return
        self._safe_send(
            {
                "protocol": BRIDGE_PROTOCOL,
                "version": self._version or BRIDGE_VERSION,
                "type": "response",
                "request_id": getattr(outcome, "operation_id", ""),
                "command": getattr(getattr(outcome, "kind", None), "value", ""),
                "ok": False,
                "state": self.runtime.state.value,
                "payload": {},
                "error_code": (
                    "busy"
                    if getattr(outcome, "error_code", None) == "busy"
                    else "shutting_down"
                    if getattr(outcome, "error_code", None) == "closed"
                    else "timeout"
                    if getattr(outcome, "quarantined", False)
                    else "capture_failure"
                ),
                "error": getattr(outcome, "error", None) or "operation failed",
            }
        )

    def _finalize_stop(
        self, frame: Mapping[str, object], writer: _SocketWriter
    ) -> None:
        """Close capture away from the reader, then queue its durable response."""
        try:
            response = self.runtime.dispatch(frame)
            queued = writer.send({"protocol": BRIDGE_PROTOCOL, **response.to_message()})
            if response.ok and queued:
                self.runtime.start_pending_postprocessing()
        finally:
            self._stop_finalizing.clear()

    def _on_runtime_event(self, event: RuntimeEvent) -> None:
        with self._shutdown_condition:
            writer = self._writer
        if writer is None:
            return
        writer.send(
            {"protocol": BRIDGE_PROTOCOL, **event.to_message()},
            event_name=event.name.value,
        )

    def _send_pending_events(self) -> set[str]:
        decision_ids: set[str] = set()
        for event in self.runtime.drain_events():
            if event.name is EventName.DECISION_REQUEST:
                request_id = event.payload.get("request_id")
                if isinstance(request_id, str):
                    decision_ids.add(request_id)
            self._on_runtime_event(event)
        return decision_ids

    def _safe_send(self, message: Mapping[str, object]) -> None:
        with self._shutdown_condition:
            writer = self._writer
        if writer is not None:
            writer.send(message)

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

    def close(self) -> None:
        """Perform one serialized terminal teardown.

        A caller on the serving, writer, or owner-watchdog thread must never
        wait for a teardown it can itself unblock.  Those callers request the
        shutdown and return when another owner is already finalizing it.
        """
        self.stop()
        caller = threading.get_ident()
        with self._shutdown_condition:
            observed_generation = self._shutdown_generation
            wait_deadline = time.monotonic() + SHUTDOWN_WAIT_TIMEOUT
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
                self.close()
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
    ) -> None:
        if max_restarts < 0:
            raise ValueError("max_restarts must be non-negative")
        self.command = list(command)
        self.max_restarts = max_restarts
        self.restart_window = max(0.0, restart_window)
        self.backoff = max(0.0, backoff)
        self.env = dict(env) if env is not None else None
        self._process_factory = process_factory
        self._stop = threading.Event()
        self.process: subprocess.Popen[Any] | None = None
        self.restart_count = 0

    def stop(self) -> None:
        self._stop.set()
        process = self.process
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2.0)

    def run(self) -> int:
        started: list[float] = []
        while not self._stop.is_set():
            try:
                self.process = self._process_factory(
                    self.command,
                    env=self.env,
                    stdin=subprocess.DEVNULL,
                    close_fds=True,
                )
            except OSError:
                # The command/environment can contain private paths; log only
                # the bounded lifecycle outcome, never child output or args.
                result = 127
                log.warning("bridge worker launch failed exit_status=%d", result)
            else:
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


def _worker_command(
    socket_path: Path,
    *,
    owner_pids: Sequence[int] = (),
    owner_token: str | None = None,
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
    if owner_token:
        command.extend(("--owner-token", owner_token))
    if debug:
        command.append("--debug")
    return command


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scarecrow native bridge")
    parser.add_argument("--socket", type=Path, default=None)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--max-restarts", type=int, default=DEFAULT_RESTART_LIMIT)
    parser.add_argument("--owner-pid", action="append", type=int, default=[])
    parser.add_argument(
        "--owner-token", default=os.environ.get("SCARECROW_BRIDGE_OWNER_TOKEN")
    )
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)
    debug = _debug_requested(args.debug)
    _configure_bridge_logging(worker=args.worker, debug=debug)
    socket_path = args.socket or default_socket_path()
    owner_pids = list(args.owner_pid)
    if not owner_pids:
        with contextlib.suppress(ValueError):
            owner_pids.append(int(os.environ.get("SCARECROW_BRIDGE_OWNER_PID", "")))
    if args.worker:
        server = NativeBridgeServer(
            socket_path,
            owner_token=args.owner_token,
            owner_pids=owner_pids,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return 0
        finally:
            server.close()
        return 0
    supervisor = BridgeSupervisor(
        _worker_command(
            socket_path,
            owner_pids=[*owner_pids, os.getpid()],
            owner_token=args.owner_token,
            debug=debug,
        ),
        max_restarts=args.max_restarts,
        env={
            **os.environ,
            "SCARECROW_BRIDGE_SOCKET": str(socket_path),
            "PYTHONUNBUFFERED": "1",
        },
    )
    try:
        return supervisor.run()
    except KeyboardInterrupt:
        supervisor.stop()
        return 0


if __name__ == "__main__":  # pragma: no cover - exercised by launcher
    raise SystemExit(main())

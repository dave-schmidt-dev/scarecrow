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

from scarecrow.native_runtime import (
    RUNTIME_PROTOCOL,
    RUNTIME_VERSION,
    CommandName,
    EventName,
    QueueDecisionAdapter,
    RuntimeCoordinator,
    RuntimeEvent,
    ScarecrowHeadlessCaptureOwner,
)

log = logging.getLogger(__name__)

BRIDGE_PROTOCOL = "scarecrow.native.bridge"
BRIDGE_VERSION = RUNTIME_VERSION
MAX_FRAME_BYTES = 256 * 1024
DEFAULT_HANDSHAKE_TIMEOUT = 10.0
DEFAULT_CLIENT_IDLE_TIMEOUT = 30.0
DEFAULT_OUTBOUND_CAPACITY = 256
DEFAULT_RESTART_LIMIT = 3
DEFAULT_RESTART_WINDOW = 60.0

T = TypeVar("T")


class BridgeProtocolError(ValueError):
    """A malformed or incompatible bridge frame."""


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
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="scarecrow-bridge-writer", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def send(
        self, message: Mapping[str, object], *, event_name: str | None = None
    ) -> bool:
        try:
            frame = encode_frame(message)
        except BridgeProtocolError:
            log.exception("failed to encode bridge message")
            return False
        try:
            self.queue.put_nowait(frame)
            return True
        except Full:
            # Meter events are disposable; all other events remain visible by
            # dropping the oldest queued event and counting the loss.
            if event_name == EventName.METER.value:
                self.dropped += 1
                return False
            with contextlib.suppress(Empty):
                self.queue.get_nowait()
            self.dropped += 1
            try:
                self.queue.put_nowait(frame)
                return True
            except Full:
                return False

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            with contextlib.suppress(Full):
                self.queue.put_nowait(None)
            self._thread.join(timeout=1.0)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                frame = self.queue.get(timeout=0.2)
            except Empty:
                continue
            if frame is None:
                return
            try:
                self.conn.sendall(frame)
            except OSError:
                return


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
    ) -> None:
        self.socket_path = (
            Path(socket_path) if socket_path is not None else default_socket_path()
        )
        self.max_frame_bytes = max_frame_bytes
        self.outbound_capacity = outbound_capacity
        self.handshake_timeout = handshake_timeout
        self.idle_timeout = idle_timeout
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
                decision_adapter=QueueDecisionAdapter(),
                event_sink=self._on_runtime_event,
                owner_id="native-bridge",
            )
        self._stop = threading.Event()
        self._server: socket.socket | None = None
        self._connection: socket.socket | None = None
        self._writer: _SocketWriter | None = None
        self._client_lock = threading.Lock()
        self._version: int | None = None

    @property
    def endpoint(self) -> str:
        return str(self.socket_path)

    @property
    def running(self) -> bool:
        return not self._stop.is_set()

    def start(self) -> None:
        """Bind the endpoint with owner-only permissions."""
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
        except Exception:
            server.close()
            self.socket_path.unlink(missing_ok=True)
            raise
        self._server = server

    def serve_forever(self) -> None:
        self.start()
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
            self.close()

    def serve_connection(self, conn: socket.socket) -> None:
        """Serve a connected socket; exposed for socketpair tests."""
        conn.settimeout(self.handshake_timeout)
        reader = conn.makefile("rb")
        writer = _SocketWriter(conn, capacity=self.outbound_capacity)
        self._writer = writer
        try:
            # Start before the handshake so a protocol error can still be
            # returned as a framed response before the connection closes.
            writer.start()
            hello = self._read(reader)
            version = _version_from_hello(hello)
            self._version = version
            writer.send(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "version": version,
                    "type": "hello_ack",
                    "capabilities": [
                        "commands",
                        "events",
                        "decisions",
                        "meters",
                        "transcripts",
                    ],
                }
            )
            self._send_pending_events()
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
            response = self.runtime.dispatch(frame)
            self._safe_send({"protocol": BRIDGE_PROTOCOL, **response.to_message()})
            if (
                response.ok
                and frame.get("command", frame.get("name"))
                == CommandName.SHUTDOWN.value
            ):
                self._stop.set()
            return True
        if frame_type == "decision":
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

    def _on_runtime_event(self, event: RuntimeEvent) -> None:
        writer = self._writer
        if writer is None:
            return
        writer.send(
            {"protocol": BRIDGE_PROTOCOL, **event.to_message()},
            event_name=event.name.value,
        )

    def _send_pending_events(self) -> None:
        for event in self.runtime.drain_events():
            self._on_runtime_event(event)

    def _safe_send(self, message: Mapping[str, object]) -> None:
        writer = self._writer
        if writer is not None:
            writer.send(message)

    def stop(self) -> None:
        self._stop.set()
        if self._connection is not None:
            with contextlib.suppress(OSError):
                self._connection.shutdown(socket.SHUT_RDWR)
        if self._server is not None:
            with contextlib.suppress(OSError):
                self._server.close()

    def close(self) -> None:
        self.stop()
        self.runtime.shutdown()
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        self._server = None
        self._connection = None
        self.socket_path.unlink(missing_ok=True)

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
            self.process = self._process_factory(
                self.command,
                env=self.env,
                stdin=subprocess.DEVNULL,
                close_fds=True,
            )
            result = self.process.wait()
            if self._stop.is_set() or result == 0:
                return int(result or 0)
            now = time.monotonic()
            started = [stamp for stamp in started if now - stamp <= self.restart_window]
            if len(started) >= self.max_restarts:
                return int(result)
            started.append(now)
            self.restart_count += 1
            if self._stop.wait(self.backoff * self.restart_count):
                return 0
        return 0


def _worker_command(socket_path: Path) -> list[str]:
    return [
        sys.executable,
        "-m",
        "scarecrow.native_bridge",
        "--worker",
        "--socket",
        str(socket_path),
    ]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scarecrow native bridge")
    parser.add_argument("--socket", type=Path, default=None)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--max-restarts", type=int, default=DEFAULT_RESTART_LIMIT)
    args = parser.parse_args(argv)
    socket_path = args.socket or default_socket_path()
    if args.worker:
        server = NativeBridgeServer(socket_path)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return 0
        finally:
            server.close()
        return 0
    supervisor = BridgeSupervisor(
        _worker_command(socket_path),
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

"""Concurrent close/stop teardown ownership, idempotence, and bounded shutdown waits."""

from __future__ import annotations

import contextlib
import socket
import threading
import time
from pathlib import Path
from queue import Queue
from types import SimpleNamespace

import pytest

import scarecrow.native_bridge as native_bridge_module
import scarecrow.native_bridge.framing as framing
import scarecrow.native_bridge.supervisor as supervisor
from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    NativeBridgeServer,
    _SocketWriter,
    encode_frame,
)
from scarecrow.native_runtime import (
    RuntimeCoordinator,
)
from tests._native_bridge_support import _BridgeCapture, recv_frame


@pytest.fixture
def short_socket_path(short_socket_dir: Path) -> Path:
    """Provide a test-owned Unix socket path below macOS's length limit."""
    return short_socket_dir / "bridge.sock"


def test_stop_is_stopping_until_close_completes_terminal_cleanup(
    short_socket_path: Path,
) -> None:
    class ShutdownSpy:
        def __init__(self) -> None:
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    path = short_socket_path
    runtime = ShutdownSpy()
    server = NativeBridgeServer(path, runtime=runtime)  # type: ignore[arg-type]
    server.start()

    server.stop()

    assert not server.running
    assert not server.stopped
    assert runtime.calls == 0
    assert path.exists()

    server.close()

    assert server.stopped
    assert runtime.calls == 1
    assert not path.exists()


def test_concurrent_close_has_one_teardown_owner_and_no_writer_left(
    short_socket_path: Path,
) -> None:
    class BlockingShutdown:
        def __init__(self) -> None:
            self.calls = 0
            self.entered = threading.Event()
            self.release = threading.Event()
            self.lock = threading.Lock()

        def shutdown(self) -> None:
            with self.lock:
                self.calls += 1
            self.entered.set()
            assert self.release.wait(1.0)

    path = short_socket_path
    runtime = BlockingShutdown()
    server = NativeBridgeServer(path, runtime=runtime)  # type: ignore[arg-type]
    server.start()
    barrier = threading.Barrier(3)
    failures: list[BaseException] = []

    def close_from_client() -> None:
        try:
            barrier.wait()
            server.close()
        except BaseException as exc:  # pragma: no cover - assertion aid
            failures.append(exc)

    callers = [threading.Thread(target=close_from_client) for _ in range(2)]
    for caller in callers:
        caller.start()
    barrier.wait()
    assert runtime.entered.wait(0.5)
    runtime.release.set()
    for caller in callers:
        caller.join(timeout=1.0)

    assert not failures
    assert all(not caller.is_alive() for caller in callers)
    assert runtime.calls == 1
    assert server.stopped
    assert server._writer is None
    assert not path.exists()


def test_repeated_stop_and_close_are_idempotent(short_socket_path: Path) -> None:
    class ShutdownSpy:
        def __init__(self) -> None:
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    runtime = ShutdownSpy()
    server = NativeBridgeServer(  # type: ignore[arg-type]
        short_socket_path, runtime=runtime
    )
    server.start()

    server.stop()
    server.stop()
    server.close()
    server.close()

    assert runtime.calls == 1
    assert server.stopped


def test_serve_forever_finally_owns_terminal_cleanup(short_socket_path: Path) -> None:
    class ShutdownSpy:
        def __init__(self) -> None:
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    path = short_socket_path
    runtime = ShutdownSpy()
    server = NativeBridgeServer(path, runtime=runtime)  # type: ignore[arg-type]
    server.start()
    serving = threading.Thread(target=server.serve_forever)
    serving.start()

    server.stop()
    serving.join(timeout=1.0)

    assert not serving.is_alive()
    assert runtime.calls == 1
    assert server.stopped
    assert not path.exists()


def test_unlink_failure_is_not_reported_as_fully_stopped(
    short_socket_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ShutdownSpy:
        def __init__(self) -> None:
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    path = short_socket_path
    runtime = ShutdownSpy()
    server = NativeBridgeServer(path, runtime=runtime)  # type: ignore[arg-type]
    server.start()
    original_unlink = Path.unlink
    attempts = 0

    def fail_once(target: Path, *args, **kwargs) -> None:
        nonlocal attempts
        if target == path and attempts == 0:
            attempts += 1
            raise PermissionError("endpoint is busy")
        original_unlink(target, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_once)

    with pytest.raises(PermissionError, match="endpoint is busy"):
        server.close()

    assert runtime.calls == 1
    assert not server.stopped
    assert path.exists()

    server.close()

    assert server.stopped
    assert runtime.calls == 1
    assert not path.exists()


def test_writer_start_and_close_are_serialized_at_a_real_barrier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local, remote = socket.socketpair()
    writer = _SocketWriter(local, capacity=1)
    start_entered = threading.Event()
    allow_start = threading.Event()
    close_returned = threading.Event()
    original_start = writer._thread.start

    def blocked_start() -> None:
        start_entered.set()
        assert allow_start.wait(1.0)
        original_start()

    monkeypatch.setattr(writer._thread, "start", blocked_start)
    starter = threading.Thread(target=writer.start)
    closer = threading.Thread(target=lambda: (writer.close(), close_returned.set()))
    starter.start()
    assert start_entered.wait(0.5)
    closer.start()
    assert not close_returned.wait(0.05)

    allow_start.set()
    starter.join(timeout=1.0)
    closer.join(timeout=1.0)
    try:
        assert close_returned.is_set()
        assert not writer._thread.is_alive()
    finally:
        local.close()
        remote.close()


def test_start_does_not_publish_socket_after_concurrent_close(
    short_socket_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ShutdownSpy:
        def __init__(self) -> None:
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    runtime = ShutdownSpy()
    server = NativeBridgeServer(  # type: ignore[arg-type]
        short_socket_path, runtime=runtime
    )
    bound = threading.Event()
    release_bind = threading.Event()
    original_chmod = native_bridge_module.os.chmod

    def pause_after_bind(path, mode, **kwargs) -> None:
        original_chmod(path, mode, **kwargs)
        # The bound socket is chmodded by name relative to its directory fd.
        if Path(path).name == short_socket_path.name:
            bound.set()
            assert release_bind.wait(1.0)

    monkeypatch.setattr(
        native_bridge_module.logging_setup.os, "chmod", pause_after_bind
    )
    start_errors: list[BaseException] = []

    def start_server() -> None:
        try:
            server.start()
        except BaseException as exc:
            start_errors.append(exc)

    starter = threading.Thread(target=start_server)
    closer = threading.Thread(target=server.close)
    starter.start()
    assert bound.wait(0.5)
    closer.start()
    deadline = time.monotonic() + 0.5
    while server.running and time.monotonic() < deadline:
        time.sleep(0.005)
    release_bind.set()
    starter.join(timeout=1.0)
    closer.join(timeout=1.0)

    assert len(start_errors) == 1
    assert isinstance(start_errors[0], RuntimeError)
    assert not starter.is_alive()
    assert not closer.is_alive()
    assert server.stopped
    assert server._server is None
    assert runtime.calls == 1
    assert not short_socket_path.exists()


def test_concurrent_close_wait_is_bounded_and_eventually_retryable(
    short_socket_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class BlockingShutdown:
        def __init__(self) -> None:
            self.entered = threading.Event()
            self.release = threading.Event()

        def shutdown(self) -> None:
            self.entered.set()
            assert self.release.wait(1.0)

    runtime = BlockingShutdown()
    server = NativeBridgeServer(  # type: ignore[arg-type]
        short_socket_path, runtime=runtime
    )
    server.start()
    monkeypatch.setattr(native_bridge_module.framing, "SHUTDOWN_WAIT_TIMEOUT", 0.05)
    owner = threading.Thread(target=server.close)
    owner.start()
    assert runtime.entered.wait(0.5)

    with pytest.raises(TimeoutError, match="shutdown did not complete"):
        server.close()
    assert not server.stopped

    runtime.release.set()
    owner.join(timeout=1.0)
    server.close()
    assert not owner.is_alive()
    assert server.stopped


def test_worker_exit_close_outwaits_a_slow_teardown(
    short_socket_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker's last close must not abandon a teardown on another thread."""
    entered = threading.Event()

    class SlowShutdown:
        def shutdown(self) -> None:
            entered.set()
            time.sleep(0.3)

    server = NativeBridgeServer(  # type: ignore[arg-type]
        short_socket_path, runtime=SlowShutdown()
    )
    server.start()
    monkeypatch.setattr(native_bridge_module.framing, "SHUTDOWN_WAIT_TIMEOUT", 0.05)
    owner = threading.Thread(target=server.close)
    owner.start()
    assert entered.wait(0.5)

    server.close(wait_timeout=supervisor.WORKER_EXIT_WAIT_TIMEOUT)

    assert server.stopped
    owner.join(timeout=1.0)
    assert framing.SHUTDOWN_WAIT_TIMEOUT < supervisor.WORKER_EXIT_WAIT_TIMEOUT
    assert supervisor.WORKER_EXIT_WAIT_TIMEOUT < supervisor._WORKER_STOP_GRACE


def test_failed_async_shutdown_thread_launch_resets_owner_state(
    short_socket_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ShutdownSpy:
        def __init__(self) -> None:
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    class LifecycleWriter:
        on_writer_thread = True

        def runs_on_current_thread(self) -> bool:
            return self.on_writer_thread

        def close(self) -> None:
            return None

    class FailedThread:
        def start(self) -> None:
            raise RuntimeError("thread launch failed")

    runtime = ShutdownSpy()
    server = NativeBridgeServer(  # type: ignore[arg-type]
        short_socket_path, runtime=runtime
    )
    writer = LifecycleWriter()
    server._writer = writer  # type: ignore[assignment]
    real_thread = threading.Thread

    def thread_factory(*args, **kwargs):
        if kwargs.get("name") == "scarecrow-bridge-close":
            return FailedThread()
        return real_thread(*args, **kwargs)

    monkeypatch.setattr(threading, "Thread", thread_factory)
    with pytest.raises(RuntimeError, match="thread launch failed"):
        server.close()
    assert not server._shutdown_in_progress
    assert server._shutdown_owner is None
    assert not server.stopped

    monkeypatch.setattr(threading, "Thread", real_thread)
    writer.on_writer_thread = False
    server.close()
    assert runtime.calls == 1
    assert server.stopped


def test_connected_client_and_active_writer_are_cleared_by_close(
    short_socket_path: Path,
) -> None:
    class BlockingRuntime(RuntimeCoordinator):
        def __init__(self) -> None:
            super().__init__(capture=_BridgeCapture())
            self.entered = threading.Event()
            self.release = threading.Event()

        def shutdown(self) -> None:
            self.entered.set()
            assert self.release.wait(1.0)
            super().shutdown()

    runtime = BlockingRuntime()
    server = NativeBridgeServer(short_socket_path, runtime=runtime, idle_timeout=1.0)
    server.start()
    serving = threading.Thread(target=server.serve_forever)
    serving.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(1.0)
    closer: threading.Thread | None = None
    try:
        client.connect(str(short_socket_path))
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "versions": [BRIDGE_VERSION],
                    "type": "hello",
                }
            )
        )
        assert recv_frame(client)["type"] == "hello_ack"
        assert server._writer is not None
        closer = threading.Thread(target=server.close)
        closer.start()
        assert runtime.entered.wait(0.5)
        runtime.release.set()
        closer.join(timeout=1.0)
        serving.join(timeout=1.0)

        assert not closer.is_alive()
        assert not serving.is_alive()
        assert server.stopped
        assert server._connection is None
        assert server._writer is None
        assert not short_socket_path.exists()
    finally:
        runtime.release.set()
        try:
            client.close()
        finally:
            try:
                server.close()
            finally:
                if closer is not None:
                    closer.join(timeout=1.0)
                serving.join(timeout=1.0)


def test_writer_thread_can_trigger_asynchronous_terminal_cleanup(
    short_socket_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class ShutdownSpy:
        def __init__(self) -> None:
            self.calls = 0

        def shutdown(self) -> None:
            self.calls += 1

    runtime = ShutdownSpy()
    server = NativeBridgeServer(  # type: ignore[arg-type]
        short_socket_path, runtime=runtime
    )
    triggered = threading.Event()

    def close_from_writer(_writer: _SocketWriter) -> None:
        triggered.set()
        server.close()

    monkeypatch.setattr(_SocketWriter, "_run", close_from_writer)
    local, remote = socket.socketpair()
    writer = _SocketWriter(local, capacity=1)
    server._connection = local
    server._writer = writer
    writer.start()
    assert triggered.wait(0.5)
    deadline = time.monotonic() + 1.0
    while not server.stopped and time.monotonic() < deadline:
        time.sleep(0.01)
    try:
        assert server.stopped
        assert runtime.calls == 1
        assert server._writer is None
        assert server._connection is None
        assert not writer._thread.is_alive()
    finally:
        local.close()
        remote.close()


class _FrameSink:
    """In-memory socket peer for real bounded writer threads in sandbox tests."""

    def __init__(self) -> None:
        self.frames: Queue[bytes] = Queue()

    def sendall(self, frame: bytes) -> None:
        self.frames.put(frame)

    def shutdown(self, how: int) -> None:
        return None

    def receive(self):
        from scarecrow.native_bridge.framing import decode_frame

        return decode_frame(self.frames.get(timeout=1.0))


class _OutcomeRuntime:
    """Hold admitted callbacks without starting capture or operation workers."""

    state = SimpleNamespace(value="idle")

    def __init__(self) -> None:
        self.callbacks = []

    def dispatch_operation(self, frame, *, on_complete) -> None:
        self.callbacks.append(on_complete)


def _operation_outcome(command: str, mode: str, request_id: str = "old-request"):
    message = {
        "type": "response",
        "command": command,
        "request_id": request_id,
        "ok": mode == "success",
        "payload": {},
        "state": "idle",
    }
    if mode == "fallback":
        return SimpleNamespace(
            kind=SimpleNamespace(value=command),
            operation_id=request_id,
            error_code="busy",
            error="refused",
        )
    return SimpleNamespace(
        response=SimpleNamespace(
            command=command,
            ok=message["ok"],
            to_message=lambda: message,
        )
    )


@pytest.mark.parametrize(
    "command", ["recording_read", "recording_edit", "component_select"]
)
@pytest.mark.parametrize("mode", ["success", "failure", "fallback"])
@pytest.mark.parametrize("origin_state", ["open", "missing", "closed"])
def test_async_outcome_keeps_admitted_writer(command, mode, origin_state) -> None:
    runtime = _OutcomeRuntime()
    server = NativeBridgeServer("unused.sock", runtime=runtime)
    old_peer, new_peer = _FrameSink(), _FrameSink()
    old = _SocketWriter(old_peer, capacity=4)
    new = _SocketWriter(new_peer, capacity=4)
    try:
        with server._shutdown_condition:
            server._writer = None if origin_state == "missing" else old
        assert server._handle_frame({"type": "command", "command": command})
        if origin_state == "closed":
            old.close()
        with server._shutdown_condition:
            server._writer = new
        runtime.callbacks[0](_operation_outcome(command, mode))
        assert new.queue.empty()
        assert new.archive_queue.empty()
        assert new.archive_control_queue.empty()
        if origin_state == "open":
            queue = old.archive_queue if command.startswith("recording_") else old.queue
            assert not queue.empty()
            old.start()
            assert old_peer.receive()["request_id"] == "old-request"
        else:
            assert old.queue.empty() and old.archive_queue.empty()
        # Commands admitted after replacement and global events keep flowing.
        assert server._handle_frame({"type": "command", "command": command})
        runtime.callbacks[1](_operation_outcome(command, "success", "new-request"))
        server._on_runtime_event(
            SimpleNamespace(
                name=SimpleNamespace(value="status"),
                to_message=lambda: {"type": "event", "name": "status"},
            )
        )
        new.start()
        received = [new_peer.receive(), new_peer.receive()]
        assert any(frame.get("request_id") == "new-request" for frame in received)
        assert any(frame["type"] == "event" for frame in received)
    finally:
        old.close()
        new.close()
    assert not old._thread.is_alive() and not new._thread.is_alive()


@pytest.mark.parametrize("command", ["recording_read", "recording_edit"])
@pytest.mark.parametrize("mode", ["success", "failure", "fallback"])
@pytest.mark.parametrize("control_accepted", [True, False])
def test_async_archive_overload_targets_origin(command, mode, control_accepted) -> None:
    class ConnectionSpy:
        def __init__(self) -> None:
            self.shutdowns = []

        def shutdown(self, how) -> None:
            self.shutdowns.append(how)

    class WriterSpy:
        def __init__(self) -> None:
            self.conn = ConnectionSpy()
            self.messages = []

        def send(self, message, **kwargs) -> bool:
            self.messages.append((dict(message), kwargs))
            return control_accepted and kwargs.get("is_archive_control", False)

    runtime = _OutcomeRuntime()
    server = NativeBridgeServer("unused.sock", runtime=runtime)
    old, new = WriterSpy(), WriterSpy()
    with server._shutdown_condition:
        server._writer = old
    server._handle_frame({"type": "command", "command": command})
    with server._shutdown_condition:
        server._writer = new
    runtime.callbacks[0](_operation_outcome(command, mode))
    assert not new.messages and not new.conn.shutdowns
    assert len(old.messages) == 2
    control, flags = old.messages[1]
    assert flags == {"is_archive_control": True}
    assert control["request_id"] == "old-request"
    if command == "recording_read" and mode == "success":
        assert control["error_code"] == "busy" and control["ok"] is False
    else:
        assert control == old.messages[0][0]
    assert old.conn.shutdowns == ([] if control_accepted else [socket.SHUT_RDWR])


def test_synchronous_operation_completion_uses_admission_writer() -> None:
    class InlineRuntime(_OutcomeRuntime):
        def dispatch_operation(self, frame, *, on_complete) -> None:
            with server._shutdown_condition:
                server._writer = new
            on_complete(_operation_outcome("component_select", "success"))

    runtime = InlineRuntime()
    server = NativeBridgeServer("unused.sock", runtime=runtime)
    old_peer, new_peer = _FrameSink(), _FrameSink()
    old = _SocketWriter(old_peer, capacity=1)
    new = _SocketWriter(new_peer, capacity=1)
    try:
        with server._shutdown_condition:
            server._writer = old
        server._handle_frame({"type": "command", "command": "component_select"})
        assert new.queue.empty()
        assert not old.queue.empty()
    finally:
        old.close()
        new.close()
    assert not old._thread.is_alive() and not new._thread.is_alive()


def test_socketpair_reconnect_drops_disconnected_operation_outcome() -> None:
    class ReconnectRuntime(_OutcomeRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.admitted = threading.Event()

        def dispatch_operation(self, frame, *, on_complete) -> None:
            super().dispatch_operation(frame, on_complete=on_complete)
            self.admitted.set()

        def drain_events(self):
            return []

        def replay_pending_decisions(self, **kwargs) -> None:
            return None

        def start_pending_postprocessing(self) -> None:
            return None

    runtime = ReconnectRuntime()
    server = NativeBridgeServer("unused.sock", runtime=runtime, idle_timeout=1.0)
    sockets = []
    threads = []
    writers = []

    def connect():
        local, peer = socket.socketpair()
        sockets.extend((local, peer))
        peer.settimeout(1.0)
        serving = threading.Thread(target=server.serve_connection, args=(local,))
        threads.append(serving)
        serving.start()
        peer.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "versions": [BRIDGE_VERSION],
                    "type": "hello",
                }
            )
        )
        assert recv_frame(peer)["type"] == "hello_ack"
        writers.append(server._writer)
        return peer, serving

    try:
        old_peer, old_serving = connect()
        old_peer.sendall(
            encode_frame({"type": "command", "command": "component_select"})
        )
        assert runtime.admitted.wait(1.0)
        old_peer.shutdown(socket.SHUT_RDWR)
        old_serving.join(timeout=1.0)
        assert not old_serving.is_alive()
        assert server._writer is None
        new_peer, _ = connect()
        runtime.callbacks[0](_operation_outcome("component_select", "success"))
        new_peer.sendall(encode_frame({"type": "ping", "request_id": "new-ping"}))
        assert recv_frame(new_peer)["type"] == "pong"
        server._on_runtime_event(
            SimpleNamespace(
                name=SimpleNamespace(value="status"),
                to_message=lambda: {"type": "event", "name": "status"},
            )
        )
        assert recv_frame(new_peer)["type"] == "event"
        runtime.admitted.clear()
        new_peer.sendall(
            encode_frame({"type": "command", "command": "component_select"})
        )
        assert runtime.admitted.wait(1.0)
        runtime.callbacks[1](
            _operation_outcome("component_select", "success", "new-request")
        )
        assert recv_frame(new_peer)["request_id"] == "new-request"
    finally:
        for conn in sockets:
            with contextlib.suppress(OSError):
                conn.shutdown(socket.SHUT_RDWR)
            conn.close()
        for serving in threads:
            serving.join(timeout=1.0)
    assert all(not serving.is_alive() for serving in threads)
    assert all(
        writer is not None and not writer._thread.is_alive() for writer in writers
    )
    assert server._writer is None

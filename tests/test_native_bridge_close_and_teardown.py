"""Concurrent close/stop teardown ownership, idempotence, and bounded shutdown waits."""

from __future__ import annotations

import socket
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

import scarecrow.native_bridge as native_bridge_module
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
def short_socket_path() -> Iterator[Path]:
    """Provide a test-owned Unix socket path below macOS's length limit."""
    with tempfile.TemporaryDirectory(prefix="scb-", dir="/tmp") as directory:
        yield Path(directory) / "bridge.sock"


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

    def pause_after_bind(path, mode) -> None:
        original_chmod(path, mode)
        if Path(path) == short_socket_path:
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

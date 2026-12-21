"""Bridge transport hardening: token delivery, peer credentials, nesting, modes."""

from __future__ import annotations

import contextlib
import ctypes
import io
import os
import socket
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    BridgeProtocolError,
    NativeBridgeServer,
    encode_frame,
    supervisor,
    transport_guards,
)
from scarecrow.native_runtime import DurableDecisionAdapter, RuntimeCoordinator
from tests._native_bridge_support import _BridgeCapture, recv_frame

_TOKEN = "synthetic-owner-token"
_HELLO = {"protocol": BRIDGE_PROTOCOL, "versions": [BRIDGE_VERSION], "type": "hello"}


def _runtime() -> RuntimeCoordinator:
    return RuntimeCoordinator(
        capture=_BridgeCapture(), decision_adapter=DurableDecisionAdapter()
    )


def _serve(server: NativeBridgeServer) -> threading.Thread:
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


def _connect(path: Path) -> socket.socket:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2.0)
    client.connect(str(path))
    return client


def _handshake(path: Path, **hello: object) -> dict:
    client = _connect(path)
    try:
        client.sendall(encode_frame({**_HELLO, **hello}))
        return recv_frame(client)
    finally:
        client.close()


def _instrument(server: NativeBridgeServer) -> list[str]:
    """Record every entry into connection service and frame reading."""
    entered: list[str] = []
    serve, read = server.serve_connection, server._read

    def serving(conn):
        entered.append("serve_connection")
        return serve(conn)

    def reading(reader):
        entered.append("read")
        return read(reader)

    server.serve_connection = serving
    server._read = reading
    return entered


def _stop(server: NativeBridgeServer, thread: threading.Thread) -> None:
    server.close()
    thread.join(timeout=2.0)


# D2: the ownership token travels only through an inherited stdin pipe.


def _procargs(pid: int) -> bytes:
    """Return a process's argv and initial environment as same-user tools see them."""
    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t(256 * 1024)
    buffer = ctypes.create_string_buffer(size.value)
    assert libc.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0) == 0
    return buffer.raw[: size.value]


def _stdin(monkeypatch, payload: bytes) -> None:
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))


def _quiet_startup(monkeypatch) -> None:
    monkeypatch.setattr(supervisor, "_configure_bridge_logging", lambda **_: None)
    monkeypatch.setattr(supervisor, "_emit_startup_phase", lambda _phase: None)


def test_worker_command_names_stdin_channel_not_token() -> None:
    command = supervisor._worker_command(
        Path("/tmp/x.sock"), owner_pids=[42], owner_token_stdin=True
    )
    assert "--owner-token-stdin" in command
    assert all(_TOKEN not in part for part in command)


def test_supervisor_forwards_stdin_token_to_worker_stdin_only(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class RecordingSupervisor:
        def __init__(self, command, *, max_restarts, env, stdin_payload) -> None:
            captured.update(command=command, env=env, stdin_payload=stdin_payload)

        def run(self) -> int:
            return 0

    _stdin(monkeypatch, f"{_TOKEN}\n".encode())
    _quiet_startup(monkeypatch)
    monkeypatch.setattr(supervisor, "BridgeSupervisor", RecordingSupervisor)

    assert supervisor.main(["--socket", "/tmp/x.sock", "--owner-token-stdin"]) == 0

    assert captured["stdin_payload"] == f"{_TOKEN}\n".encode()
    assert "--owner-token-stdin" in captured["command"]
    assert all(_TOKEN not in part for part in captured["command"])
    assert all(_TOKEN not in value for value in captured["env"].values())


def test_worker_reads_stdin_token_and_binds_server_to_app_pid(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class RecordingServer:
        def __init__(self, socket_path, **kwargs) -> None:
            captured.update(kwargs)

        def serve_forever(self) -> None:
            return None

        def close(self, *, wait_timeout: float) -> None:
            assert wait_timeout == supervisor.WORKER_EXIT_WAIT_TIMEOUT

    _stdin(monkeypatch, f"{_TOKEN}\n".encode())
    _quiet_startup(monkeypatch)
    monkeypatch.setenv("SCARECROW_BRIDGE_OWNER_PID", "4242")
    monkeypatch.setattr(supervisor, "NativeBridgeServer", RecordingServer)
    monkeypatch.setattr(supervisor, "_restrict_recording_permissions", lambda _p: None)

    argv = ["--worker", "--socket", "/tmp/x.sock", "--owner-token-stdin"]
    assert supervisor.main(argv) == 0

    assert captured["owner_token"] == _TOKEN
    assert captured["peer_pid"] == 4242


@pytest.mark.parametrize("payload", [b"", b"\n", b"x" * 2048])
def test_missing_or_oversized_stdin_token_fails_closed(monkeypatch, payload) -> None:
    _stdin(monkeypatch, payload)
    _quiet_startup(monkeypatch)
    monkeypatch.setattr(
        supervisor,
        "BridgeSupervisor",
        lambda *a, **k: pytest.fail("must not launch a worker without a token"),
    )
    assert supervisor.main(["--socket", "/tmp/x.sock", "--owner-token-stdin"]) == 78


@pytest.mark.skipif(sys.platform != "darwin", reason="KERN_PROCARGS2 is macOS")
def test_real_worker_receives_token_without_exposing_it(short_socket_dir: Path) -> None:
    received = short_socket_dir / "received"
    script = (
        "import os, sys, time, pathlib\n"
        # Write then rename, so the poll below never reads a half-written file.
        f"tmp = pathlib.Path({str(received)!r} + '.tmp')\n"
        "tmp.write_bytes(sys.stdin.buffer.readline())\n"
        f"os.replace(tmp, {str(received)!r})\n"
        "time.sleep(30)\n"
    )
    bridge = supervisor.BridgeSupervisor(
        [sys.executable, "-c", script],
        max_restarts=0,
        env={"PATH": os.environ.get("PATH", "")},
        stdin_payload=f"{_TOKEN}\n".encode(),
    )
    thread = threading.Thread(target=bridge.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not received.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert received.read_bytes() == f"{_TOKEN}\n".encode()
        exposed = _procargs(bridge.process.pid)
        assert sys.executable.encode() in exposed
        assert _TOKEN.encode() not in exposed
    finally:
        bridge.stop()
        thread.join(timeout=5)


# D2: peer credentials are checked before any frame is read or sent.


def test_real_peer_credentials_report_this_process() -> None:
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        assert transport_guards.read_peer_credentials(left) == (
            os.geteuid(),
            os.getpid(),
        )
    finally:
        left.close()
        right.close()


@pytest.mark.parametrize(
    ("credentials", "expected_pid", "reason"),
    [
        ((os.geteuid() + 1, 100), None, "peer_uid_mismatch"),
        ((os.geteuid(), 100), 200, "peer_pid_mismatch"),
        ((os.geteuid(), 200), 200, None),
        ((os.geteuid(), 100), None, None),
    ],
)
def test_peer_rejection_policy(credentials, expected_pid, reason) -> None:
    assert (
        transport_guards.peer_rejection(credentials, expected_pid=expected_pid)
        == reason
    )


@pytest.mark.parametrize(
    "credentials",
    [
        lambda _conn: (os.geteuid() + 1, os.getpid()),
        lambda _conn: (os.geteuid(), os.getpid() + 1),
    ],
    ids=["wrong-uid", "wrong-pid"],
)
def test_server_closes_rejected_peer_without_reading_or_replying(
    short_socket_dir: Path, credentials
) -> None:
    path = short_socket_dir / "b.sock"
    server = NativeBridgeServer(
        path,
        runtime=_runtime(),
        owner_token=_TOKEN,
        peer_pid=os.getpid(),
        peer_credentials=credentials,
    )
    entered = _instrument(server)
    thread = _serve(server)
    try:
        client = _connect(path)
        try:
            # The server rejects at accept and closes. If that close lands
            # before the hello is written, the write fails (EPIPE) and the
            # read sees a reset; both mean "closed with no reply".
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                client.sendall(encode_frame({**_HELLO, "owner_token": _TOKEN}))
            try:
                reply = client.recv(4096)
            except ConnectionResetError:
                reply = b""
            # Closed with no acknowledgement, so the token is never echoed.
            assert reply == b""
        finally:
            client.close()
        assert thread.is_alive()
        # Admission happens at accept, before any frame is read.
        assert entered == []
    finally:
        _stop(server, thread)


def test_server_accepts_owning_process_peer(short_socket_dir: Path) -> None:
    path = short_socket_dir / "b.sock"
    server = NativeBridgeServer(
        path, runtime=_runtime(), owner_token=_TOKEN, peer_pid=os.getpid()
    )
    entered = _instrument(server)
    thread = _serve(server)
    try:
        assert _handshake(path, owner_token=_TOKEN)["type"] == "hello_ack"
        assert entered[:2] == ["serve_connection", "read"]
    finally:
        _stop(server, thread)


def test_unreadable_peer_credentials_fail_closed(short_socket_dir: Path) -> None:
    def unreadable(_conn):
        raise OSError("no credentials")

    path = short_socket_dir / "b.sock"
    server = NativeBridgeServer(path, runtime=_runtime(), peer_credentials=unreadable)
    entered = _instrument(server)
    thread = _serve(server)
    try:
        client = _connect(path)
        try:
            # The server may close before the hello is written; a refused write
            # is the same fail-closed outcome as an empty read.
            try:
                client.sendall(encode_frame(_HELLO))
                assert client.recv(4096) == b""
            except (BrokenPipeError, ConnectionResetError):
                pass
        finally:
            client.close()
        assert entered == []
    finally:
        _stop(server, thread)


# D3: a nesting bomb is a protocol error, and the worker keeps serving.


@pytest.mark.parametrize("bypass_depth_scan", [False, True])
def test_nesting_bomb_is_rejected_and_worker_survives(
    short_socket_dir: Path, monkeypatch, bypass_depth_scan: bool
) -> None:
    from scarecrow.native_bridge import connection

    if bypass_depth_scan:
        # Exercise the RecursionError backstop behind the depth scan.
        monkeypatch.setattr(connection, "require_bounded_depth", lambda _raw: None)
    path = short_socket_dir / "b.sock"
    server = NativeBridgeServer(path, runtime=_runtime())
    thread = _serve(server)
    try:
        client = _connect(path)
        try:
            client.sendall(b"[" * 200_000 + b"\n")
            reply = recv_frame(client)
        finally:
            client.close()
        assert reply["type"] == "error"
        assert "nesting" in reply["error"]
        assert thread.is_alive()
        assert _handshake(path)["type"] == "hello_ack"
    finally:
        _stop(server, thread)


def test_depth_scan_ignores_brackets_inside_strings() -> None:
    transport_guards.require_bounded_depth(
        encode_frame({"text": "[" * 5000 + "{" * 5000})
    )
    nested: object = {}
    # The innermost {}, these wrappers and the outer object total the limit.
    for _ in range(transport_guards.MAX_FRAME_DEPTH - 2):
        nested = {"a": nested}
    transport_guards.require_bounded_depth(encode_frame({"n": nested}))
    with pytest.raises(BridgeProtocolError):
        transport_guards.require_bounded_depth(encode_frame({"n": [nested]}))


def test_depth_scan_stays_linear_on_unterminated_escaped_strings() -> None:
    frame = b"[" * 70 + b'"' + b'\\"' * 120_000
    started = time.monotonic()
    with pytest.raises(BridgeProtocolError):
        transport_guards.require_bounded_depth(frame)
    assert time.monotonic() - started < 1.0


# D7: endpoint permissions.


def test_socket_directory_and_socket_are_owner_only(short_socket_dir: Path) -> None:
    runtime_dir = short_socket_dir / "rt"
    runtime_dir.mkdir(mode=0o755)
    os.chmod(runtime_dir, 0o755)
    path = runtime_dir / "b.sock"
    server = NativeBridgeServer(path, runtime=_runtime())
    try:
        server.start()
        assert stat.S_IMODE(os.stat(runtime_dir).st_mode) == 0o700
        assert stat.S_IMODE(os.lstat(path).st_mode) == 0o600
    finally:
        server.close()


def test_socket_that_cannot_be_restricted_fails_closed(
    short_socket_dir: Path, monkeypatch
) -> None:
    real_chmod = os.chmod

    def chmod(target, mode, **kwargs):
        if str(target).endswith(".sock"):
            return None
        return real_chmod(target, mode, **kwargs)

    monkeypatch.setattr(transport_guards.os, "chmod", chmod)
    path = short_socket_dir / "b.sock"
    previous = os.umask(0o022)
    try:
        server = NativeBridgeServer(path, runtime=_runtime())
        with pytest.raises(PermissionError):
            server.start()
        assert not path.exists()
        server.close()
    finally:
        os.umask(previous)


def test_directory_this_user_does_not_own_is_refused() -> None:
    # /tmp is a symlink on macOS; its target is the root-owned shared dir.
    path = Path("/tmp").resolve() / f"scg-shared-{os.getpid()}.sock"
    server = NativeBridgeServer(path, runtime=_runtime())
    try:
        with pytest.raises(PermissionError, match="not owned"):
            server.start()
        assert not path.exists()
    finally:
        server.close()


def test_symlinked_socket_directory_is_refused(short_socket_dir: Path) -> None:
    real = short_socket_dir / "real"
    real.mkdir(mode=0o700)
    link = short_socket_dir / "link"
    link.symlink_to(real)
    server = NativeBridgeServer(link / "b.sock", runtime=_runtime())
    try:
        with pytest.raises(PermissionError, match="not a real dir"):
            server.start()
        assert list(real.iterdir()) == []
    finally:
        server.close()


def test_bound_socket_check_detects_swapped_directory(short_socket_dir: Path) -> None:
    directory = short_socket_dir / "rt"
    directory.mkdir(mode=0o700)
    dir_fd = transport_guards.open_private_directory(directory)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        directory.rename(short_socket_dir / "moved")
        directory.mkdir(mode=0o700)
        listener.bind(str(directory / "b.sock"))
        with pytest.raises(PermissionError, match="changed during bind"):
            transport_guards.secure_bound_socket(dir_fd, directory, "b.sock")
    finally:
        listener.close()
        os.close(dir_fd)


def test_bound_socket_check_rejects_non_socket_entry(short_socket_dir: Path) -> None:
    dir_fd = transport_guards.open_private_directory(short_socket_dir)
    try:
        (short_socket_dir / "b.sock").write_text("not a socket")
        with pytest.raises(PermissionError, match="not this user's socket"):
            transport_guards.secure_bound_socket(dir_fd, short_socket_dir, "b.sock")
    finally:
        os.close(dir_fd)

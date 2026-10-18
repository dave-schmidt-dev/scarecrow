"""Bridge transport hardening: token delivery, peer credentials, nesting, modes."""

from __future__ import annotations

import os
import shutil
import socket
import stat
import tempfile
import threading
import time
from collections.abc import Iterator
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


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """A private directory short enough for an AF_UNIX path (104 bytes)."""
    directory = Path(tempfile.mkdtemp(prefix="scg-", dir="/tmp"))
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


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


def _stop(server: NativeBridgeServer, thread: threading.Thread) -> None:
    server.close()
    thread.join(timeout=2.0)


# D2: the ownership token never reaches argv.


def test_worker_command_has_no_owner_token_flag() -> None:
    command = supervisor._worker_command(Path("/tmp/x.sock"), owner_pids=[42])
    assert "--owner-token" not in command
    assert all(_TOKEN not in part for part in command)


def test_supervisor_moves_token_from_its_environment_into_worker_env(
    monkeypatch,
) -> None:
    captured: dict[str, object] = {}

    class RecordingSupervisor:
        def __init__(self, command, *, max_restarts, env) -> None:
            captured["command"] = command
            captured["env"] = env

        def run(self) -> int:
            return 0

    monkeypatch.setenv("SCARECROW_BRIDGE_OWNER_TOKEN", _TOKEN)
    monkeypatch.setattr(supervisor, "BridgeSupervisor", RecordingSupervisor)
    monkeypatch.setattr(supervisor, "_configure_bridge_logging", lambda **_: None)
    monkeypatch.setattr(supervisor, "_emit_startup_phase", lambda _phase: None)

    assert supervisor.main(["--socket", "/tmp/x.sock"]) == 0

    assert all(_TOKEN not in part for part in captured["command"])
    assert captured["env"]["SCARECROW_BRIDGE_OWNER_TOKEN"] == _TOKEN
    # Popped, so nothing else this process spawns inherits it.
    assert "SCARECROW_BRIDGE_OWNER_TOKEN" not in os.environ


def test_worker_pops_token_and_binds_server_to_app_pid(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class RecordingServer:
        def __init__(self, socket_path, **kwargs) -> None:
            captured.update(kwargs)

        def serve_forever(self) -> None:
            return None

        def close(self) -> None:
            return None

    monkeypatch.setenv("SCARECROW_BRIDGE_OWNER_TOKEN", _TOKEN)
    monkeypatch.setenv("SCARECROW_BRIDGE_OWNER_PID", "4242")
    monkeypatch.setattr(supervisor, "NativeBridgeServer", RecordingServer)
    monkeypatch.setattr(supervisor, "_restrict_recording_permissions", lambda _p: None)
    monkeypatch.setattr(supervisor, "_configure_bridge_logging", lambda **_: None)
    monkeypatch.setattr(supervisor, "_emit_startup_phase", lambda _phase: None)

    assert supervisor.main(["--worker", "--socket", "/tmp/x.sock"]) == 0

    assert captured["owner_token"] == _TOKEN
    assert captured["peer_pid"] == 4242
    assert "SCARECROW_BRIDGE_OWNER_TOKEN" not in os.environ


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
    short_dir: Path, credentials
) -> None:
    path = short_dir / "b.sock"
    server = NativeBridgeServer(
        path,
        runtime=_runtime(),
        owner_token=_TOKEN,
        peer_pid=os.getpid(),
        peer_credentials=credentials,
    )
    thread = _serve(server)
    try:
        client = _connect(path)
        try:
            client.sendall(encode_frame({**_HELLO, "owner_token": _TOKEN}))
            # Closed with no acknowledgement, so the token is never echoed.
            assert client.recv(4096) == b""
        finally:
            client.close()
        assert thread.is_alive()
    finally:
        _stop(server, thread)


def test_server_accepts_owning_process_peer(short_dir: Path) -> None:
    path = short_dir / "b.sock"
    server = NativeBridgeServer(
        path, runtime=_runtime(), owner_token=_TOKEN, peer_pid=os.getpid()
    )
    thread = _serve(server)
    try:
        assert _handshake(path, owner_token=_TOKEN)["type"] == "hello_ack"
    finally:
        _stop(server, thread)


def test_unreadable_peer_credentials_fail_closed(short_dir: Path) -> None:
    def unreadable(_conn):
        raise OSError("no credentials")

    path = short_dir / "b.sock"
    server = NativeBridgeServer(path, runtime=_runtime(), peer_credentials=unreadable)
    thread = _serve(server)
    try:
        client = _connect(path)
        try:
            client.sendall(encode_frame(_HELLO))
            assert client.recv(4096) == b""
        finally:
            client.close()
    finally:
        _stop(server, thread)


# D3: a nesting bomb is a protocol error, and the worker keeps serving.


@pytest.mark.parametrize("bypass_depth_scan", [False, True])
def test_nesting_bomb_is_rejected_and_worker_survives(
    short_dir: Path, monkeypatch, bypass_depth_scan: bool
) -> None:
    from scarecrow.native_bridge import connection

    if bypass_depth_scan:
        # Exercise the RecursionError backstop behind the depth scan.
        monkeypatch.setattr(connection, "require_bounded_depth", lambda _raw: None)
    path = short_dir / "b.sock"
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


def test_socket_directory_and_socket_are_owner_only(short_dir: Path) -> None:
    runtime_dir = short_dir / "rt"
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
    short_dir: Path, monkeypatch
) -> None:
    from scarecrow.native_bridge import server as server_module

    real_chmod = os.chmod

    def chmod(target, mode, **kwargs):
        if str(target).endswith(".sock"):
            return None
        return real_chmod(target, mode, **kwargs)

    monkeypatch.setattr(server_module.os, "chmod", chmod)
    path = short_dir / "b.sock"
    previous = os.umask(0o022)
    try:
        server = NativeBridgeServer(path, runtime=_runtime())
        with pytest.raises(PermissionError):
            server.start()
        assert not path.exists()
        server.close()
    finally:
        os.umask(previous)

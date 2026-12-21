"""Bridge source hygiene, response-frame naming, and supervisor/worker logging."""

from __future__ import annotations

import ast
import re
import socket
import threading
import time
from pathlib import Path

import scarecrow.native_bridge as native_bridge_module
from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    NativeBridgeServer,
    encode_frame,
)
from scarecrow.native_runtime import (
    RuntimeCoordinator,
    ScarecrowHeadlessCaptureOwner,
)
from tests._native_bridge_support import (
    _BridgeCapture,
    bridge_socket_path,
    recv_frame,
    recv_until,
)
from tests.python_source import module_text


def test_bridge_source_has_no_terminal_or_editor_access() -> None:
    source = module_text("scarecrow/native_bridge")
    tree = ast.parse(source)
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert "readline" not in imported
    assert "prompt_toolkit" not in imported
    assert "input(" not in source
    # The one permitted stdin read is the ownership token's private pipe.
    assert source.count("sys.stdin") == 1
    assert "_read_owner_token(sys.stdin.buffer)" in source


def test_production_bridge_constructs_switch_capable_capture_owner(tmp_path) -> None:
    server = NativeBridgeServer(tmp_path / "bridge.sock")
    capture = server.runtime.capture
    assert server.runtime.state.value == "idle"
    assert capture.session is None
    assert isinstance(capture, ScarecrowHeadlessCaptureOwner)
    assert capture._input_switcher.__self__ is capture
    assert capture._input_switcher.__name__ == "_prepare_input_switch"


def test_idle_bridge_accepts_a_new_synthetic_capture(tmp_path) -> None:
    runtime = RuntimeCoordinator(capture=_BridgeCapture())
    path = bridge_socket_path(f"scarecrow-idle-{time.time_ns()}.sock")
    server = NativeBridgeServer(path, runtime=runtime)
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2.0)
    client.connect(str(server.socket_path))
    try:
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
        client.sendall(
            encode_frame(
                {"type": "command", "command": "start", "request_id": "new-start"}
            )
        )
        started = recv_until(
            client, lambda frame: frame.get("request_id") == "new-start"
        )
        assert started["ok"] is True
        assert started["state"] == "recording"
        assert runtime.state.value == "recording"
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_runtime_built_by_the_bridge_may_emit_during_construction(tmp_path) -> None:
    # A runtime factory can emit before the constructor returns; that event used
    # to hit an unset _shutdown_condition and raise AttributeError in the sink.
    def factory(sink):
        sink(object())  # no client yet: the event is dropped, not raised
        return object()

    server = NativeBridgeServer(tmp_path / "bridge.sock", runtime_factory=factory)
    assert not server.stopped


def test_response_frames_name_the_command_over_the_socket() -> None:
    """Correlation survives serialization, for successes and refusals alike.

    A client holding several in-flight requests needs more than
    ``request_id`` to route a reply into the right piece of UI -- it needs to
    know what kind of answer it is looking at, including when the answer is
    an error and carries no payload to infer it from.
    """
    path = bridge_socket_path(f"scarecrow-test-{time.time_ns()}.sock")
    server = NativeBridgeServer(path, handshake_timeout=1.0)
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2.0)
    client.connect(str(path))
    try:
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

        client.sendall(
            encode_frame({"type": "command", "command": "status", "request_id": "s1"})
        )
        ok = recv_until(client, lambda frame: frame.get("request_id") == "s1")
        assert ok["ok"] is True
        assert ok["command"] == "status"

        # Nothing is recording, so this one is refused -- and still named.
        client.sendall(
            encode_frame(
                {"type": "command", "command": "annotations", "request_id": "s2"}
            )
        )
        refused = recv_until(client, lambda frame: frame.get("request_id") == "s2")
        assert refused["ok"] is False
        assert refused["command"] == "annotations"
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Bridge file logging (TASKS.md row 0a). The Mac app routes this process's
# stderr to FileHandle.nullDevice, so without a file handler the whole Python
# half of the app is silent — including which AEC failure branch fired, which
# is exactly what the attended --debug hardware gate has to read.
# ---------------------------------------------------------------------------


def test_supervisor_and_worker_log_to_separate_files() -> None:
    """One RotatingFileHandler per process; two on one path race on rotation."""
    worker = native_bridge_module._bridge_log_path(worker=True)
    supervisor = native_bridge_module._bridge_log_path(worker=False)
    assert worker != supervisor
    assert worker.parent == supervisor.parent
    assert worker.parent.name == ".logs"


def test_supervisor_logs_abnormal_worker_exit_and_restart_without_child_content(
    caplog,
) -> None:
    """The GUI discards child stdio, so lifecycle-only file logging is vital."""

    class ExitingWorker:
        def wait(self) -> int:
            return 23

    workers = [ExitingWorker(), ExitingWorker()]
    supervisor = native_bridge_module.BridgeSupervisor(
        ["bridge", "do-not-log-transcript"],
        max_restarts=1,
        backoff=0,
        process_factory=lambda *_args, **_kwargs: workers.pop(0),
    )

    with caplog.at_level("WARNING", logger="scarecrow.native_bridge"):
        assert supervisor.run() == 23

    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "exit_status=23" in message and "restart_attempt=1" in message
        for message in messages
    )
    assert any("restart scheduled attempt=1" in message for message in messages)
    assert any("restart exhausted" in message for message in messages)
    assert all("do-not-log-transcript" not in message for message in messages)


def test_debug_is_requested_by_flag_or_environment(monkeypatch) -> None:
    """A GUI launch has no command line of its own, only the ambient env."""
    monkeypatch.delenv("SCARECROW_DEBUG", raising=False)
    assert native_bridge_module._debug_requested(False) is False
    assert native_bridge_module._debug_requested(True) is True
    for falsey in ("", "0", "false", "no", "off"):
        monkeypatch.setenv("SCARECROW_DEBUG", falsey)
        assert native_bridge_module._debug_requested(False) is False, falsey
    monkeypatch.setenv("SCARECROW_DEBUG", "1")
    assert native_bridge_module._debug_requested(False) is True


def test_worker_command_propagates_debug() -> None:
    """The worker runs the capture code, so the flag has to reach it."""
    plain = native_bridge_module._worker_command(Path("/tmp/scarecrow.sock"))
    assert "--debug" not in plain
    debugged = native_bridge_module._worker_command(
        Path("/tmp/scarecrow.sock"), debug=True
    )
    assert debugged[-1] == "--debug"


def test_configure_bridge_logging_writes_warnings(tmp_path, monkeypatch) -> None:
    import logging

    log_path = tmp_path / ".logs" / "scarecrow-bridge.log"
    monkeypatch.setattr(
        native_bridge_module.logging_setup,
        "_bridge_log_path",
        lambda *, worker: log_path,
    )
    previous = logging.root.handlers[:]
    previous_level = logging.root.level
    try:
        assert (
            native_bridge_module._configure_bridge_logging(worker=True, debug=False)
            == log_path
        )
        logging.getLogger("scarecrow.test").warning("aec branch marker")
        logging.getLogger("scarecrow.test").debug("verbose marker")
        for handler in logging.root.handlers:
            handler.flush()
        contents = log_path.read_text()
    finally:
        for handler in logging.root.handlers:
            handler.close()
        logging.root.handlers = previous
        logging.root.setLevel(previous_level)
    assert "aec branch marker" in contents
    assert "verbose marker" not in contents, "DEBUG is opt-in"
    assert oct(log_path.stat().st_mode)[-3:] == "600"


def test_configure_bridge_logging_survives_an_unwritable_location(
    tmp_path, monkeypatch
) -> None:
    """Losing diagnostics must never stop the bridge from serving."""
    blocked = tmp_path / "not-a-dir"
    blocked.write_text("")
    monkeypatch.setattr(
        native_bridge_module.logging_setup,
        "_bridge_log_path",
        lambda *, worker: blocked / ".logs" / "scarecrow-bridge.log",
    )
    assert (
        native_bridge_module._configure_bridge_logging(worker=True, debug=False) is None
    )


def test_startup_phase_diagnostics_are_static_and_nonfatal(monkeypatch) -> None:
    writes = []

    def capture_write(descriptor: int, payload: bytes) -> int:
        writes.append((descriptor, payload))
        return len(payload)

    monkeypatch.setattr(native_bridge_module.logging_setup.os, "write", capture_write)
    assert native_bridge_module.logging_setup._emit_startup_phase(
        "worker_permission_repair"
    )
    assert writes == [(2, b"SCARECROW_STARTUP phase=worker_permission_repair\n")]
    writes.clear()
    assert not native_bridge_module.logging_setup._emit_startup_phase(
        "worker_permission_repair owner=Dave /private/secret"
    )
    assert not native_bridge_module.logging_setup._emit_startup_phase(["owner data"])
    assert writes == []

    def closed_stderr(_descriptor: int, _payload: bytes) -> int:
        raise OSError("closed pipe details are not diagnostic content")

    monkeypatch.setattr(native_bridge_module.logging_setup.os, "write", closed_stderr)
    assert not native_bridge_module.logging_setup._emit_startup_phase(
        "worker_socket_bound"
    )

    supervisor = (
        Path(__file__).parents[1] / "scarecrow/native_bridge/supervisor.py"
    ).read_text()
    server = (
        Path(__file__).parents[1] / "scarecrow/native_bridge/server.py"
    ).read_text()
    assert supervisor.index('"bridge_log_configuring"') < supervisor.index(
        "_configure_bridge_logging(worker=args.worker"
    )
    assert supervisor.index('"worker_permission_repair"') < supervisor.index(
        "_restrict_recording_permissions(config.DEFAULT_RECORDINGS_DIR)"
    )
    assert supervisor.index('"worker_runtime_recovery"') < supervisor.index(
        "server = NativeBridgeServer("
    )
    assert server.index('"worker_socket_bind"') < server.index(
        "server.bind(str(self.socket_path))"
    )
    assert server.index('"worker_socket_bound"') > server.index("server.listen(1)")


def test_native_startup_phase_allowlist_matches_python() -> None:
    """Native and Python recognize the same literal startup phase names."""
    native_source = (
        Path(__file__).parents[1]
        / "native/ScarecrowMac/ScarecrowBridgeStartupDiagnostics.swift"
    ).read_text()
    match = re.search(
        r"private static let startupPhases: Set<String> = \[\n(?P<body>.*?)\n    \]",
        native_source,
        re.DOTALL,
    )
    assert match is not None, "startup phases must remain a static Swift list"
    entries = [
        line.strip() for line in match.group("body").splitlines() if line.strip()
    ]
    phases = []
    for entry in entries:
        literal = re.fullmatch(r'"([a-z][a-z0-9_]*)",?', entry)
        assert literal is not None, f"phase entry must be a string literal: {entry!r}"
        phases.append(literal.group(1))
    assert len(phases) == len(set(phases)), "native startup phases must be unique"
    assert set(phases) == native_bridge_module.logging_setup._STARTUP_PHASES


def _worker_main(monkeypatch, tmp_path, server_class, caplog):
    """Run ``supervisor.main`` as a worker against a fake server class."""
    from scarecrow.native_bridge import supervisor

    monkeypatch.setattr(supervisor, "_configure_bridge_logging", lambda **_kw: None)
    monkeypatch.setattr(supervisor, "_restrict_recording_permissions", lambda _p: None)
    monkeypatch.setattr(supervisor, "_emit_startup_phase", lambda _phase: None)
    monkeypatch.setattr(supervisor, "NativeBridgeServer", server_class)
    monkeypatch.setattr(supervisor.log, "propagate", True)
    caplog.set_level("DEBUG", logger="scarecrow.native_bridge")
    return supervisor.main(["--worker", "--socket", str(tmp_path / "s.sock")])


def _fake_server(*, serve_error=None, close_error=None, owner_exited=False):
    class FakeServer:
        def __init__(self, *_args, **_kwargs) -> None:
            self.owner_exited = owner_exited

        def serve_forever(self) -> None:
            if serve_error is not None:
                raise serve_error

        def close(self, *, wait_timeout: float) -> None:
            assert (
                wait_timeout == native_bridge_module.supervisor.WORKER_EXIT_WAIT_TIMEOUT
            )
            if close_error is not None:
                raise close_error

    return FakeServer


def _logged_exceptions(caplog) -> list[BaseException]:
    return [r.exc_info[1] for r in caplog.records if r.exc_info and r.exc_info[1]]


def test_worker_serve_failure_is_logged_with_traceback_and_exits_one(
    monkeypatch, tmp_path, caplog
) -> None:
    boom = RuntimeError("boom")
    status = _worker_main(monkeypatch, tmp_path, _fake_server(serve_error=boom), caplog)
    assert status == 1
    assert _logged_exceptions(caplog) == [boom]
    assert "bridge worker serve loop failed" in caplog.text


def test_worker_owner_gone_close_failure_is_logged_and_exits_zero(
    monkeypatch, tmp_path, caplog
) -> None:
    timeout = TimeoutError("close timed out")
    server = _fake_server(close_error=timeout, owner_exited=True)
    status = _worker_main(monkeypatch, tmp_path, server, caplog)
    assert status == 0
    assert _logged_exceptions(caplog) == [timeout]
    assert "bridge worker shutdown failed" in caplog.text


def test_worker_close_failure_without_owner_exit_exits_one(
    monkeypatch, tmp_path, caplog
) -> None:
    status = _worker_main(
        monkeypatch, tmp_path, _fake_server(close_error=OSError("x")), caplog
    )
    assert status == 1


def test_worker_signal_stop_exits_zero_even_if_close_fails(
    monkeypatch, tmp_path, caplog
) -> None:
    server = _fake_server(serve_error=KeyboardInterrupt(), close_error=OSError("x"))
    assert _worker_main(monkeypatch, tmp_path, server, caplog) == 0


def test_worker_clean_serve_and_close_exits_zero_without_errors(
    monkeypatch, tmp_path, caplog
) -> None:
    assert _worker_main(monkeypatch, tmp_path, _fake_server(), caplog) == 0
    assert not [r for r in caplog.records if r.levelno >= 40]


def test_owner_watchdog_flags_exit_and_logs_failed_close(monkeypatch, caplog) -> None:
    caplog.set_level("DEBUG", logger="scarecrow.native_bridge")
    from scarecrow.native_bridge.logging_setup import log

    monkeypatch.setattr(log, "propagate", True)
    failure = TimeoutError("close timed out")

    def failing_close() -> None:
        raise failure

    server = NativeBridgeServer.__new__(NativeBridgeServer)
    server.owner_exited = False
    server.owner_pids = (4242,)
    server._stop = threading.Event()
    server._process_is_alive = lambda _pid: False
    server.close = failing_close
    server._watch_owners()
    assert server.owner_exited is True
    assert "bridge owner-exit shutdown failed" in caplog.text
    assert _logged_exceptions(caplog) == [failure]

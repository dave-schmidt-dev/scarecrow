"""Native entrypoint termination and actual synthetic capture startup causality."""

from __future__ import annotations

import contextlib
import json
import os
import select
import signal
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from tests import native_pipeline_harness as native


@pytest.fixture(autouse=True)
def _owned_startup_recordings_root(tmp_path, monkeypatch):
    """Every direct main call is restricted to test-owned recordings."""
    from scarecrow.config import config

    monkeypatch.setattr(config, "DEFAULT_RECORDINGS_DIR", tmp_path / "recordings")


# This subprocess uses actual native source/owner/runtime/server. Only hardware
# and neural RPC are synthetic through the already-qualified shared harness.
_CHILD = r"""
import asyncio, json, os, signal, sys, time
from pathlib import Path
from scarecrow.native_bridge import supervisor
from scarecrow.native_bridge.server import NativeBridgeServer
from tests.native_pipeline_harness import native_pipeline
root = Path(sys.argv[2])
from scarecrow.config import config
config.DEFAULT_RECORDINGS_DIR = root
signal.signal(signal.SIGINT, signal.default_int_handler)
mode = sys.argv[3]
supervisor._configure_bridge_logging = lambda **kwargs: None
if sys.argv[1] == "parent":
    supervisor._worker_command = lambda *args, **kwargs: [
        sys.executable, __file__, "worker", str(root), mode]
    if mode == "forced":
        supervisor._WORKER_STOP_GRACE = 0.15
    result = supervisor.main(["--socket", str(root / "bridge.sock")])
    (root / "parent.json").write_text(json.dumps({"result": result}))
    raise SystemExit(result)
async def run():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw, system, aec, session = (
            owner.audio_recorder, owner.sys_capture, owner.aec_capture, owner.session)
        close = system._sound_file.close
        close_calls = 0
        def closing():
            nonlocal close_calls
            close_calls += 1
            (root / "closing").write_text("entered")
            if mode == "delayed":
                time.sleep(2.25)
            if mode == "failed":
                close()
                raise OSError("synthetic close failure")
            close()
        system._sound_file.close = closing
        if mode == "forced":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            print("READY", flush=True)
            while True:
                time.sleep(0.1)
        runtime_shutdown = owner._runtime.shutdown
        runtime_shutdown_calls = 0
        def shutdown():
            nonlocal runtime_shutdown_calls
            runtime_shutdown_calls += 1
            runtime_shutdown()
        owner._runtime.shutdown = shutdown
        server = NativeBridgeServer(root / "bridge.sock", runtime=owner._runtime)
        supervisor.NativeBridgeServer = lambda *args, **kwargs: server
        server_close = server.close
        server_close_calls = 0
        def closed(**kwargs):
            nonlocal server_close_calls
            server_close_calls += 1
            server_close(**kwargs)
        server.close = closed
        signal.signal(signal.SIGINT, signal.default_int_handler)
        start = server.start
        ready = False
        def started():
            nonlocal ready
            start()
            if not ready:
                ready = True
                print("READY", flush=True)
        server.start = started
        result = supervisor.main(["--worker", "--socket", str(root / "bridge.sock")])
        failure = owner._terminal_error
        receipt = {
            "result": result, "server_stopped": server.stopped,
            "close_calls": close_calls, "server_close_calls": server_close_calls,
            "runtime_shutdown_calls": runtime_shutdown_calls,
            "socket_exists": server.socket_path.exists(),
            "source_closed": bool(aec._terminal_outcome and aec._terminal_outcome.ok),
            "system_closed": system.is_durably_closed,
            "raw_closed": raw.is_durably_closed,
            "retained": owner.sys_capture is system,
            "failed": failure is not None,
            "incomplete": system._incomplete_marker_path.exists(),
            "active": (session.session_dir / ".active").exists(),
            "postprocessing_pending": owner.post_processing_pending,
        }
        (root / "worker.json").write_text(json.dumps(receipt))
asyncio.run(run())
"""


@contextlib.contextmanager
def _child(tmp_path, *, parent=False, mode="healthy"):
    script = tmp_path / "driver.py"
    script.write_text(_CHILD)
    # The short Unix-socket path is needed on macOS; all bytes are synthetic.
    import tempfile

    with tempfile.TemporaryDirectory(prefix="sc-signal-") as directory:
        root = Path(directory)
        process = subprocess.Popen(
            [
                sys.executable,
                str(script),
                "parent" if parent else "worker",
                str(root),
                mode,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            cwd=Path(__file__).resolve().parent.parent,
            env={**os.environ, "PYTHONPATH": str(Path.cwd())},
        )
        try:
            assert select.select([process.stdout], [], [], 8)[0], "no child readiness"
            assert process.stdout.readline().strip() == "READY"
            yield process, root
        finally:
            # Own the entire synthetic subprocess group, including a child
            # left behind by a failing parent; never discover unrelated PIDs.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate(timeout=8)


def test_main_finally_uses_app_cleanup_hook(tmp_path):
    """Legacy hook name: native main/server closes real sources on Ctrl+C."""
    with _child(tmp_path) as (process, root):
        process.send_signal(signal.SIGINT)
        _, stderr = process.communicate(timeout=8)
        assert process.returncode == 0, stderr
        result = json.loads((root / "worker.json").read_text())
        assert result["source_closed"] and result["system_closed"]
        assert result["raw_closed"] and result["server_stopped"]
        assert result["close_calls"] == result["runtime_shutdown_calls"] == 1
        # Loop and main finally both close; a signal landing before the serve
        # loop enters its try leaves only main's close. Either is complete.
        assert result["server_close_calls"] in (1, 2) and result["server_stopped"]
        assert not result["socket_exists"]
        assert result["active"] and result["postprocessing_pending"]


@pytest.mark.parametrize("termination", [signal.SIGTERM, signal.SIGHUP])
def test_main_registers_sigterm_handler_that_triggers_cleanup(tmp_path, termination):
    with _child(tmp_path) as (process, root):
        process.send_signal(termination)
        _, stderr = process.communicate(timeout=8)
        assert process.returncode == 0, stderr
        result = json.loads((root / "worker.json").read_text())
        assert result["source_closed"] and result["system_closed"]
        assert result["raw_closed"] and not result["incomplete"]
        assert result["close_calls"] == result["runtime_shutdown_calls"] == 1
        # Loop and main finally both close; a signal landing before the serve
        # loop enters its try leaves only main's close. Either is complete.
        assert result["server_close_calls"] in (1, 2) and result["server_stopped"]
        assert not result["socket_exists"]
        assert result["active"] and result["postprocessing_pending"]


async def test_main_builds_mic_tap_aggregate_before_scarecrow_app(monkeypatch):
    """Native ordering is allocation before InputStream construction, not app."""
    order = []
    replace, constructor = native.replace, native.SyntheticInputStream.__init__

    def allocated(*args, **kwargs):
        handle = replace(*args, **kwargs)
        order.append(("aggregate", handle))
        return handle

    def opened(stream, **kwargs):
        assert order and order[0][0] == "aggregate"
        order.append(("input", stream))
        constructor(stream, **kwargs)

    monkeypatch.setattr(native, "replace", allocated)
    monkeypatch.setattr(native.SyntheticInputStream, "__init__", opened)
    async with native.native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert [name for name, _ in order] == ["aggregate", "input", "input"]
        assert owner.aec_capture._handle is order[0][1]
        assert owner.sys_capture._writer_thread.is_alive()


async def test_main_warns_when_sys_audio_creation_fails():
    from scarecrow.capture_lifecycle import OperationKind

    async with native.native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner.stop()
        owner.reset_terminal_latch_for_new_session()
        events = []
        owner._runtime.bind_event_sink(events.append)
        with patch.object(owner, "_aggregate_factory", return_value=None):
            outcome = owner._runtime.dispatch_capture_operation(
                OperationKind.START, lambda token: owner.start({})
            ).wait(3)
        assert outcome.ok
        assert owner.sys_capture is None and owner._far_sink_holder.target is None
        assert any("System audio unavailable" in str(event.payload) for event in events)
        assert owner.audio_recorder.is_recording


async def test_main_no_sys_audio_still_prebuilds_aec_aggregate_without_sys_warning():
    from scarecrow.audio_tap import MicTapHandle

    handle = MicTapHandle(
        1,
        "synthetic",
        2,
        "synthetic-aggregate",
        "synthetic",
        3,
        "synthetic-mic",
        1,
        1,
        48000,
    )
    from scarecrow.capture_lifecycle import OperationKind

    async with native.native_pipeline(
        sys_audio=False, with_runtime=True, preset_handle=handle, start=False
    ) as owner:
        events = []
        owner._runtime.bind_event_sink(events.append)
        outcome = owner._runtime.dispatch_capture_operation(
            OperationKind.START, lambda token: owner.start({})
        ).wait(3)
        assert outcome.ok
        assert owner.aec_capture._handle is handle
        assert owner.sys_capture is None
        assert owner.audio_recorder.is_recording
        assert not any(
            "System audio unavailable" in str(event.payload) for event in events
        )


async def test_native_missing_mic_tap_retains_unqualified_raw_capture():
    """Retired banner disposition: prove unqualified raw-only missing-handle state."""
    async with native.native_pipeline(
        sys_audio=False, with_runtime=True, prepare_aggregate=False
    ) as owner:
        assert owner.audio_recorder.is_recording and owner.sys_capture is None
        assert owner._system_capture_mode == "legacy_unqualified"
        # No fabricated success: this hardware fixture has no aggregate.
        assert owner.aec_capture._handle is None
        assert owner.aec_capture._stream is None
        assert owner._stt_source() is owner.audio_recorder


def test_main_calls_preload_batch_model():
    """Retired startup sequencing; retained shared method sends actual warm ping."""
    from scarecrow.transcriber import Transcriber

    transcriber = Transcriber()
    transcriber.prepare()
    with patch("scarecrow.transcriber.client.stt_pcm", return_value="") as rpc:
        transcriber.preload_batch_model()
    rpc.assert_called_once()
    assert len(rpc.call_args.args[0]) == transcriber._cfg.SAMPLE_RATE
    assert transcriber._warmed
    transcriber.shutdown()


def test_supervisor_allows_actual_close_beyond_two_seconds(tmp_path):
    with _child(tmp_path, parent=True, mode="delayed") as (process, root):
        process.send_signal(signal.SIGINT)
        _, stderr = process.communicate(timeout=8)
        assert process.returncode == 0, stderr
        assert (root / "closing").exists()
        assert (root / "worker.json").exists(), "parent killed admitted source close"
        result = json.loads((root / "worker.json").read_text())
        assert result["source_closed"] and result["system_closed"]
        assert result["raw_closed"] and not result["incomplete"]
        assert not result["socket_exists"]
        assert result["active"] and result["postprocessing_pending"]
        assert json.loads((root / "parent.json").read_text())["result"] == 0


def test_signal_failed_close_retains_evidence_without_zero_exit_durability(tmp_path):
    with _child(tmp_path, mode="failed") as (process, root):
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=8)
        result = json.loads((root / "worker.json").read_text())
        # Runtime's existing contract logs capture failure and still shuts transport.
        assert process.returncode == 0 and result["server_stopped"]
        assert "capture teardown failed" in stderr
        assert result["failed"] and result["retained"] and not result["system_closed"]
        assert result["incomplete"] and result["active"]
        assert result["source_closed"] and result["raw_closed"]


def test_supervisor_forced_kill_is_bounded_and_visible(tmp_path):
    with _child(tmp_path, parent=True, mode="forced") as (process, root):
        process.send_signal(signal.SIGINT)
        _, stderr = process.communicate(timeout=8)
        assert process.returncode == 0
        assert "forcing worker termination" in stderr
        assert not (root / "worker.json").exists()
        assert (root / "parent.json").exists()


def test_main_restores_handlers_and_preserves_primary_cleanup_failure(monkeypatch):
    from scarecrow.native_bridge import supervisor

    before = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)}
    error = RuntimeError("primary synthetic cleanup failure")

    class Server:
        def serve_forever(self):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

        def close(self, *, wait_timeout):
            # Repeated terminal signal must not interrupt primary cleanup.
            signal.getsignal(signal.SIGHUP)(signal.SIGHUP, None)
            raise error

    monkeypatch.setattr(supervisor, "NativeBridgeServer", lambda *a, **k: Server())
    monkeypatch.setattr(supervisor, "_configure_bridge_logging", lambda **k: None)
    logged = []
    monkeypatch.setattr(
        supervisor.log,
        "exception",
        lambda *a, **k: logged.append(sys.exc_info()[1]),
    )
    # A signal stop exits 0; the cleanup failure is logged with its traceback,
    # not masked by the repeated signal's KeyboardInterrupt.
    assert supervisor.main(["--worker"]) == 0
    assert logged == [error]
    assert all(signal.getsignal(sig) is handler for sig, handler in before.items())


def test_main_non_main_thread_does_not_change_handlers(monkeypatch):
    from scarecrow.native_bridge import supervisor

    class Server:
        def serve_forever(self):
            return

        def close(self, *, wait_timeout):
            return

    before = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGHUP)}
    monkeypatch.setattr(supervisor, "NativeBridgeServer", lambda *a, **k: Server())
    monkeypatch.setattr(supervisor, "_configure_bridge_logging", lambda **k: None)
    results, errors = [], []

    def run():
        try:
            results.append(supervisor.main(["--worker"]))
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(2)
    assert not thread.is_alive() and not errors and results == [0]
    assert all(signal.getsignal(sig) is handler for sig, handler in before.items())

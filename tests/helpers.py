"""Shared test helpers — importable by any test module."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from unittest.mock import MagicMock


class _SynchronousExecutor:
    """Deterministic lifecycle executor for tests that need immediate results."""

    runs_inline = True

    def submit(self, fn: Callable[[], object]) -> Future[object]:
        future: Future[object] = Future()
        try:
            future.set_result(fn())
        except BaseException as exc:
            future.set_exception(exc)
        return future

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        """Match the executor shutdown surface; inline work has no queue."""


def _install_sync_teardown(app) -> None:
    """Inject an inline executor without bypassing lifecycle admission.

    Production rebuilds retain CaptureLifecycle's thread-pool executor. Tests
    use this deterministic executor so lifecycle lease, rollback, completion,
    and error behavior remain part of the exercised path.
    """
    app._runtime_owner.lifecycle.replace_executor(_SynchronousExecutor())


def _mock_sys_capture() -> MagicMock:
    """Return a mock SystemAudioCapture that doesn't touch hardware."""
    mock = MagicMock()
    mock.is_recording = True
    mock.is_paused = False
    mock.peak_level = 0.0
    mock.rms_level = 0.0
    mock.buffer_seconds = 0.0
    # INV-6 surfacing properties — real SystemAudioCapture returns bool/int here,
    # so mirror _mock_recorder's _disk_write_failed default and avoid MagicMock
    # attributes leaking into _check_recorder_warnings' `frames_dropped > 0`.
    mock.disk_write_failed = False
    mock.frames_dropped = 0
    mock.start.return_value = None
    mock.stop.return_value = None
    mock.pause.return_value = None
    mock.resume.return_value = None
    mock.drain_to_silence.return_value = None
    mock.drain_buffer.return_value = None
    # B1.3: pause_drain/_boundary_drain_unconditional/_boundary_drain_checked
    # now drain sys via drain_buffer_with_energies() instead of drain_buffer()
    # (flush_final's sys flush is the one deliberate exception — still
    # drain_buffer(), see batching.py). Default to "no buffered audio" so
    # tests that don't specifically exercise the B1.3 gate behave exactly as
    # they did when these sites called drain_buffer() — a bare MagicMock
    # auto-attribute would otherwise return a truthy, non-unpackable Mock and
    # crash _sys_gate_helper's callers.
    mock.drain_buffer_with_energies.return_value = None
    mock.is_durably_closed = True
    return mock


def _mock_transcriber() -> MagicMock:
    """Return a mock batch-only Transcriber."""
    mock = MagicMock()
    mock.is_ready = True
    mock.consecutive_failures = 0
    mock.shutdown.return_value = None

    def _shutdown(timeout=5):
        mock.is_ready = False
        return None

    mock.shutdown.side_effect = _shutdown
    return mock


def _mock_recorder() -> MagicMock:
    """Return a mock AudioRecorder that doesn't touch hardware."""
    mock = MagicMock()
    mock.is_recording = True
    mock.is_paused = False
    mock.peak_level = 0.0
    mock.seconds_since_last_callback = 0.0
    mock.buffer_seconds = 0.0
    mock._last_warning = None
    mock._disk_write_failed = False
    mock.default_device_changed = False
    # _check_device_loss liveness surface — default "healthy" so tests not
    # exercising that watchdog aren't affected (mirrors _mock_sys_capture's
    # is_alive/has_received_callback/_start_monotonic defaults).
    mock.has_received_callback = True
    mock._start_monotonic = 0.0
    # #34 fast-detect surface — default "not dead" for the same reason: a
    # bare MagicMock auto-vivifies `.is_stream_dead` as a truthy child Mock,
    # which would defeat _check_device_loss's `and not stream_dead` guards
    # and force an unwanted restart in every test that doesn't set this
    # explicitly.
    mock.is_stream_dead = False
    # #37 fast-detect surface — default "positively active" so tests not
    # exercising the callback_stalled branch aren't affected. Combined with
    # the seconds_since_last_callback=0.0 default above (< _CALLBACK_STALL_
    # THRESHOLD), callback_stalled stays False by default regardless.
    mock.is_stream_active = True
    mock.start.return_value = None
    mock.stop.return_value = MagicMock()
    mock.drain_to_silence.return_value = None
    mock.drain_buffer.return_value = None
    # A1.3: pause_drain/_boundary_drain_unconditional/_boundary_drain_checked
    # now drain mic via drain_buffer_with_energies() instead of drain_buffer()
    # too (mirrors B1.3's identical sys fix above — flush_final's mic flush
    # is the one deliberate exception, still drain_buffer(), see
    # batching.py). Default to "no buffered audio" so tests that don't
    # specifically exercise the A1.3 gate behave exactly as they did when
    # these sites called drain_buffer() — a bare MagicMock auto-attribute
    # would otherwise return a truthy, non-unpackable Mock and crash
    # _mic_abs_floor_gate_helper's callers.
    mock.drain_buffer_with_energies.return_value = None
    return mock


def _app(with_transcriber: bool = False):
    """Return a ScarecrowApp, optionally with a mock transcriber."""
    from scarecrow.app import ScarecrowApp

    if with_transcriber:
        app = ScarecrowApp(transcriber=_mock_transcriber())
        app._preflight_check = lambda: True  # type: ignore[method-assign]
        return app
    return ScarecrowApp()


def _sys_app(**kwargs):
    """Return a ScarecrowApp with sys_audio=True and a ready transcriber."""
    from scarecrow.app import ScarecrowApp

    # Provide the same pre-created aggregate handle that production startup
    # passes into the first AEC instance.
    kwargs.setdefault(
        "mic_tap_handle",
        MagicMock(
            device_index=3,
            aggregate_id=2,
            aggregate_uid="com.scarecrow.mictap-test",
            sample_rate=48000,
        ),
    )
    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=True, **kwargs)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    return app


def _read_jsonl(path) -> list[dict]:
    """Read a JSONL file and return a list of dicts."""
    import json

    lines = path.read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(line) for line in lines]

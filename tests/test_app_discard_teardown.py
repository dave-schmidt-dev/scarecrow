"""A.1b — discard-teardown of a built-but-not-installed resource (hermetic).

A.1a's ``_rebuild_generation`` guard makes a stale ``_done``/``_err`` a
no-op *install* — but a no-op install alone would LEAK the resource a
worker already built (and, for ``AudioRecorder``/``SystemAudioCapture``,
started): the writer thread is ``daemon=True``, so an abandoned recorder's
WAV is silently truncated (INV-1). A.1b adds a ``discard`` teardown at both
trigger points:

1. The executor's own ``worker.is_cancelled`` branch inside
   ``_run_teardown_off_loop`` — runs INLINE, still off the event loop
   (blocking is safe there), and must NEVER use ``call_from_thread`` (the
   loop may already be torn down by the time a worker notices it was
   cancelled during shutdown).
2. Each dispatch site's OWN ``_done`` generation-staleness branch — this
   runs ON THE LOOP (via ``call_from_thread``), so its discard is re-
   dispatched off-loop via ``_discard_off_loop`` (``run_worker(...,
   thread=True)``, no on-complete marshal — same "never call_from_thread
   here" constraint, satisfied by never blocking the loop waiting on it).

These tests drive the REAL ``_run_teardown_off_loop``/``_discard_off_loop``
machinery (never a synchronous fake) so a dropped discard would actually
surface, per (a)/(b)/(c) below.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scarecrow.app import AppState, ScarecrowApp
from scarecrow.recorder import AudioRecorder
from tests.helpers import _app, _mock_recorder


@pytest.fixture()
def mock_sd():
    """Patch sounddevice so no real audio hardware is touched."""
    mock = MagicMock()
    mock_stream = MagicMock()
    mock.InputStream.return_value = mock_stream
    with patch.dict("sys.modules", {"sounddevice": mock}):
        yield mock, mock_stream


@pytest.fixture()
def mock_sf():
    """Patch soundfile so no real files are written."""
    mock = MagicMock()
    mock_file = MagicMock()
    mock.SoundFile.return_value = mock_file
    with patch.dict("sys.modules", {"soundfile": mock}):
        yield mock, mock_file


# ---------------------------------------------------------------------------
# (a) Executor's own `worker.is_cancelled` branch discards a real, started
#     AudioRecorder rather than leaking it.
# ---------------------------------------------------------------------------


async def test_executor_cancel_branch_discards_started_recorder(
    tmp_path: Path, mock_sd, mock_sf
) -> None:
    """A real, started ``AudioRecorder`` built by an off-loop worker that
    gets cancelled before ``on_complete`` runs must be durably closed by the
    executor's ``worker.is_cancelled`` discard branch — not leaked with a
    still-open SoundFile handle and a live daemon writer thread (INV-1)."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        recorder = AudioRecorder(tmp_path / "seg.wav")

        def _blocking():
            recorder.start()
            return recorder

        on_complete = MagicMock()
        discard = MagicMock(side_effect=lambda result: app._discard_resources(result))
        on_cancel = MagicMock()
        fake_worker = MagicMock(is_cancelled=True)

        with patch("scarecrow.app.get_current_worker", return_value=fake_worker):
            app._run_teardown_off_loop(
                _blocking,
                on_complete,
                discard=discard,
                on_cancel=on_cancel,
                label="test_cancel",
            )
            await pilot.app.workers.wait_for_complete()

        # Cancelled: on_complete (the would-be install) must never run.
        on_complete.assert_not_called()
        discard.assert_called_once_with(recorder)
        on_cancel.assert_called_once_with()
        # The abandoned recorder must be durably closed (writer thread
        # flushed + joined), not left dangling — INV-1.
        assert recorder.is_durably_closed
        assert recorder._writer_thread is None


# ---------------------------------------------------------------------------
# (b) Concurrent discard-quit cleanup vs. a worker's own discard must
#     serialize under `_shutdown_lock` (CR-3) — never overlap.
# ---------------------------------------------------------------------------


async def test_discard_and_cleanup_serialize_under_shutdown_lock() -> None:
    """``_discard_resources`` and ``cleanup_after_exit`` share the SAME
    ``_shutdown_lock`` RLock (app.py ~554). A concurrent discard-quit
    cleanup and an in-flight worker's own discard must never execute their
    teardown critical sections at the same time (no double-free window)."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        intervals: list[tuple[str, float, float]] = []
        intervals_lock = threading.Lock()

        class SlowResource:
            def stop(self) -> None:
                start = time.monotonic()
                time.sleep(0.05)
                end = time.monotonic()
                with intervals_lock:
                    intervals.append(("discard", start, end))

        def _fake_cleanup(*, include_ui: bool = False, discard: bool = False) -> None:
            # Mirrors the REAL cleanup_after_exit's `with self._shutdown_lock:`
            # wrap (app.py ~3767) without touching real hardware.
            with app._shutdown_lock:
                start = time.monotonic()
                time.sleep(0.05)
                end = time.monotonic()
                with intervals_lock:
                    intervals.append(("cleanup", start, end))

        resource = SlowResource()

        with patch.object(app, "cleanup_after_exit", side_effect=_fake_cleanup):
            t1 = threading.Thread(target=app._discard_resources, args=(resource,))
            t2 = threading.Thread(target=app.cleanup_after_exit)
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)

        assert not t1.is_alive()
        assert not t2.is_alive()
        assert len(intervals) == 2
        (_, _s1, e1), (_, s2, _e2) = sorted(intervals, key=lambda item: item[1])
        assert e1 <= s2, (
            f"overlapping critical sections under _shutdown_lock: {intervals}"
        )


# ---------------------------------------------------------------------------
# (c) Quit-during-successful-rebuild: the worker built fresh recorders, but
#     generation moved on before `_done` ran on the loop — the built
#     recorder must be discarded, not merely left uninstalled. A.1a's own
#     tests only assert no-install; this is the no-LEAK gap A.1b closes.
# ---------------------------------------------------------------------------


async def test_quit_during_successful_rebuild_discards_built_recorder(
    tmp_path: Path, mock_sd, mock_sf
) -> None:
    """A real, started replacement ``AudioRecorder`` built by
    ``_finalize_rotation``'s worker, whose ``_done`` fires AFTER the
    generation moved on (quit landed mid-flight), must be torn down by
    ``_done``'s own ``_discard_off_loop`` dispatch rather than leaked."""
    built: list[AudioRecorder] = []

    class TrackedAudioRecorder(AudioRecorder):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            built.append(self)

    # Keep the ORIGINAL still-@work(thread=True)-decorated method (mirrors
    # tests/test_app_shutdown.py's `instrumented` wrapper) so the real
    # worker dispatch (and thus a real `get_current_worker()` context)
    # still happens — only `blocking_fn` is wrapped to inject the race.
    orig = ScarecrowApp._run_teardown_off_loop

    def _race_after_blocking(
        self, blocking_fn, on_complete, *, on_error=None, discard=None, label=""
    ):
        def _wrapped_blocking():
            result = blocking_fn()
            # The exact race A.1a's guard exists for: state moves on (here,
            # simulating quit intent) the instant AFTER the worker finished
            # building — but BEFORE the on-loop `_done` runs.
            self._rebuild_generation += 1
            return result

        return orig(
            self,
            _wrapped_blocking,
            on_complete,
            on_error=on_error,
            discard=discard,
            label=label,
        )

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        old_recorder = _mock_recorder()
        app._session = MagicMock()
        app._session.audio_path_for_segment.return_value = tmp_path / "seg1.wav"
        app._audio_recorder = old_recorder
        app._sys_capture = None
        app._mic_device_id = None
        app._tap_handle = None
        app._current_segment = 0
        app._rotation_pending = True
        app.state = AppState.RECORDING

        with (
            patch.object(ScarecrowApp, "_run_teardown_off_loop", _race_after_blocking),
            patch("scarecrow.capture.AudioRecorder", TrackedAudioRecorder),
        ):
            app._finalize_rotation()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()
            # _done's stale branch re-dispatches discard via
            # _discard_off_loop -> run_worker(...) — wait for THAT worker too.
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()

        assert built, "no replacement AudioRecorder was built"
        new_recorder = built[-1]

        # No-op install (A.1a): the old recorder must still be installed.
        assert app._audio_recorder is old_recorder
        # No-LEAK (A.1b): the built-but-never-installed recorder must be
        # durably closed, not left with a live writer thread / open file.
        assert new_recorder.is_durably_closed
        assert new_recorder._writer_thread is None

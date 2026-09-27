"""
In-flight system-audio future bookkeeping (source/elapsed preservation, no double-write)
and the discard-quit execution path: relocation failure reporting, discard-mode success,
active-marker release, and marker survival when relocation fails.
"""

from __future__ import annotations

import contextlib
from pathlib import Path

import numpy as np
from textual.worker import WorkerCancelled

from scarecrow import shutdown
from scarecrow.app import AppState, ScarecrowApp
from tests.helpers import (
    _mock_recorder,
    _mock_transcriber,
    _read_jsonl,
)

# ---------------------------------------------------------------------------
# Bug fixes: in-flight sys futures keep correct source/elapsed at shutdown,
# and already-recorded futures are not written twice.
# ---------------------------------------------------------------------------


def test_in_flight_sys_result_keeps_source_and_elapsed(tmp_path: Path) -> None:
    """In-flight sys future must be recorded with source='sys' and the
    original batch_elapsed, not with defaults from the shutdown path."""
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    mock_recorder = _mock_recorder()
    mock_recorder.drain_buffer.return_value = None

    transcriber = _mock_transcriber()
    transcriber.transcribe_batch.return_value = "sys in-flight text"

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(transcriber=transcriber, cfg=cfg)
    app._runtime_capture.update_resources(mic=mock_recorder)
    app._runtime_capture.update_resources(session=real_session)
    app._reactive_state = AppState.RECORDING

    app._batch.submit("sys", np.zeros(16000), 42)
    app.cleanup_after_exit()

    events = _read_jsonl(real_session.transcript_path)
    transcript_events = [e for e in events if e.get("type") == "transcript"]
    matching = [
        e for e in transcript_events if "sys in-flight text" in e.get("text", "")
    ]
    assert matching, "Expected 'sys in-flight text' to appear in transcript"
    assert matching[0]["source"] == "sys", (
        f"Expected source='sys', got '{matching[0]['source']}'"
    )
    assert matching[0]["elapsed"] == 42, (
        f"Expected elapsed=42, got {matching[0]['elapsed']}"
    )


def test_already_recorded_future_not_written_twice(tmp_path: Path) -> None:
    """A future whose callback already fired must not produce a duplicate
    transcript entry during the shutdown flush."""
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    mock_recorder = _mock_recorder()
    mock_recorder.drain_buffer.return_value = None

    transcriber = _mock_transcriber()
    transcriber.transcribe_batch.return_value = "dedup text"

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(transcriber=transcriber, cfg=cfg)
    app._runtime_capture.update_resources(mic=mock_recorder)
    app._runtime_capture.update_resources(session=real_session)
    app._reactive_state = AppState.RECORDING

    app._batch.submit("mic", np.zeros(16000), 10)

    # Simulate the async callback having already fired and recorded the line
    app._record_transcript("dedup text", 10, source="mic", include_ui=False)

    # Now run shutdown — the same text must not be written again
    app.cleanup_after_exit()

    events = _read_jsonl(real_session.transcript_path)
    texts = [e.get("text", "") for e in events if e.get("type") == "transcript"]
    count = texts.count("dedup text")
    assert count == 1, f"Expected exactly 1 occurrence of 'dedup text', got {count}"


# ---------------------------------------------------------------------------
# INV-3: blocking teardown must never run on the Textual event-loop thread
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Task 4.1 — discard-quit must not report false success when the
# .discarded/ relocation fails
# ---------------------------------------------------------------------------


async def test_execute_discard_quit_reports_failure_when_relocation_fails(
    tmp_path: Path, monkeypatch
) -> None:
    """A discard whose ``.discarded/`` rename raises must NOT be reported as
    discarded: ``_discard_mode`` stays False, the session directory is left
    exactly where it was (never partially moved), and a real user-facing
    error is surfaced (log + status), naming the preserved path.
    """
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    original_dir = real_session.session_dir
    assert original_dir.exists()

    original_rename = Path.rename

    def failing_rename(self: Path, target):
        if self == original_dir:
            raise OSError("Simulated relocation failure (disk full)")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", failing_rename)

    app = ScarecrowApp(transcriber=_mock_transcriber())
    # Skip the real hardware preflight/auto-start entirely — this test only
    # cares about discard-quit's own rename bookkeeping, not recording.
    app._preflight_check = lambda: False  # type: ignore[method-assign]

    async with app.run_test() as pilot:
        app._runtime_capture.update_resources(session=real_session)
        app._reactive_state = AppState.RECORDING

        shutdown.execute_discard_quit(app)
        with contextlib.suppress(WorkerCancelled):
            await pilot.app.workers.wait_for_complete()
        await pilot.pause()

    # Must NOT claim success.
    assert app._discard_mode is False, (
        "Discard must not be reported as successful when the relocation raised"
    )
    # The session must remain intact and visible at its original path.
    assert original_dir.exists(), "Session directory must remain intact on failure"
    discarded_dir = original_dir.parent / ".discarded"
    assert not (discarded_dir / original_dir.name).exists(), (
        "Session must not appear under .discarded/ when the move failed"
    )
    # _completed_session must be left set so the non-discard shutdown
    # fallback in __main__.py can still process/report the intact session,
    # instead of it silently vanishing (Phase 2 gets skipped only on real
    # discard success).
    assert app._completed_session is real_session
    # A real, user-facing error must be surfaced, naming the preserved path.
    assert app._status_is_error is True
    assert "Discard failed" in app._status_message
    assert str(original_dir) in app._status_message


async def test_execute_discard_quit_sets_discard_mode_on_success(
    tmp_path: Path,
) -> None:
    """Confirm the happy path still reports 'discarded' and actually
    relocates the session on disk (not a mocked Session)."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    original_dir = real_session.session_dir
    assert original_dir.exists()

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: False  # type: ignore[method-assign]

    async with app.run_test() as pilot:
        app._runtime_capture.update_resources(session=real_session)
        app._reactive_state = AppState.RECORDING

        shutdown.execute_discard_quit(app)
        with contextlib.suppress(WorkerCancelled):
            await pilot.app.workers.wait_for_complete()
        await pilot.pause()

    assert app._discard_mode is True
    assert app._completed_session is None  # Phase 2 must be skipped
    assert not original_dir.exists(), "Session directory must be relocated"
    discarded_dir = original_dir.parent / ".discarded"
    assert (discarded_dir / original_dir.name).exists(), (
        "Session must be relocated under .discarded/ on success"
    )


async def test_execute_discard_quit_releases_active_marker_on_success(
    tmp_path: Path,
) -> None:
    """INV-5: a successful discard skips Phase 2 (post_exit_cleanup) entirely,
    so discard-quit itself must release the .active marker — otherwise
    nothing ever would, leaving it permanently stuck."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    original_dir = real_session.session_dir
    assert real_session.active_marker_path.exists()

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: False  # type: ignore[method-assign]

    async with app.run_test() as pilot:
        app._runtime_capture.update_resources(session=real_session)
        app._reactive_state = AppState.RECORDING

        shutdown.execute_discard_quit(app)
        with contextlib.suppress(WorkerCancelled):
            await pilot.app.workers.wait_for_complete()
        await pilot.pause()

    discarded_dir = original_dir.parent / ".discarded" / original_dir.name
    assert discarded_dir.exists()
    assert not (discarded_dir / ".active").exists(), (
        "the relocated (discarded) session must not carry a live .active "
        "marker — nothing will ever process it further (INV-5)"
    )


async def test_execute_discard_quit_relocation_failure_keeps_marker_live(
    tmp_path: Path, monkeypatch
) -> None:
    """If the .discarded/ rename fails, the .active marker must remain in
    place — the non-discard fallback (post_exit_cleanup, Phase 2) still runs
    against this session afterward and must see it as live for its whole
    duration (INV-5)."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    original_dir = real_session.session_dir

    original_rename = Path.rename

    def failing_rename(self: Path, target):
        if self == original_dir:
            raise OSError("Simulated relocation failure (disk full)")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", failing_rename)

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: False  # type: ignore[method-assign]

    async with app.run_test() as pilot:
        app._runtime_capture.update_resources(session=real_session)
        app._reactive_state = AppState.RECORDING

        shutdown.execute_discard_quit(app)
        with contextlib.suppress(WorkerCancelled):
            await pilot.app.workers.wait_for_complete()
        await pilot.pause()

    assert real_session.active_marker_path.exists(), (
        "marker must remain live after a failed discard — the normal-quit "
        "fallback (post_exit_cleanup) still needs to see this session as "
        "live throughout its own run"
    )

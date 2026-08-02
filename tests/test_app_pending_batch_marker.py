"""Tests for on_unmount's pending-batch-count surfacing (INV-6, P3·3.1).

Covers:
- ``_count_pending_batch_futures`` counts only non-done futures (built from
  ``BatchCoordinator.pending()``, deliberately NOT ``.reap()`` — see
  ``on_unmount``'s docstring-comment for why an unguarded ``on_warning()``
  call inside ``.reap()`` is unsafe mid-teardown).
- ``on_unmount`` writes the ``.pending_batch`` next-launch sentinel (tier 2)
  when work is still in flight, and skips it when nothing is pending.
- ``on_mount`` (via ``_check_pending_batch_marker``) reads, clears, and
  surfaces a prior run's marker via ``self.notify()``.
"""

from __future__ import annotations

import json
from concurrent.futures import Future
from unittest.mock import MagicMock, patch

from scarecrow.app import ScarecrowApp
from scarecrow.config import Config
from tests.helpers import _mock_recorder, _mock_transcriber


def _future(*, done: bool) -> Future[str | None]:
    fut: Future[str | None] = Future()
    if done:
        fut.set_result("transcribed text")
    return fut


def _app_with_recordings_dir(tmp_path, **kwargs) -> ScarecrowApp:
    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path)
    app = ScarecrowApp(transcriber=_mock_transcriber(), cfg=cfg, **kwargs)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    return app


# ---------------------------------------------------------------------------
# _count_pending_batch_futures
# ---------------------------------------------------------------------------


def test_count_pending_batch_futures_counts_only_not_done(tmp_path) -> None:
    app = _app_with_recordings_dir(tmp_path)
    futures = [
        _future(done=True),
        _future(done=False),
        _future(done=False),
        _future(done=True),
        _future(done=False),
    ]
    app._batch.pending = MagicMock(return_value=futures)

    assert app._count_pending_batch_futures() == 3


def test_count_pending_batch_futures_zero_when_all_done(tmp_path) -> None:
    app = _app_with_recordings_dir(tmp_path)
    app._batch.pending = MagicMock(
        return_value=[_future(done=True), _future(done=True)]
    )

    assert app._count_pending_batch_futures() == 0


def test_count_pending_batch_futures_zero_when_none_pending(tmp_path) -> None:
    app = _app_with_recordings_dir(tmp_path)
    app._batch.pending = MagicMock(return_value=[])

    assert app._count_pending_batch_futures() == 0


# ---------------------------------------------------------------------------
# on_unmount: marker write (tier 2)
# ---------------------------------------------------------------------------


def test_on_unmount_writes_marker_when_batch_work_pending(tmp_path) -> None:
    app = _app_with_recordings_dir(tmp_path)
    app._batch.pending = MagicMock(
        return_value=[_future(done=False), _future(done=False), _future(done=True)]
    )
    app._batch.shutdown = MagicMock()

    app.on_unmount()

    # Batch executor shutdown must still happen regardless of surfacing.
    app._batch.shutdown.assert_called_once_with(wait=False)

    marker_path = app._pending_batch_marker_path()
    assert marker_path.exists()
    data = json.loads(marker_path.read_text(encoding="utf-8"))
    assert data["pending_count"] == 2
    assert "timestamp" in data


def test_on_unmount_writes_no_marker_when_nothing_pending(tmp_path) -> None:
    app = _app_with_recordings_dir(tmp_path)
    app._batch.pending = MagicMock(return_value=[_future(done=True)])
    app._batch.shutdown = MagicMock()

    app.on_unmount()

    app._batch.shutdown.assert_called_once_with(wait=False)
    assert not app._pending_batch_marker_path().exists()


def test_on_unmount_marker_write_is_best_effort(tmp_path) -> None:
    """A write failure (e.g. unwritable recordings dir) must not prevent
    ``_batch.shutdown()`` from running — surfacing is best-effort, teardown
    is not optional."""
    app = _app_with_recordings_dir(tmp_path)
    app._batch.pending = MagicMock(return_value=[_future(done=False)])
    app._batch.shutdown = MagicMock()

    broken_path = MagicMock()
    broken_path.write_text.side_effect = OSError("disk full")
    app._pending_batch_marker_path = MagicMock(return_value=broken_path)  # type: ignore[method-assign]

    app.on_unmount()  # must not raise

    app._batch.shutdown.assert_called_once_with(wait=False)


# ---------------------------------------------------------------------------
# _check_pending_batch_marker (on_mount's read/clear/notify side)
# ---------------------------------------------------------------------------


def test_check_pending_batch_marker_notifies_and_clears(tmp_path) -> None:
    app = _app_with_recordings_dir(tmp_path)
    marker_path = app._pending_batch_marker_path()
    marker_path.write_text(
        json.dumps({"pending_count": 3, "timestamp": "2026-08-01T12:00:00"}),
        encoding="utf-8",
    )

    notifications: list[tuple[str, dict]] = []
    app.notify = lambda message, **kwargs: notifications.append((message, kwargs))  # type: ignore[method-assign]

    app._check_pending_batch_marker()

    assert not marker_path.exists()  # consumed
    assert len(notifications) == 1
    message, kwargs = notifications[0]
    assert "3 recordings were pending" in message
    assert kwargs.get("severity") == "warning"


def test_check_pending_batch_marker_singular_grammar(tmp_path) -> None:
    app = _app_with_recordings_dir(tmp_path)
    marker_path = app._pending_batch_marker_path()
    marker_path.write_text(
        json.dumps({"pending_count": 1, "timestamp": "2026-08-01T12:00:00"}),
        encoding="utf-8",
    )

    notifications: list[tuple[str, dict]] = []
    app.notify = lambda message, **kwargs: notifications.append((message, kwargs))  # type: ignore[method-assign]

    app._check_pending_batch_marker()

    message, _ = notifications[0]
    assert "1 recording was pending" in message


def test_check_pending_batch_marker_noop_when_absent(tmp_path) -> None:
    app = _app_with_recordings_dir(tmp_path)

    notifications: list[tuple[str, dict]] = []
    app.notify = lambda message, **kwargs: notifications.append((message, kwargs))  # type: ignore[method-assign]

    app._check_pending_batch_marker()

    assert notifications == []


def test_check_pending_batch_marker_handles_malformed_json(tmp_path) -> None:
    app = _app_with_recordings_dir(tmp_path)
    marker_path = app._pending_batch_marker_path()
    marker_path.write_text("not valid json {{{", encoding="utf-8")

    notifications: list[tuple[str, dict]] = []
    app.notify = lambda message, **kwargs: notifications.append((message, kwargs))  # type: ignore[method-assign]

    app._check_pending_batch_marker()  # must not raise

    assert notifications == []
    # Cleared even though malformed — a permanently-unparseable marker must
    # not nag the user (or log a warning) on every future launch.
    assert not marker_path.exists()


# ---------------------------------------------------------------------------
# End-to-end: on_mount surfaces a marker left by a prior on_unmount()
# ---------------------------------------------------------------------------


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_on_mount_surfaces_prior_run_marker(
    mock_session_cls, mock_recorder_cls, tmp_path
) -> None:
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session = MagicMock()
    mock_session.session_dir = tmp_path / "session"
    mock_session.audio_path = tmp_path / "session" / "audio.wav"
    mock_session.transcript_path = tmp_path / "session" / "transcript.jsonl"
    mock_session_cls.return_value = mock_session

    app = _app_with_recordings_dir(tmp_path)
    marker_path = app._pending_batch_marker_path()
    marker_path.write_text(
        json.dumps({"pending_count": 2, "timestamp": "2026-08-01T12:00:00"}),
        encoding="utf-8",
    )

    notifications: list[tuple[str, dict]] = []
    app.notify = lambda message, **kwargs: notifications.append((message, kwargs))  # type: ignore[method-assign]

    async with app.run_test() as pilot:
        await pilot.pause(delay=0.2)

    assert not marker_path.exists()
    assert any("2 recordings were pending" in msg for msg, _ in notifications)

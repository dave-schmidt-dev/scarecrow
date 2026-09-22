"""Shared transaction contracts for segment rotation."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest

from scarecrow.capture_lifecycle import CaptureLifecycle, OperationKind, OperationState
from scarecrow.capture_rotation import BuiltRecorders, RotationTransaction


def _transaction(old_mic=None, old_sys=None):
    new_mic = MagicMock(name="new_mic")
    new_sys = MagicMock(name="new_sys")

    def prepare(old_mic_recorder, _old_sys_capture, _next_segment, _device_id):
        if old_mic_recorder is not None:
            old_mic_recorder.stop()
        return BuiltRecorders(mic_recorder=new_mic, sys_capture=new_sys)

    worker = MagicMock(side_effect=prepare)
    transaction = RotationTransaction(
        old_mic_recorder=old_mic,
        old_sys_capture=old_sys,
        worker=worker,
        next_segment=2,
        mic_device_id=7,
    )
    return transaction, worker, new_mic, new_sys


def test_prepare_preserves_sys_writer_until_commit() -> None:
    old_mic = MagicMock(name="old_mic")
    old_sys = MagicMock(name="old_sys")
    transaction, worker, new_mic, new_sys = _transaction(old_mic, old_sys)

    prepared = transaction.prepare()

    old_mic.stop.assert_called_once()
    old_sys.stop.assert_not_called()
    worker.assert_called_once_with(old_mic, old_sys, 2, 7)
    assert prepared == BuiltRecorders(new_mic, new_sys)


def test_stale_prepare_rolls_back_every_uncommitted_resource() -> None:
    transaction, _worker, new_mic, new_sys = _transaction()

    transaction.prepare()
    transaction.rollback()
    transaction.rollback()

    new_mic.stop.assert_called_once()
    new_sys.stop.assert_called_once()
    assert transaction.rolled_back is True
    assert transaction.committed is False


def test_commit_transfers_resources_and_blocks_late_rollback() -> None:
    transaction, _worker, new_mic, new_sys = _transaction()

    transaction.prepare()
    assert transaction.commit() == BuiltRecorders(new_mic, new_sys)
    transaction.rollback()

    new_mic.stop.assert_not_called()
    new_sys.stop.assert_not_called()
    assert transaction.committed is True


def test_commit_requires_prepare() -> None:
    transaction, _worker, _new_mic, _new_sys = _transaction()

    with pytest.raises(RuntimeError, match="before prepare"):
        transaction.commit()


def test_rotation_timeout_quarantines_the_admission_and_rolls_back() -> None:
    release = threading.Event()
    prepared = threading.Event()
    lifecycle = CaptureLifecycle(default_deadline=0.05)
    transaction, _worker, new_mic, new_sys = _transaction()

    def blocked(_token):
        transaction.prepare()
        prepared.set()
        release.wait(1.0)
        return transaction.prepared

    handle = lifecycle.dispatch_operation(OperationKind.ROTATION, blocked)
    assert prepared.wait(0.5)
    outcome = handle.wait(1.0)
    assert outcome.state is OperationState.QUARANTINED
    transaction.rollback()
    release.set()
    assert new_mic.stop.call_count == 1
    assert new_sys.stop.call_count == 1
    lifecycle.close()


def test_stop_race_rejects_a_late_commit_after_rollback() -> None:
    transaction, _worker, new_mic, new_sys = _transaction()

    transaction.prepare()
    transaction.rollback()

    with pytest.raises(RuntimeError, match="after rollback"):
        transaction.commit()
    assert new_mic.stop.call_count == 1
    assert new_sys.stop.call_count == 1


def test_stale_completion_cannot_recommit_prepared_resources() -> None:
    transaction, _worker, new_mic, new_sys = _transaction()

    transaction.prepare()
    transaction.rollback()
    with pytest.raises(RuntimeError, match="after rollback"):
        transaction.commit()
    assert transaction.committed is False
    assert transaction.rolled_back is True
    assert new_mic.stop.call_count == 1
    assert new_sys.stop.call_count == 1


def test_partial_build_rolls_back_only_the_resource_that_exists() -> None:
    new_sys = MagicMock(name="partial_sys")
    transaction = RotationTransaction(
        old_mic_recorder=None,
        old_sys_capture=None,
        worker=lambda *_args: BuiltRecorders(None, new_sys),
        next_segment=2,
        mic_device_id=None,
    )

    transaction.prepare()
    transaction.rollback()

    new_sys.stop.assert_called_once()


def test_post_swap_failure_does_not_roll_back_committed_resources() -> None:
    transaction, _worker, new_mic, new_sys = _transaction()

    transaction.prepare()
    transaction.commit()
    with pytest.raises(RuntimeError, match="follow-up"):
        try:
            raise RuntimeError("follow-up")
        except RuntimeError:
            transaction.rollback()
            raise

    new_mic.stop.assert_not_called()
    new_sys.stop.assert_not_called()

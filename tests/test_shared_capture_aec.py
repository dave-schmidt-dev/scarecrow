"""Shared AEC replacement transaction contracts."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from scarecrow.capture_aec import (
    AECReplacementError,
    AECReplacementTransaction,
    prepare_aec_replacement,
)


def _old_aec(handle=None):
    if handle is None:
        handle = object()
    old = MagicMock(name="old-aec")
    old.detach_mic_tap_handle.return_value = handle
    return old


def test_aec_replacement_transfers_one_handle_and_mute_state() -> None:
    handle = object()
    old = _old_aec(handle)
    fresh = MagicMock(name="fresh-aec", is_alive=True)

    prepared = prepare_aec_replacement(
        old,
        lambda received: fresh if received is handle else None,
        mic_muted=True,
    )

    assert prepared is not None
    assert prepared.mic_tap_handle is handle
    assert prepared.capture is fresh
    fresh.start.assert_called_once()
    fresh.pause.assert_called_once_with(mic=True, far=False)
    old.detach_mic_tap_handle.assert_called_once_with()


def test_aec_replacement_without_old_handle_stays_degraded() -> None:
    build = MagicMock()
    assert prepare_aec_replacement(None, build) is None
    build.assert_not_called()


def test_aec_replacement_failure_closes_fresh_capture() -> None:
    old = _old_aec()
    fresh = MagicMock(name="fresh-aec", is_alive=False)

    with pytest.raises(AECReplacementError):
        prepare_aec_replacement(old, lambda _handle: fresh)

    fresh.stop.assert_called_once()


def test_aec_replacement_build_failure_closes_old_handoff_owner() -> None:
    old = _old_aec()

    def fail(_handle):
        raise RuntimeError("build failed")

    with pytest.raises(RuntimeError, match="build failed"):
        prepare_aec_replacement(old, fail)

    old.stop.assert_called_once()


def test_aec_transaction_rolls_back_only_uncommitted_fresh_capture() -> None:
    old = _old_aec()
    fresh = MagicMock(name="fresh-aec", is_alive=True)
    transaction = AECReplacementTransaction(
        prepare=lambda: prepare_aec_replacement(old, lambda _handle: fresh)
    )

    transaction.prepare()
    transaction.rollback()
    fresh.stop.assert_called_once()


def test_aec_replacement_without_handle_is_explicit_raw_fallback() -> None:
    old = _old_aec(handle=None)
    old.detach_mic_tap_handle.return_value = None

    assert prepare_aec_replacement(old, MagicMock(name="build")) is None
    old.stop.assert_not_called()


def test_aec_commit_keeps_fresh_capture_owned_after_followup_failure() -> None:
    old = _old_aec()
    fresh = MagicMock(name="fresh-aec", is_alive=True)
    transaction = AECReplacementTransaction(
        prepare=lambda: prepare_aec_replacement(old, lambda _handle: fresh)
    )

    transaction.prepare()
    transaction.commit()
    transaction.rollback()

    fresh.stop.assert_not_called()

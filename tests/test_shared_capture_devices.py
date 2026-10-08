"""Shared device-rebuild transaction contracts."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from scarecrow.capture_devices import (
    DeviceRebuildTransaction,
    PreparedDeviceResources,
)
from scarecrow.devices import DeviceTopology
from scarecrow.devices.identity import external_device_count, self_excluded_uids


def test_device_prepare_commit_transfers_resources_without_late_close() -> None:
    mic = MagicMock(name="mic")
    system = MagicMock(name="system")
    transaction = DeviceRebuildTransaction(
        prepare=lambda: PreparedDeviceResources(mic, system),
        label="switch",
    )

    prepared = transaction.prepare()
    assert prepared.mic_recorder is mic
    assert transaction.commit() is prepared
    transaction.rollback()

    mic.stop.assert_not_called()
    system.stop.assert_not_called()


def test_device_stale_prepare_rolls_back_partial_graph_once() -> None:
    mic = MagicMock(name="mic")
    system = MagicMock(name="system")
    transaction = DeviceRebuildTransaction(
        prepare=lambda: PreparedDeviceResources(mic, system),
        label="refresh",
    )

    transaction.prepare()
    transaction.rollback()
    transaction.rollback()

    mic.stop.assert_called_once()
    system.stop.assert_called_once()
    assert transaction.rolled_back


def test_device_commit_requires_prepare_and_rollback_blocks_recommit() -> None:
    transaction = DeviceRebuildTransaction(prepare=lambda: PreparedDeviceResources())
    with pytest.raises(RuntimeError, match="before prepare"):
        transaction.commit()
    transaction.prepare()
    transaction.rollback()
    with pytest.raises(RuntimeError, match="after rollback"):
        transaction.commit()


def test_device_transaction_deduplicates_shared_resource() -> None:
    shared = MagicMock(name="shared")
    transaction = DeviceRebuildTransaction(
        prepare=lambda: PreparedDeviceResources(shared, shared, shared),
    )
    transaction.prepare()
    transaction.rollback()
    shared.stop.assert_called_once()


def test_device_rollback_attempts_retirement_after_partial_failure() -> None:
    first = MagicMock(name="first")
    second = MagicMock(name="second")
    first.stop.side_effect = OSError("already retired")
    transaction = DeviceRebuildTransaction(
        prepare=lambda: PreparedDeviceResources(first, second), label="retire"
    )

    transaction.prepare()
    transaction.rollback()

    first.stop.assert_called_once()
    second.stop.assert_called_once()
    assert transaction.rolled_back


def test_same_count_uid_swap_is_not_a_stable_topology() -> None:
    baseline = DeviceTopology(
        count=3, uids=frozenset({"mic-a", "com.scarecrow.mictap-old"})
    )
    swapped = DeviceTopology(
        count=3, uids=frozenset({"mic-b", "com.scarecrow.mictap-new"})
    )

    assert external_device_count(baseline, self_device_id=None) == 2
    assert self_excluded_uids(
        baseline, "com.scarecrow.mictap-old"
    ) != self_excluded_uids(swapped, "com.scarecrow.mictap-old")

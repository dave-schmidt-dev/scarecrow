"""The 250 ms topology poll never holds the capture lock across enumeration."""

from __future__ import annotations

import threading
from unittest.mock import patch

from scarecrow import devices
from tests import native_pipeline_harness as native


def _held_snapshot(entered, release, topology):
    def snapshot():
        entered.set()
        assert release.wait(2), "test never released the enumeration"
        return topology

    return snapshot


def _poll_in_thread(owner, results):
    poll = threading.Thread(
        target=lambda: results.append(owner.sync_audio_devices_if_stale())
    )
    poll.start()
    return poll


async def test_slow_enumeration_does_not_block_capture_lock_users() -> None:
    topology = devices.DeviceTopology(count=3, uids=frozenset({"x"}))
    entered, release = threading.Event(), threading.Event()
    results: list[bool] = []
    async with native.native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner._ca_device_count = owner._ca_device_uids = None
        with patch(
            "scarecrow.devices.snapshot_device_topology",
            side_effect=_held_snapshot(entered, release, topology),
        ):
            poll = _poll_in_thread(owner, results)
            try:
                assert entered.wait(2)
                acquired = owner._lock.acquire(timeout=1)
                assert acquired, "enumeration held the capture lock"
                owner._lock.release()
            finally:
                release.set()
                poll.join(3)
        assert not poll.is_alive()
        assert results == [False]
        assert owner._ca_baseline_session is owner.session
        assert owner._ca_device_count is not None


async def test_graph_change_during_enumeration_discards_the_reading() -> None:
    topology = devices.DeviceTopology(count=9, uids=frozenset({"y"}))
    entered, release = threading.Event(), threading.Event()
    results: list[bool] = []
    async with native.native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner._ca_baseline_session = owner.session
        owner._ca_device_count, owner._ca_device_uids = 3, frozenset({"x"})
        with patch(
            "scarecrow.devices.snapshot_device_topology",
            side_effect=_held_snapshot(entered, release, topology),
        ):
            poll = _poll_in_thread(owner, results)
            try:
                assert entered.wait(2)
                with owner._lock:
                    owner._segment += 1  # a switch committed meanwhile
            finally:
                release.set()
                poll.join(3)
        assert not poll.is_alive()
        assert results == [False], "a stale reading dispatched a refresh"
        assert owner._runtime.lifecycle.active is None
        assert (owner._ca_device_count, owner._ca_device_uids) == (
            3,
            frozenset({"x"}),
        )

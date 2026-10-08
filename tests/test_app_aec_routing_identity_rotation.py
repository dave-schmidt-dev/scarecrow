"""
CV-1 rebuild-path identity changes across device switch/refresh, and SR-4: the AEC
singleton survives segment rotation unchanged.
"""

from __future__ import annotations

import time
from unittest.mock import patch

from scarecrow import devices
from scarecrow.aec_recovery import RECOVERY_STABLE_SECONDS
from scarecrow.devices import identity
from tests._app_aec_routing_support import _native_aec_observation
from tests.native_pipeline_harness import _bounded_wait, native_pipeline

# ---------------------------------------------------------------------------
# CV-1 — rebuild-path identity changes across switch/refresh (Step 3.4)
# ---------------------------------------------------------------------------


async def test_switch_input_device_rebuilds_aec_with_new_identity() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old = owner._aec_capture
        stream, handle = old._stream, old._handle
        raw = owner._audio_recorder
        result = owner.switch_input(0)
        fresh = owner._aec_capture
        assert result["device_id"] == 0
        assert fresh is not old and fresh._handle is not handle
        assert fresh.aggregate_uid != handle.aggregate_uid
        assert stream.closed and old._handle is None
        assert stream.stop_count == stream.close_count == 1
        assert fresh._stream.start_count == 1
        assert owner._audio_recorder is not raw
        assert fresh.is_alive


async def test_switch_input_device_clears_maturity_clock_for_fresh_aec() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        policy = owner._aec_policy
        policy.recovery_failing = True
        policy.recovery_failures = 2
        policy.alive_since = time.monotonic() - RECOVERY_STABLE_SECONDS - 5
        old = owner._aec_capture
        owner.switch_input(0)
        assert owner._aec_capture is not old
        ais = policy.alive_since
        assert ais is None or time.monotonic() - ais < RECOVERY_STABLE_SECONDS
        _native_aec_observation(owner, stale=False)
        assert not owner.recover_aec_if_dead()
        assert policy.recovery_failures == 2
        assert policy.recovery_failing


async def test_sync_audio_devices_stale_rebuilds_aec_with_new_identity() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old = owner._aec_capture
        raw = owner._audio_recorder
        stream, handle = old._stream, old._handle
        owner._ca_baseline_session = owner.session
        owner._ca_device_count = 4
        owner._ca_device_uids = None
        topology = devices.DeviceTopology(
            count=3, uids=frozenset({"external-1", "external-2", "external-3"})
        )
        with patch("scarecrow.devices.snapshot_device_topology", return_value=topology):
            assert owner.sync_audio_devices_if_stale()
            _bounded_wait(
                lambda: owner._runtime.lifecycle.active is None, "topology refresh"
            )
        fresh = owner._aec_capture
        assert fresh is not None and fresh is not old
        assert (
            fresh._handle is not handle and fresh.aggregate_uid != handle.aggregate_uid
        )
        assert stream.closed and old._handle is None
        assert stream.stop_count == stream.close_count == 1
        assert fresh._stream.start_count == 1
        assert owner._audio_recorder is not raw
        assert owner._segment == 2


async def test_sync_audio_devices_if_stale_with_non_none_aggregate_uid() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = owner._aec_capture
        app_uid = aec.aggregate_uid
        aggregate_id = aec._handle.aggregate_id
        assert app_uid is not None
        topo = devices.DeviceTopology(
            count=2, uids=frozenset({app_uid, "external-uid"})
        )
        baseline = identity.self_excluded_uids(topo, app_uid, aggregate_id)
        count = identity.external_device_count(topo, aggregate_id)
        owner._ca_baseline_session = owner.session
        with patch("scarecrow.devices.snapshot_device_topology", return_value=topo):
            owner._ca_device_count = count
            owner._ca_device_uids = baseline
            assert not owner.sync_audio_devices_if_stale()
            owner._ca_device_count = owner._ca_device_uids = None
            assert not owner.sync_audio_devices_if_stale()
            assert owner._ca_device_count == count
            assert owner._ca_device_uids == baseline
            assert app_uid not in owner._ca_device_uids
        assert owner._aec_capture is aec


# ---------------------------------------------------------------------------
# SR-4 — the AEC singleton survives segment rotation unchanged (Step 3.4)
# ---------------------------------------------------------------------------


async def test_finalize_rotation_leaves_aec_singleton_untouched() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = owner._aec_capture
        raw = owner._audio_recorder
        stream, handle = aec._stream, aec._handle
        owner._rotate_segment(60)
        assert owner._segment == 2
        assert owner._audio_recorder is not raw
        assert owner._aec_capture is aec
        assert aec._stream is stream and not stream.closed
        assert stream.start_count == 1 and stream.stop_count == stream.close_count == 0
        assert aec._handle is handle

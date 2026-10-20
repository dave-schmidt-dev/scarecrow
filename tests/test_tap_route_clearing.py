"""REAL-ROUTE M2: same-tap qualification is called and cleared across the lifecycle.

Teardown, rebuild, rotation, every recovery tier and close are driven through the
real executor rigs with the qualifier replaced by a recording spy, so the
checks hold with the host gate closed. The producer itself is covered by
``test_tap_route_qualification.py``.
"""

from __future__ import annotations

from functools import partial
from unittest.mock import patch

import pytest

from scarecrow import tap_route_qualification
from scarecrow.audio_tap import MicTapHandle
from scarecrow.config import Config
from scarecrow.tap_route_qualification import candidate_id
from tests import native_pipeline_harness as harness
from tests._app_aec_routing_support import (
    _native_aec_observation,
    _native_aec_open_failures,
)
from tests.native_pipeline_harness import native_pipeline

STALE = "f" * 40


def _handle() -> MicTapHandle:
    return MicTapHandle(
        tap_id=31,
        tap_uuid="fixture-tap",
        aggregate_id=71,
        aggregate_uid="aggregate-uid",
        aggregate_name="Synthetic",
        device_index=3,
        mic_uid="mic-uid",
        mic_channels=1,
        tap_channels=1,
        sample_rate=48000.0,
    )


class Qualifier:
    """Stands in for ``qualify_same_tap``, recording what the owner holds."""

    def __init__(self):
        self.qualify = True
        self.calls = []
        self.owner = None
        self.seen_route = []

    def __call__(
        self, handle, api, *, capture_generation, build_id, cfg=None, verified=None
    ):
        if self.owner is not None:
            self.seen_route.append(
                (
                    self.owner._qualified_app_audio_route,
                    self.owner._routing_candidate_id,
                )
            )
        self.calls.append((handle, api, capture_generation, build_id))
        if not self.qualify:
            return None
        return "same-tap", candidate_id(
            tap_uuid=handle.tap_uuid,
            aggregate_uid=handle.aggregate_uid,
            capture_generation=capture_generation,
            build_id=build_id,
        )


@pytest.fixture
def qualifier():
    spy = Qualifier()
    with patch.object(tap_route_qualification, "qualify_same_tap", spy):
        yield spy


def _route(owner):
    return owner._qualified_app_audio_route, owner._routing_candidate_id


def _arm(owner, qualifier):
    """Hold a live stale-looking candidate, then record what the owner sees."""
    owner._qualified_app_audio_route = "same-tap"
    owner._routing_candidate_id = STALE
    qualifier.owner = owner
    qualifier.seen_route.clear()
    qualifier.calls.clear()


def _cleared(owner):
    assert _route(owner) == (None, "")


async def test_gate_closed_start_makes_no_hal_read_and_stays_unqualified(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("gate closed: no HAL read allowed")

    monkeypatch.setattr(tap_route_qualification, "_declared_native_api", boom)
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.read_existing_description_pointer", boom
    )
    monkeypatch.setattr(
        harness, "Config", partial(Config, ROUTING_HOST_GATE_OPEN=False)
    )
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _cleared(owner)
        assert owner._default_cfg().ROUTING_HOST_GATE_OPEN is False
        assert owner.app_routing_available() is False


async def test_start_calls_the_producer_with_the_tap_and_next_generation(qualifier):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        (handle, api, generation, build_id), *rest = qualifier.calls
        assert rest == []
        assert generation == owner._capture_generation == 1
        assert api is owner._tap_routing.adapter.api
        assert build_id.startswith("scarecrow-")
        aec_handle = owner._aec_capture._handle
        assert handle is aec_handle
        assert _route(owner) == (
            "same-tap",
            candidate_id(
                tap_uuid=aec_handle.tap_uuid,
                aggregate_uid=aec_handle.aggregate_uid,
                capture_generation=1,
                build_id=build_id,
            ),
        )


async def test_start_without_a_handle_never_qualifies(qualifier):
    async with native_pipeline(sys_audio=False, with_runtime=True) as owner:
        assert qualifier.calls == []
        _cleared(owner)


async def test_refused_qualification_leaves_the_owner_unqualified(qualifier):
    qualifier.qualify = False
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert len(qualifier.calls) == 1
        _cleared(owner)


async def test_candidate_follows_the_capture_generation(qualifier):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        handle = owner._aec_capture._handle
        first = _route(owner)
        owner._capture_generation = 2
        owner._tap_routing.qualify(handle)
        assert [call[2] for call in qualifier.calls] == [1, 2]
        assert first[0] == _route(owner)[0] == "same-tap"
        assert first[1] != _route(owner)[1]


async def test_stop_clears_the_route(qualifier):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert _route(owner)[0] == "same-tap"
        owner.stop()
        _cleared(owner)


async def test_close_clears_the_route(qualifier):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert _route(owner)[0] == "same-tap"
        owner.close_capture_controls()
        _cleared(owner)


async def test_failed_start_clears_a_stale_candidate_before_binding(qualifier):
    from scarecrow.native_runtime import CommandName, RuntimeCommand

    async with native_pipeline(sys_audio=True, with_runtime=True, start=False) as owner:
        _arm(owner, qualifier)
        with patch.object(
            owner, "_make_aec", side_effect=RuntimeError("synthetic start failure")
        ):
            response = owner._runtime.dispatch(
                RuntimeCommand(
                    CommandName.START,
                    "failed-start",
                    {
                        "recordings_dir": str(owner._cfg.DEFAULT_RECORDINGS_DIR),
                        "name": "failed",
                    },
                )
            )
        assert not response.ok
        _cleared(owner)
        assert qualifier.calls == []


async def test_make_aec_clears_before_qualifying_a_new_handle(qualifier):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _arm(owner, qualifier)
        qualifier.qualify = False
        owner._make_aec(None)  # no handle: clear only
        _cleared(owner)
        assert qualifier.calls == []
        _arm(owner, qualifier)
        owner._make_aec(_handle())
        assert qualifier.seen_route == [(None, "")]
        _cleared(owner)


@pytest.mark.parametrize("requalifies", [False, True])
async def test_rotation_clears_then_requalifies_the_unchanged_tap(
    qualifier, requalifies
):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        handle = owner._aec_capture._handle
        _arm(owner, qualifier)
        qualifier.qualify = requalifies
        owner._rotate_segment(60)
        assert owner._segment == 2
        assert qualifier.seen_route == [(None, "")]
        if requalifies:
            assert qualifier.calls[0][0] is handle
            assert _route(owner)[0] == "same-tap" and _route(owner)[1] != STALE
        else:
            _cleared(owner)


async def test_failed_rotation_leaves_the_route_cleared(qualifier):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _arm(owner, qualifier)
        with patch.object(
            owner.session,
            "write_segment_boundary",
            side_effect=OSError("synthetic boundary write failure"),
        ):
            owner._rotate_segment(60)
        assert owner._segment == 1
        assert qualifier.calls == []
        _cleared(owner)


async def test_tier1_recovery_clears_then_requalifies_in_place(qualifier):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner)
        handle = aec._handle
        _arm(owner, qualifier)
        assert owner.recover_aec_if_dead()
        assert owner._aec_capture is aec
        assert qualifier.seen_route == [(None, "")]
        assert qualifier.calls[0][0] is handle
        assert _route(owner)[1] not in ("", STALE)


async def test_tier1_recovery_stays_cleared_when_requalification_fails(qualifier):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _native_aec_observation(owner)
        _arm(owner, qualifier)
        qualifier.qualify = False
        assert owner.recover_aec_if_dead()
        _cleared(owner)


async def test_tier2_replacement_clears_before_the_transferred_handle_rebinds(
    qualifier,
):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old = _native_aec_observation(owner)
        handle = old._handle
        _arm(owner, qualifier)
        failure, _calls = _native_aec_open_failures()
        with failure:
            assert owner.recover_aec_if_dead()
        fresh = owner._aec_capture
        assert fresh is not old and fresh._handle is handle
        assert qualifier.seen_route and set(qualifier.seen_route) == {(None, "")}
        assert qualifier.calls[-1][0] is handle
        assert _route(owner)[0] == "same-tap" and _route(owner)[1] != STALE


async def test_tier2_replacement_without_qualification_stays_cleared(qualifier):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _native_aec_observation(owner)
        _arm(owner, qualifier)
        qualifier.qualify = False
        failure, _calls = _native_aec_open_failures()
        with failure:
            assert owner.recover_aec_if_dead()
        _cleared(owner)


async def test_recovery_with_no_aec_to_replace_leaves_the_route_cleared(qualifier):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner._aec_capture.stop()
        owner._aec_capture = None
        _arm(owner, qualifier)
        assert not owner.recover_aec_if_dead()
        _cleared(owner)


async def test_input_switch_clears_then_qualifies_the_replacement_tap(qualifier):
    """The replacement AEC allocates its own aggregate, bound once it is live."""
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old_handle = owner._aec_capture._handle
        _arm(owner, qualifier)
        owner.switch_input(0)
        new_handle = owner._aec_capture._handle
        assert new_handle is not old_handle
        assert qualifier.seen_route == [(None, "")]
        assert [call[0] for call in qualifier.calls] == [new_handle]
        assert _route(owner)[0] == "same-tap" and _route(owner)[1] != STALE
        # The new binding is current only because the new AEC is the live one.
        assert owner._tap_routing._binding.resource is new_handle
        assert owner._tap_routing._resource_current()


async def test_input_switch_without_qualification_stays_cleared(qualifier):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _arm(owner, qualifier)
        qualifier.qualify = False
        owner.switch_input(0)
        assert len(qualifier.calls) == 1
        _cleared(owner)


async def test_failed_input_switch_requalifies_the_restored_aec(qualifier):
    """A failed switch restarts the old AEC, which allocates a new aggregate."""
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old_aec = owner._aec_capture
        _arm(owner, qualifier)
        with (
            patch(
                "scarecrow.devices.start_input_device",
                side_effect=OSError("synthetic input open failure"),
            ),
            pytest.raises(RuntimeError),
        ):
            owner.switch_input(0)
        assert owner._aec_capture is old_aec
        assert qualifier.seen_route[0] == (None, "")
        assert qualifier.calls[-1][0] is old_aec._handle
        assert _route(owner)[1] not in ("", STALE)


async def test_topology_refresh_rebuild_qualifies_the_new_tap(qualifier):
    from scarecrow import devices
    from tests.native_pipeline_harness import _bounded_wait

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        old_handle = owner._aec_capture._handle
        _arm(owner, qualifier)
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
        assert owner._aec_capture._handle is not old_handle
        assert qualifier.seen_route[0] == (None, "")
        assert all(call[0] is not old_handle for call in qualifier.calls)
        assert _route(owner)[1] not in ("", STALE)


async def test_failed_topology_refresh_leaves_the_route_cleared(qualifier):
    from scarecrow import devices
    from tests.native_pipeline_harness import _bounded_wait

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _arm(owner, qualifier)
        owner._ca_baseline_session = owner.session
        owner._ca_device_count = 4
        owner._ca_device_uids = None
        topology = devices.DeviceTopology(
            count=3, uids=frozenset({"external-1", "external-2", "external-3"})
        )
        original = owner._start_controlled_source

        def start(source, name):
            if name == "aec":
                raise OSError("synthetic fresh AEC start failure")
            return original(source, name)

        with (
            patch("scarecrow.devices.snapshot_device_topology", return_value=topology),
            patch.object(owner, "_start_controlled_source", side_effect=start),
        ):
            owner.sync_audio_devices_if_stale()
            _bounded_wait(
                lambda: owner._runtime.lifecycle.active is None, "topology refresh"
            )
        # The fresh tap was qualified, then the rebuild failed and was rolled back.
        assert qualifier.calls
        _cleared(owner)

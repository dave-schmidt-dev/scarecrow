"""REAL-ROUTE M4: one executor-level chain, plus every fence-never-All negative.

A real ``HeadlessCaptureExecutor`` runs on the native pipeline harness (real
recorder, real ``SystemAudioWriter``, real aggregate callback and far-sink tee)
with an injected ``Config(ROUTING_HOST_GATE_OPEN=True)``; the module default is
never touched. Only the CoreAudio property calls are faked.

The native-provenance seam below is test-only. It leaves ``_declared_native_api``
and ``qualify_same_tap`` unmodified: the patched ``LazyCoreAudioTapAPI`` methods
are re-frozen as the "declared" ones, so any further substitution still fails
provenance, and the harness's replaced allocator is stood in for by setting the
process-wide active-handle registry the real allocator would set.
"""

from __future__ import annotations

from functools import partial
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from scarecrow import audio_tap, config, tap_routing_binding
from scarecrow.audio_app_inventory import AppObservation, AudioAppInventory
from scarecrow.config import Config
from scarecrow.tap_routing_binding import LazyCoreAudioTapAPI
from tests import native_pipeline_harness as harness
from tests._native_runtime_support import command
from tests.native_pipeline_harness import inject_sys_burst, native_pipeline
from tests.test_tap_routing_owner import Description

APP = "com.example.app"
API_METHODS = (
    "read_description",
    "set_description",
    "aggregate_composition",
    "aggregate_tap_uuids",
    "supports_bundle_routing",
)


class ChainHAL:
    """In-memory CoreAudio property model of the aggregates the owner binds."""

    def __init__(self):
        self.handles = {}
        self.descriptions = {}
        self.calls = []
        # Hooks the negative cases use to change the world mid-operation.
        self.on_read = lambda: None
        self.on_set = lambda _tap_id, _description: None
        self.after_set = lambda _description: None

    def register(self, handle):
        """Model a freshly created tap with the global, empty-exclude baseline."""
        if handle.tap_id in self.handles:  # a re-bind never resets a filtered tap
            return
        description = Description()
        description.fields["UUID"] = handle.tap_uuid
        self.handles[handle.tap_id] = handle
        self.descriptions[handle.tap_id] = description

    def writes(self):
        return [call for call in self.calls if call[0] == "set"]

    def _aggregate(self, aggregate_id):
        return next(h for h in self.handles.values() if h.aggregate_id == aggregate_id)

    def read_description(self, tap_id):
        self.calls.append(("read", tap_id))
        self.on_read()
        return self.descriptions[tap_id]

    def set_description(self, tap_id, description):
        self.calls.append(("set", tap_id))
        self.on_set(tap_id, description)
        self.descriptions[tap_id] = description
        self.after_set(description)

    def aggregate_composition(self, aggregate_id):
        self.calls.append(("composition", aggregate_id))
        handle = self._aggregate(aggregate_id)
        return {
            "uid": handle.aggregate_uid,
            "master": handle.mic_uid,
            "subdevices": ({"uid": handle.mic_uid},),
            "taps": ({"uid": handle.tap_uuid},),
        }

    def aggregate_tap_uuids(self, aggregate_id):
        self.calls.append(("members", aggregate_id))
        return (self._aggregate(aggregate_id).tap_uuid,)

    def supports_bundle_routing(self):
        self.calls.append(("supports",))
        return True


def _install_native_seam(monkeypatch):
    hal = ChainHAL()

    def delegate(name):
        def method(_self, *args):
            return getattr(hal, name)(*args)

        return method

    for name in API_METHODS:
        monkeypatch.setattr(LazyCoreAudioTapAPI, name, delegate(name))
    monkeypatch.setattr(
        tap_routing_binding,
        "_DECLARED_API_METHODS",
        tuple((name, vars(LazyCoreAudioTapAPI)[name]) for name in API_METHODS),
    )
    real_binding = audio_tap.existing_tap_binding

    def allocated_then_bound(handle):
        # The replaced allocator would have registered the live handle.
        hal.register(handle)
        monkeypatch.setattr(audio_tap, "_active_mic_tap_handle", handle)
        return real_binding(handle)

    monkeypatch.setattr(audio_tap, "existing_tap_binding", allocated_then_bound)
    return hal


@pytest.fixture
def env(monkeypatch):
    """Fake HAL seam, injected observers and an open-gate config factory."""
    assert config.config.ROUTING_HOST_GATE_OPEN is False
    hal = _install_native_seam(monkeypatch)

    def subscribe(_callback):
        return lambda: None

    monkeypatch.setattr(
        "scarecrow.audio_app_inventory.subscribe_process_list", subscribe
    )
    monkeypatch.setattr("scarecrow.audio_app_inventory.subscribe_workspace", subscribe)
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.strict_process_observations",
        lambda: [AppObservation(APP, 111)],
    )
    monkeypatch.setattr(harness, "Config", partial(Config, ROUTING_HOST_GATE_OPEN=True))
    yield SimpleNamespace(hal=hal, monkeypatch=monkeypatch)
    assert config.config.ROUTING_HOST_GATE_OPEN is False


def _prepare(owner):
    """Refresh the inventory; a gate-closed owner gets a stand-in provider."""
    if not owner._app_inventory.has_provider:
        owner._app_inventory = AudioAppInventory(lambda: [AppObservation(APP, 111)])
    owner._app_inventory.refresh()


def _update(owner, mode, revision, bundles=(APP,)):
    return owner._runtime.dispatch(
        command(
            "capture_preferences_update",
            changes={"routing_mode": mode, "include_bundle_ids": list(bundles)},
            expected_revision=revision,
            routing_details_version=1,
        )
    )


def _details(owner):
    return owner.capture_controls_snapshot(routing_details_version=1)["routing"]


def _burst(owner):
    inject_sys_burst(owner, amplitude=2000, loud_chunks=3, silent_chunks=0)


def _assert_applied(owner, mode, bundles):
    _burst(owner)
    details = _details(owner)
    assert details["state"] == "active", details
    assert details["applied"]["routing_mode"] == mode
    assert details["applied"]["include_bundle_ids"] == bundles
    assert details["receipt"]["evidence_kind"] == "catap-readback"
    assert details["timing"]["availability"]
    return details


def _assert_fenced(owner):
    """System audio is fenced, the failure is visible, and All is never claimed."""
    boundary = owner._system_boundary
    assert boundary is not None and owner._system_capture_mode == "strict"
    _burst(owner)
    assert not boundary.reference_ready and not boundary.known
    details = _details(owner)
    assert details["state"] in ("failed", "unsupported"), details
    assert details["error"], details
    assert details["applied"] is None and details["receipt"] is None
    assert (
        owner._tap_routing.activation(owner._sys_capture.source_clock_ack)["applied"]
        is not True
    )


async def test_only_app_chain_applies_include_after_writer_acknowledgement(env):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert owner._qualified_app_audio_route == "same-tap"
        _prepare(owner)
        assert owner.app_routing_available() is True
        assert owner._system_boundary is None  # started in All: no boundary
        response = _update(owner, "include", 0)
        assert response.ok, response.error
        boundary = owner._system_boundary
        assert boundary is not None and owner._system_capture_mode == "strict"
        routing = owner._tap_routing
        assert routing._binding_receipt.evidence_kind == "catap-readback"
        # Receipt and admitted intake alone are not applied: the writer has
        # acknowledged no post-admission chunk yet.
        assert not boundary.known
        before = _details(owner)
        assert before["applied"] is None and before["state"] != "active"
        _assert_applied(owner, "include", [APP])
        tap = owner._aec_capture._handle.tap_id
        assert env.hal.descriptions[tap].fields["bundles"] == (APP,)
        assert env.hal.descriptions[tap].fields["exclusive"] is False


PARENT = "com.example.chat"
HELPER = "com.example.chat.helper"


def _grouped_rows():
    """A parent that never reports audio itself plus one helper inside its bundle."""
    return [
        AppObservation(HELPER, 112, app_bundle_id=PARENT, app_name="Chat"),
        AppObservation(APP, 111),
    ]


@pytest.mark.parametrize("mode", ["include", "exclude"])
async def test_helper_grouped_selection_routes_the_full_set_and_publishes_the_pick(
    env, mode
):
    env.monkeypatch.setattr(
        "scarecrow.tap_routing_binding.strict_process_observations", _grouped_rows
    )
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _prepare(owner)
        field = f"{mode}_bundle_ids"
        response = owner._runtime.dispatch(
            command(
                "capture_preferences_update",
                changes={"routing_mode": mode, field: [PARENT]},
                expected_revision=0,
                routing_details_version=1,
            )
        )
        assert response.ok, response.error
        _burst(owner)
        details = _details(owner)
        assert details["state"] == "active", details
        # The tap carries parent and helper; the readback compared the full set.
        tap = owner._aec_capture._handle.tap_id
        written = set(env.hal.descriptions[tap].fields["bundles"])
        assert {PARENT, HELPER} <= written
        assert env.hal.descriptions[tap].fields["exclusive"] is (mode == "exclude")
        # The picker's selection is what is published, matching saved preferences.
        assert details["applied"][field] == [PARENT]
        assert details["desired"][field] == [PARENT]
        assert owner._tap_routing.diagnostic()["state"] == "verified"


async def test_restoring_all_after_a_filter_is_verified_before_it_is_applied(env):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _prepare(owner)
        assert _update(owner, "include", 0).ok
        _assert_applied(owner, "include", [APP])
        assert _update(owner, "all", 1, bundles=()).ok
        assert owner._tap_routing.diagnostic()["state"] == "verified"
        details = _assert_applied(owner, "all", [])
        assert details["applied"]["exclude_bundle_ids"] == []
        tap = owner._aec_capture._handle.tap_id
        assert env.hal.descriptions[tap].fields["bundles"] == ()
        assert env.hal.descriptions[tap].fields["exclusive"] is True


async def test_input_switch_requalifies_the_new_tap_and_reapplies_the_filter(env):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _prepare(owner)
        assert _update(owner, "include", 0).ok
        _assert_applied(owner, "include", [APP])
        old_tap = owner._aec_capture._handle
        old_candidate = owner._routing_candidate_id
        owner.switch_input(0)
        new_tap = owner._aec_capture._handle
        assert new_tap is not old_tap
        # The new aggregate was bound and qualified, with its own candidate id.
        assert owner._qualified_app_audio_route == "same-tap"
        assert owner._routing_candidate_id not in ("", old_candidate)
        assert env.hal.descriptions[new_tap.tap_id].fields["bundles"] == ()
        _assert_fenced(owner)  # fresh global tap: nothing applied until reconcile
        routing = owner._tap_routing
        routing.flush_requested()
        assert routing._pending.wait(5).ok
        _assert_applied(owner, "include", [APP])
        assert env.hal.descriptions[new_tap.tap_id].fields["bundles"] == (APP,)


def _refresh_topology(owner, *, wait=True):
    """Drive one admitted native topology refresh through the executor."""
    from scarecrow import devices
    from tests.native_pipeline_harness import _bounded_wait

    owner._ca_baseline_session = owner.session
    owner._ca_device_count = 4
    owner._ca_device_uids = None
    topology = devices.DeviceTopology(
        count=3, uids=frozenset({"external-1", "external-2", "external-3"})
    )
    with patch("scarecrow.devices.snapshot_device_topology", return_value=topology):
        assert owner.sync_audio_devices_if_stale()
        if wait:
            _bounded_wait(
                lambda: owner._runtime.lifecycle.active is None, "topology refresh"
            )


async def test_topology_refresh_requalifies_the_new_tap_and_reapplies_the_filter(env):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _prepare(owner)
        assert _update(owner, "include", 0).ok
        _assert_applied(owner, "include", [APP])
        old_tap = owner._aec_capture._handle
        old_candidate = owner._routing_candidate_id
        old_segment, old_sys = owner._segment, owner._sys_capture
        _refresh_topology(owner)  # production boundary: no injected provenance
        assert owner._system_boundary.provenance is None
        assert owner._segment == old_segment + 1  # the refresh committed
        assert owner._sys_capture is not old_sys and owner._aec_capture.is_alive
        new_tap = owner._aec_capture._handle
        assert new_tap is not old_tap
        assert owner._qualified_app_audio_route == "same-tap"
        assert owner._routing_candidate_id not in ("", old_candidate)
        assert env.hal.descriptions[new_tap.tap_id].fields["bundles"] == ()
        _assert_fenced(owner)  # fresh global tap: nothing applied until reconcile
        routing = owner._tap_routing
        routing.flush_requested()
        assert routing._pending.wait(5).ok
        _assert_applied(owner, "include", [APP])
        assert env.hal.descriptions[new_tap.tap_id].fields["bundles"] == (APP,)


async def test_injected_provenance_topology_refresh_still_needs_a_fresh_proof(env):
    """The legacy fixture seam keeps its fail-closed proof requirement."""

    class NoProof:
        def fresh_span(self, _epoch):
            return None

        def callback_span(self, _count, _epoch):
            return None

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _prepare(owner)
        assert _update(owner, "include", 0).ok
        owner._system_boundary.provenance = NoProof()
        statuses = []
        original = owner._runtime_status
        owner._runtime_status = lambda message, **kw: (
            statuses.append(message),
            original(message, **kw),
        )[1]
        old_segment = owner._segment
        _refresh_topology(owner)
        assert any("source proof unavailable" in message for message in statuses)
        assert owner._segment == old_segment  # nothing committed


async def test_failed_input_switch_requalifies_the_restored_old_aec(env):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _prepare(owner)
        assert _update(owner, "include", 0).ok
        _assert_applied(owner, "include", [APP])
        old_aec, old_tap = owner._aec_capture, owner._aec_capture._handle
        with (
            patch(
                "scarecrow.devices.start_input_device",
                side_effect=OSError("synthetic input open failure"),
            ),
            pytest.raises(RuntimeError),
        ):
            owner.switch_input(0)
        assert owner._aec_capture is old_aec
        restored = old_aec._handle
        assert restored is not None and restored is not old_tap  # restart: new tap
        assert owner._qualified_app_audio_route == "same-tap"
        routing = owner._tap_routing
        routing.flush_requested()
        assert routing._pending.wait(5).ok
        _assert_applied(owner, "include", [APP])
        assert env.hal.descriptions[restored.tap_id].fields["bundles"] == (APP,)


# ---------------------------------------------------------------------------
# Negatives: every failure fences system audio with a visible error.
# ---------------------------------------------------------------------------


def _once(action):
    done = []

    def run(*_args):
        if not done:
            done.append(True)
            action()

    return run


def _no_qualification(owner, hal):
    owner._tap_routing.clear_qualification()


def _substituted_api(owner, hal):
    api = owner._tap_routing.adapter.api
    api.read_description = lambda tap_id: hal.read_description(tap_id)


def _inventory_bump(owner, hal):
    hal.on_read = _once(lambda: owner._app_inventory.invalidate())


def _preferences_bump(owner, hal):
    hal.on_read = _once(
        lambda: owner._preferences_store.update({"mic_gain": "high"}, 1)
    )


def _generation_bump(owner, hal):
    hal.on_read = _once(lambda: setattr(owner, "_capture_generation", 99))


def _readback_mismatch(owner, hal):
    hal.after_set = lambda description: description.fields.update(bundles=())


def _writer_dead(owner, hal):
    owner._real_writer = owner._sys_capture._writer_thread
    owner._sys_capture._writer_thread = SimpleNamespace(is_alive=lambda: False)


NEGATIVES = {
    "no_qualification": _no_qualification,
    "substituted_api": _substituted_api,
    "inventory_revision_bump": _inventory_bump,
    "preferences_revision_bump": _preferences_bump,
    "capture_generation_bump": _generation_bump,
    "readback_mismatch": _readback_mismatch,
    "writer_thread_dead": _writer_dead,
}


@pytest.mark.parametrize("case", sorted(NEGATIVES))
async def test_filter_failure_fences_system_audio_and_never_applies_all(env, case):
    """INV-6: a failed filter transition fences system audio, visibly."""
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _prepare(owner)
        NEGATIVES[case](owner, env.hal)
        try:
            assert _update(owner, "include", 0).ok
            _assert_fenced(owner)
        finally:
            if case == "writer_thread_dead":
                owner._sys_capture._writer_thread = owner._real_writer
        if case == "substituted_api":
            routing = owner._tap_routing
            assert routing.diagnostic()["evidence_kind"] == "synthetic-catap-readback"
        if case == "no_qualification":
            assert env.hal.writes() == []
        else:  # the transition really ran against the fake HAL before it failed
            assert ("read", owner._aec_capture._handle.tap_id) in env.hal.calls


async def test_gate_closed_fences_without_any_hal_call(env):
    env.monkeypatch.setattr(
        harness, "Config", partial(Config, ROUTING_HOST_GATE_OPEN=False)
    )  # explicit closed-gate control
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert owner._default_cfg().ROUTING_HOST_GATE_OPEN is False
        assert owner._qualified_app_audio_route is None
        assert env.hal.calls == []
        _prepare(owner)
        assert owner.app_routing_available() is False
        assert _update(owner, "include", 0).ok
        _assert_fenced(owner)
        assert env.hal.calls == []


@pytest.mark.parametrize("failure", ["readback", "set_raises"])
async def test_restoration_failure_stays_fenced_and_never_applies_all(env, failure):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _prepare(owner)
        assert _update(owner, "include", 0).ok
        _assert_applied(owner, "include", [APP])
        hal = env.hal
        if failure == "readback":
            hal.after_set = lambda description: description.fields.update(restore=False)
        else:

            def refuse(*_args):
                raise OSError("synthetic restore setter failure")

            hal.on_set = refuse
        assert _update(owner, "all", 1, bundles=()).ok
        _assert_fenced(owner)
        routing = owner._tap_routing
        assert routing._filter_attempted and not routing._baseline_restored
        assert owner._system_boundary is not None  # fence kept, not relinquished


async def test_gate_closed_input_switch_adds_no_routing_work(env, tmp_path):
    """A saved Only with an explicitly closed gate stays inert and fenced."""
    from scarecrow.capture_preferences import CapturePreferencesStore

    env.monkeypatch.setattr(
        harness, "Config", partial(Config, ROUTING_HOST_GATE_OPEN=False)
    )  # explicit closed-gate control
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    store.update({"routing_mode": "include", "include_bundle_ids": [APP]}, 0)
    async with native_pipeline(
        sys_audio=True, with_runtime=True, preferences_store=store
    ) as owner:
        routing = owner._tap_routing
        requested = routing._requested
        owner.switch_input(0)
        assert routing._requested == requested  # no refresh queued
        assert owner._qualified_app_audio_route is None
        assert env.hal.calls == []
        _assert_fenced(owner)


async def test_gate_closed_topology_refresh_adds_no_routing_work(env, tmp_path):
    """A saved Only with an explicitly closed gate stays inert and fenced."""
    from scarecrow.capture_preferences import CapturePreferencesStore

    env.monkeypatch.setattr(
        harness, "Config", partial(Config, ROUTING_HOST_GATE_OPEN=False)
    )  # explicit closed-gate control
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    store.update({"routing_mode": "include", "include_bundle_ids": [APP]}, 0)
    async with native_pipeline(
        sys_audio=True, with_runtime=True, preferences_store=store
    ) as owner:
        routing = owner._tap_routing
        requested = routing._requested
        old_tap = owner._aec_capture._handle
        old_segment = owner._segment
        _refresh_topology(owner)
        assert owner._segment == old_segment + 1  # the refresh committed
        assert owner._aec_capture.is_alive
        assert owner._aec_capture._handle is not old_tap  # the rebuild did happen
        assert routing._requested == requested  # no refresh queued
        assert owner._qualified_app_audio_route is None
        assert env.hal.calls == []
        _assert_fenced(owner)

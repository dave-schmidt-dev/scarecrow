"""REAL-ROUTE M3: the production app inventory installs at bind, not at reconcile."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from scarecrow.audio_app_inventory import AppObservation, AudioAppInventory
from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.config import Config
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.tap_routing_binding import CATapRoutingBinding, LazyCoreAudioTapAPI
from tests._native_runtime_support import command

APP = "com.example.app"


class Host:
    """Records every observer attach and every provider query."""

    def __init__(self, monkeypatch, *, macos=(26, 0, 0)):
        self.callbacks: list = []
        self.cleanup: list = []
        self.queries = 0
        self.rows = [AppObservation(APP, 111)]
        monkeypatch.setattr(
            "scarecrow.audio_app_inventory.subscribe_process_list", self.subscribe
        )
        monkeypatch.setattr(
            "scarecrow.audio_app_inventory.subscribe_workspace", self.subscribe
        )
        monkeypatch.setattr(
            "scarecrow.tap_routing_binding.strict_process_observations", self.observe
        )
        monkeypatch.setattr(
            "scarecrow.tap_routing_binding.native_macos_version", lambda: macos
        )

    def subscribe(self, callback):
        self.callbacks.append(callback)
        return lambda: self.cleanup.append(True)

    def observe(self):
        self.queries += 1
        return list(self.rows)


def _owner(tmp_path, *, gate=True, inventory=None, adapter=None):
    cfg = Config()
    cfg.ROUTING_HOST_GATE_OPEN = gate
    return HeadlessCaptureExecutor(
        cfg=cfg,
        monotonic_clock=lambda: 1000.0,  # frozen: the read throttle never elapses
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
        app_inventory=inventory,
        routing_binding=adapter,
    )


@pytest.fixture
def bound(tmp_path, monkeypatch):
    """Build owner plus runtime on an injected macOS 26 host with the gate open."""
    host = Host(monkeypatch)
    owner = _owner(tmp_path)
    runtime = RuntimeCoordinator(capture=owner)
    yield SimpleNamespace(host=host, owner=owner, runtime=runtime)
    owner.close_capture_controls()
    runtime.shutdown()


def _snapshot(rig, **option):
    response = rig.runtime.dispatch(command("capture_snapshot", **option))
    assert response.ok
    return response.payload


def test_gate_closed_installs_nothing_and_attaches_no_observer(tmp_path, monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("a closed gate must not touch observers, provider or OS probe")

    for name in ("subscribe_process_list", "subscribe_workspace"):
        monkeypatch.setattr(f"scarecrow.audio_app_inventory.{name}", forbidden)
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.strict_process_observations", forbidden
    )
    monkeypatch.setattr("scarecrow.tap_routing_binding.native_macos_version", forbidden)
    owner = _owner(tmp_path, gate=False)
    runtime = RuntimeCoordinator(capture=owner)
    try:
        assert not owner._app_inventory.has_provider
        assert not owner._tap_routing._production_inventory
        assert owner.app_routing_available() is False
        payload = runtime.dispatch(command("capture_snapshot")).payload
        assert payload["app_routing_available"] is False
        assert payload["inventory"]["availability"] == "unavailable"
    finally:
        owner.close_capture_controls()
        runtime.shutdown()


def test_gate_open_macos_26_installs_at_bind_without_a_query(bound):
    owner, host = bound.owner, bound.host
    assert owner._tap_routing._production_inventory
    assert owner._app_inventory.has_provider and owner._app_inventory._started
    assert len(host.callbacks) == 2 and host.queries == 0
    assert owner.app_routing_available() is True
    assert owner.capture_controls_snapshot()["app_routing_available"] is True


def test_macos_25_keeps_filters_hidden_even_with_the_gate_open(tmp_path, monkeypatch):
    host = Host(monkeypatch, macos=(25, 6, 0))
    owner = _owner(tmp_path)
    runtime = RuntimeCoordinator(capture=owner)
    try:
        assert not owner._tap_routing._production_inventory
        assert not owner._app_inventory.has_provider
        assert not host.callbacks and host.queries == 0
        assert owner.app_routing_available() is False
        payload = _snapshot(SimpleNamespace(runtime=runtime))
        assert payload["app_routing_available"] is False
    finally:
        owner.close_capture_controls()
        runtime.shutdown()


def test_installation_is_idempotent_across_a_repeat_bind(bound):
    inventory = bound.owner._app_inventory
    bound.owner.bind_runtime(bound.runtime)
    assert bound.owner._app_inventory is inventory and len(bound.host.callbacks) == 2


def test_injected_provider_and_fixture_adapter_are_never_replaced(
    tmp_path, monkeypatch
):
    host = Host(monkeypatch)
    injected = AudioAppInventory(lambda: [])
    api = SimpleNamespace(supports_bundle_routing=lambda: True)
    cases = (
        {"inventory": injected},
        {"adapter": CATapRoutingBinding(api, fixture_only=True)},
    )
    for kwargs in cases:
        owner = _owner(tmp_path, **kwargs)
        runtime = RuntimeCoordinator(capture=owner)
        try:
            assert not owner._tap_routing._production_inventory
            if "inventory" in kwargs:
                assert owner._app_inventory is injected
            else:
                assert not owner._app_inventory.has_provider
        finally:
            owner.close_capture_controls()
            runtime.shutdown()
    assert not host.callbacks and host.queries == 0


@pytest.mark.parametrize("failure", ["subscribe", "start"])
def test_failed_install_keeps_the_provider_less_default(tmp_path, monkeypatch, failure):
    host = Host(monkeypatch)
    closed = []

    def failed(*_args, **_kwargs):
        raise RuntimeError("injected install failure")

    if failure == "subscribe":
        monkeypatch.setattr("scarecrow.audio_app_inventory.subscribe_workspace", failed)
    else:
        monkeypatch.setattr(
            "scarecrow.tap_routing_binding.observed_inventory",
            lambda **_kw: SimpleNamespace(
                start=failed, close=lambda: closed.append(True)
            ),
        )
    owner = _owner(tmp_path)
    default = owner._app_inventory
    runtime = RuntimeCoordinator(capture=owner)
    try:
        assert owner._app_inventory is default and not default.has_provider
        assert not owner._tap_routing._production_inventory
        assert owner.app_routing_available() is False
        assert host.queries == 0
        if failure == "subscribe":  # the first, already attached observer is undone
            assert host.cleanup == [True]
        else:
            assert closed == [True]
        requested = owner._tap_routing._requested
        for callback in host.callbacks:
            callback()
        assert owner._tap_routing._requested == requested
    finally:
        owner.close_capture_controls()
        runtime.shutdown()


def test_observer_callback_invalidates_and_requests_without_querying(bound):
    routing = bound.owner._tap_routing
    for callback in bound.host.callbacks:
        callback()
    assert bound.host.queries == 0
    assert routing._requested == 2
    assert bound.owner._app_inventory.snapshot()["availability"] == "stale"


def test_idle_admitted_command_populates_the_picker_snapshot(bound):
    host = bound.host
    first = _snapshot(bound)["inventory"]
    assert host.queries == 1 and first["availability"] == "available"
    assert [app["bundle_id"] for app in first["apps"]] == [APP]
    assert _snapshot(bound)["inventory"]["revision"] == first["revision"]
    assert host.queries == 1  # an available cache is never re-queried
    host.rows = [AppObservation(APP, 111), AppObservation("com.other", 222)]
    for callback in host.callbacks:
        callback()
    assert host.queries == 1  # the callback itself never queries
    refreshed = _snapshot(bound)["inventory"]
    assert host.queries == 2 and len(refreshed["apps"]) == 2
    response = bound.runtime.dispatch(command("capture_inventory"))
    assert response.ok and host.queries == 2


def test_refresh_needs_admission_and_a_routing_free_cache_while_recording(bound):
    owner, host = bound.owner, bound.host
    assert owner.capture_inventory()["availability"] == "unavailable"  # no token
    assert owner.refresh_capture_inventory() is False and host.queries == 0
    owner._recording = True
    try:
        # An applied filter owns the cache: a read must not revoke its receipt.
        owner._tap_routing._binding_receipt = object()
        assert _snapshot(bound)["inventory"]["availability"] == "unavailable"
        assert host.queries == 0
        # With nothing to protect (All mode) a live recording refreshes too.
        owner._tap_routing._binding_receipt = None
        assert _snapshot(bound)["inventory"]["availability"] == "available"
        assert host.queries == 1
    finally:
        owner._recording = False


def test_a_failing_provider_leaves_the_cache_unavailable(bound):
    def broken():
        bound.host.queries += 1
        raise RuntimeError("process list unreadable")

    bound.owner._app_inventory._provider = broken
    assert _snapshot(bound)["inventory"]["availability"] == "unavailable"
    assert bound.host.queries == 1


def test_close_unsubscribes_and_fences_retained_callbacks(tmp_path, monkeypatch):
    host = Host(monkeypatch)
    owner = _owner(tmp_path)
    runtime = RuntimeCoordinator(capture=owner)
    routing = owner._tap_routing
    owner.close_capture_controls()
    runtime.shutdown()
    assert host.cleanup == [True, True]
    snapshot = owner._app_inventory.snapshot()
    requested = routing._requested
    for callback in host.callbacks:
        callback()
    assert routing._requested == requested
    assert owner._app_inventory.snapshot() == snapshot and host.queries == 0
    assert owner.refresh_capture_inventory() is False


def test_real_lazy_api_reads_the_injected_os_version(tmp_path, monkeypatch):
    host = Host(monkeypatch, macos=(26, 0, 0))
    owner = _owner(tmp_path)
    assert isinstance(owner._tap_routing.adapter.api, LazyCoreAudioTapAPI)
    runtime = RuntimeCoordinator(capture=owner)
    try:
        assert owner.app_routing_available() is True
    finally:
        owner.close_capture_controls()
        runtime.shutdown()
    assert host.queries == 0

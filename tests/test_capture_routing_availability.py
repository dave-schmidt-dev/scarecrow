"""ROUTING-DEAD-END: the owner reports whether Only/Except can ever filter."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from scarecrow.audio_app_inventory import AppObservation, AudioAppInventory
from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.config import Config
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.native_runtime.primitives import NullCaptureOwner
from scarecrow.tap_routing_binding import CATapRoutingBinding
from tests._native_runtime_support import command

# The owner's saved state on 2026-10-17: Only selected with no apps, rev 2.
SAVED_EMPTY_INCLUDE = {
    "schema_version": 1,
    "revision": 2,
    "routing_mode": "include",
    "include_bundle_ids": [],
    "exclude_bundle_ids": [],
    "mic_gain": "normal",
    "sys_gain": "normal",
}


def _saved_store(tmp_path):
    path = tmp_path / "capture-preferences.json"
    path.write_text(json.dumps(SAVED_EMPTY_INCLUDE))
    return CapturePreferencesStore(path)


class _Host:
    """An injected host OS: only the bundle-routing capability matters here."""

    def __init__(self, macos):
        self._macos = macos

    def supports_bundle_routing(self):
        return self._macos >= (26, 0, 0)


def _owner(store, *, gate=False, provider=None, macos=(26, 0, 0)):
    cfg = Config()
    cfg.ROUTING_HOST_GATE_OPEN = gate
    inventory = AudioAppInventory(provider) if provider is not None else None
    return HeadlessCaptureExecutor(
        cfg=cfg,
        preferences_store=store,
        app_inventory=inventory,
        routing_binding=CATapRoutingBinding(_Host(macos)),
    )


def _provider():
    return [AppObservation("com.example.app", 111)]


def test_production_defaults_report_app_routing_unavailable(tmp_path):
    owner = HeadlessCaptureExecutor(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json")
    )
    runtime = RuntimeCoordinator(capture=owner)
    try:
        for option in ({}, {"routing_details_version": 1}):
            response = runtime.dispatch(command("capture_snapshot", **option))
            assert response.ok
            assert response.payload["app_routing_available"] is False
    finally:
        runtime.shutdown()


@pytest.mark.parametrize(
    ("gate", "provider", "macos", "expected"),
    [
        (False, None, (26, 0, 0), False),
        (True, None, (26, 0, 0), False),
        (False, _provider, (26, 0, 0), False),
        (True, _provider, (26, 0, 0), True),
        (True, _provider, (27, 0, 0), True),
        (True, _provider, (25, 6, 0), False),  # M3: no bundle routing before 26
        (False, _provider, (25, 6, 0), False),
    ],
)
def test_availability_needs_gate_provider_and_bundle_routing_host(
    tmp_path, gate, provider, macos, expected
):
    owner = _owner(
        CapturePreferencesStore(tmp_path / "prefs.json"),
        gate=gate,
        provider=provider,
        macos=macos,
    )
    assert owner.app_routing_available() is expected
    assert owner.capture_controls_snapshot()["app_routing_available"] is expected


def test_owner_without_config_reports_unavailable(tmp_path):
    owner = NullCaptureOwner(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
        app_inventory=AudioAppInventory(_provider),
    )
    assert owner.capture_controls_snapshot()["app_routing_available"] is False


def test_saved_empty_include_is_reported_without_rewriting_preferences(tmp_path):
    store = _saved_store(tmp_path)
    before = store.path.read_bytes()
    owner = _owner(store)
    runtime = RuntimeCoordinator(capture=owner)
    try:
        for option in ({}, {"routing_details_version": 1}):
            response = runtime.dispatch(command("capture_snapshot", **option))
            assert response.ok
            assert response.payload["app_routing_available"] is False
            assert response.payload["preferences"]["routing_mode"] == "include"
            assert response.payload["preferences"]["revision"] == 2
            assert response.payload["routing"]["state"] == "unsupported"
    finally:
        runtime.shutdown()
    assert store.path.read_bytes() == before


def test_saved_include_fences_system_audio_until_explicit_all(tmp_path):
    store = _saved_store(tmp_path)
    assert _owner(store)._system_capture_mode == "strict"
    owner = _owner(store)
    runtime = RuntimeCoordinator(capture=owner)
    try:
        reset = runtime.dispatch(
            command(
                "capture_preferences_update",
                changes={"routing_mode": "all"},
                expected_revision=2,
            )
        )
        assert reset.ok
        assert reset.payload["preferences"]["routing_mode"] == "all"
        assert reset.payload["app_routing_available"] is False
    finally:
        runtime.shutdown()
    saved = json.loads(store.path.read_text())
    assert saved["routing_mode"] == "all" and saved["revision"] == 3
    # The next capture owner admits ordinary system audio again.
    assert _owner(store)._system_capture_mode == "legacy_unqualified"


def test_snapshot_does_not_query_provider_for_availability(tmp_path):
    def forbidden():
        pytest.fail("availability must not observe processes")

    cfg = SimpleNamespace(ROUTING_HOST_GATE_OPEN=True)
    owner = _owner(CapturePreferencesStore(tmp_path / "prefs.json"))
    owner._app_inventory = AudioAppInventory(forbidden)
    owner._cfg = cfg
    assert owner.app_routing_available() is True


# REAL-ROUTE M0b: a filter that can never apply is refused, never persisted.
@pytest.mark.parametrize(
    "changes",
    [
        {"routing_mode": "include"},
        {"routing_mode": "exclude"},
        {"routing_mode": "include", "include_bundle_ids": ["com.example.app"]},
        {"include_bundle_ids": ["com.example.app"]},
        {"exclude_bundle_ids": ["com.example.app"]},
    ],
)
def test_production_defaults_refuse_new_app_filter(tmp_path, changes):
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    owner = _owner(store)
    runtime = RuntimeCoordinator(capture=owner)
    try:
        response = runtime.dispatch(
            command("capture_preferences_update", changes=changes, expected_revision=0)
        )
        assert not response.ok
        assert response.error == "app filtering is unavailable; choose All"
    finally:
        runtime.shutdown()
    assert store.snapshot().revision == 0
    assert store.snapshot().routing_mode == "all"
    assert not store.path.exists()


def test_saved_include_still_accepts_gain_and_empty_list_edits(tmp_path):
    store = _saved_store(tmp_path)
    owner = _owner(store)
    gain = owner.update_capture_preferences({"mic_gain": "high"}, 2)
    assert gain["preferences"]["mic_gain"] == "high"
    cleared = owner.update_capture_preferences({"include_bundle_ids": []}, 3)
    # Clearing the (already empty) list is accepted; unchanged intent keeps rev 3.
    assert cleared["preferences"]["routing_mode"] == "include"
    assert cleared["preferences"]["revision"] == 3
    with pytest.raises(ValueError, match="app filtering is unavailable"):
        owner.update_capture_preferences({"routing_mode": "exclude"}, 3)
    assert store.snapshot().routing_mode == "include"
    assert store.snapshot().revision == 3


def test_open_gate_with_inventory_accepts_app_filter(tmp_path):
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    owner = _owner(store, gate=True, provider=_provider)
    result = owner.update_capture_preferences(
        {"routing_mode": "include", "include_bundle_ids": ["com.example.app"]}, 0
    )
    assert result["preferences"]["routing_mode"] == "include"
    assert result["preferences"]["include_bundle_ids"] == ["com.example.app"]

"""REAL-ROUTE gap (c): the app inventory's activity stays fresh, idle and recording.

Every test injects the clock and the process provider; nothing sleeps, listens to
the HAL or reaches a capture resource.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from scarecrow.audio_app_inventory import (
    ActivityRefresh,
    AppObservation,
    AudioAppInventory,
)
from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.config import Config
from scarecrow.inventory_read_refresh import ACTIVITY_REFRESH_INTERVAL_SECONDS
from scarecrow.native_runtime import RuntimeCoordinator
from tests._native_runtime_support import command

APP = "com.example.app"
OTHER = "com.example.other"
STEP = ACTIVITY_REFRESH_INTERVAL_SECONDS


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float = STEP) -> None:
        self.now += seconds


class Host:
    """Injected observers and process provider; counts every query."""

    def __init__(self, monkeypatch) -> None:
        self.callbacks: list = []
        self.queries = 0
        self.fail = False
        self.rows = [
            AppObservation(APP, 111, output_active=False),
            AppObservation(OTHER, 222, output_active=False),
        ]
        for name in ("subscribe_process_list", "subscribe_workspace"):
            monkeypatch.setattr(f"scarecrow.audio_app_inventory.{name}", self.subscribe)
        monkeypatch.setattr(
            "scarecrow.tap_routing_binding.strict_process_observations", self.observe
        )
        monkeypatch.setattr(
            "scarecrow.tap_routing_binding.native_macos_version", lambda: (26, 0, 0)
        )

    def subscribe(self, callback):
        self.callbacks.append(callback)
        return lambda: None

    def observe(self):
        self.queries += 1
        if self.fail:
            raise RuntimeError("process list unreadable")
        return list(self.rows)

    def set_active(self, bundle_id: str, active: bool | None) -> None:
        self.rows = [
            replace(row, output_active=active) if row.bundle_id == bundle_id else row
            for row in self.rows
        ]


class Rig(SimpleNamespace):
    def snapshot(self) -> dict:
        response = self.runtime.dispatch(command("capture_snapshot"))
        assert response.ok
        return response.payload["inventory"]

    def activity(self) -> dict:
        return {
            app["bundle_id"]: app["output_active"] for app in self.snapshot()["apps"]
        }


@pytest.fixture
def rig(tmp_path, monkeypatch):
    host, clock = Host(monkeypatch), Clock()
    cfg = Config()
    cfg.ROUTING_HOST_GATE_OPEN = True
    owner = HeadlessCaptureExecutor(
        cfg=cfg,
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
        monotonic_clock=clock,
    )
    runtime = RuntimeCoordinator(capture=owner)
    boundary = SimpleNamespace(revocations=0)
    boundary._lock = __import__("threading").RLock()
    boundary._recovery_used = boundary._recovery_pending = False
    boundary.revoke_intake = lambda: setattr(
        boundary, "revocations", boundary.revocations + 1
    )
    yield Rig(
        host=host,
        clock=clock,
        owner=owner,
        runtime=runtime,
        boundary=boundary,
        routing=owner._tap_routing,
    )
    owner._recording = False
    owner.close_capture_controls()
    runtime.shutdown()


def _filtered(rig) -> None:
    """Pretend a filter is applied; a full refresh would revoke its receipt."""
    rig.owner._recording = True
    rig.owner._system_boundary = rig.boundary
    rig.routing._binding_receipt = object()


def _fence(rig) -> tuple:
    inventory = rig.owner._app_inventory
    snap = inventory.snapshot()
    return (snap["revision"], snap["generation"], snap["availability"])


def test_idle_activity_flip_updates_output_active_without_a_new_revision(rig):
    assert rig.activity() == {APP: False, OTHER: False}
    first = _fence(rig)
    rig.host.set_active(APP, True)
    rig.clock.advance()
    assert rig.activity() == {APP: True, OTHER: False}
    assert _fence(rig) == first
    assert rig.host.queries == 2


def test_idle_reads_inside_the_interval_are_served_from_the_cache(rig):
    rig.snapshot()
    rig.host.set_active(APP, True)
    for _ in range(6):  # a burst of reads, all inside one interval
        rig.clock.advance(STEP / 10)
        assert rig.activity()[APP] is False
    assert rig.host.queries == 1
    rig.clock.advance(STEP)
    assert rig.activity()[APP] is True
    assert rig.host.queries == 2


def test_recording_in_all_mode_picks_up_an_activity_change(rig):
    rig.snapshot()
    rig.owner._recording = True
    first = _fence(rig)
    rig.host.set_active(OTHER, True)
    rig.clock.advance()
    assert rig.activity() == {APP: False, OTHER: True}
    assert _fence(rig) == first
    rig.host.set_active(OTHER, False)
    rig.clock.advance()
    assert rig.activity()[OTHER] is False


def test_recording_all_mode_stale_cache_is_refreshed_in_full(rig):
    rig.snapshot()
    rig.owner._recording = True
    rig.host.rows.append(AppObservation("com.example.third", 333))
    for callback in rig.host.callbacks:  # the observers only invalidate
        callback()
    assert rig.owner._app_inventory.snapshot()["availability"] == "stale"
    after = rig.snapshot()
    assert after["availability"] == "available"
    assert len(after["apps"]) == 3


def test_a_failed_refresh_keeps_the_last_snapshot_and_waits_an_interval(rig):
    before = rig.snapshot()
    rig.host.fail = True
    rig.owner._recording = True
    rig.clock.advance()
    assert rig.snapshot() == before
    queries = rig.host.queries
    rig.clock.advance(STEP / 2)
    assert rig.snapshot() == before and rig.host.queries == queries  # backed off
    rig.host.fail = False
    rig.host.set_active(APP, True)
    rig.clock.advance(STEP)
    assert rig.activity()[APP] is True


def test_activity_change_requests_no_routing_refresh_and_keeps_applied_evidence(rig):
    rig.snapshot()
    _filtered(rig)
    first, requested = _fence(rig), rig.routing._requested
    receipt = rig.routing._binding_receipt
    rig.host.set_active(APP, True)
    rig.clock.advance()
    assert rig.activity()[APP] is True
    assert _fence(rig) == first
    assert rig.routing._requested == requested
    assert rig.boundary.revocations == 0
    assert rig.routing._binding_receipt is receipt


def test_filtered_recording_never_runs_a_full_refresh_for_a_stale_cache(rig):
    rig.snapshot()
    _filtered(rig)
    for callback in rig.host.callbacks:
        callback()
    queries = rig.host.queries
    rig.clock.advance()
    assert rig.snapshot()["availability"] == "stale"
    assert rig.host.queries == queries  # the observer-requested reconcile owns it


def test_membership_drift_in_a_filtered_recording_acts_like_the_observers(rig):
    rig.snapshot()
    _filtered(rig)
    requested = rig.routing._requested
    rig.host.rows.append(AppObservation("com.example.third", 333))
    rig.clock.advance()
    assert rig.snapshot()["availability"] == "stale"
    assert rig.routing._requested == requested + 1
    assert rig.boundary.revocations == 1


def test_membership_drift_while_idle_refreshes_in_full(rig):
    first = rig.snapshot()
    rig.host.rows.append(AppObservation("com.example.third", 333))
    rig.clock.advance()
    after = rig.snapshot()
    assert len(after["apps"]) == 3 and after["revision"] == first["revision"] + 1
    assert rig.routing._requested == 0


def test_closed_gate_and_unadmitted_reads_never_query(rig):
    assert rig.owner.refresh_capture_inventory() is False  # no command admission
    assert rig.host.queries == 0
    rig.owner.close_capture_controls()
    rig.clock.advance()
    assert rig.owner.refresh_capture_inventory() is False
    assert rig.host.queries == 0


def test_a_gate_closed_after_bind_stops_every_read_query(rig):
    rig.owner._cfg.ROUTING_HOST_GATE_OPEN = False
    rig.snapshot()
    rig.owner._recording = True
    rig.clock.advance()
    rig.snapshot()
    assert rig.host.queries == 0


def test_a_failed_full_refresh_waits_an_interval_but_a_stale_cache_does_not(rig):
    rig.host.fail = True
    assert rig.snapshot()["availability"] == "unavailable"
    rig.clock.advance(STEP / 2)
    rig.snapshot()
    assert rig.host.queries == 1  # a burst against a failing host costs one query
    rig.host.fail = False
    rig.clock.advance(STEP)
    assert rig.snapshot()["availability"] == "available"
    for callback in rig.host.callbacks:
        callback()
    assert rig.snapshot()["availability"] == "available"  # no wait after a change
    assert rig.host.queries == 3


def test_a_read_right_after_the_owner_refreshed_reuses_that_query(rig, monkeypatch):
    rig.snapshot()
    rig.clock.advance()
    monkeypatch.setattr(rig.routing, "_admitted", lambda _token: True)
    assert rig.routing._prepare_inventory(object()) is True
    queries = rig.host.queries
    rig.snapshot()
    assert rig.host.queries == queries


def _inventory(rows):
    state = {"rows": list(rows), "fail": False}

    def provider():
        if state["fail"]:
            raise RuntimeError("unreadable")
        return list(state["rows"])

    inventory = AudioAppInventory(provider)
    inventory._started = True
    inventory.refresh()
    return inventory, state


def test_refresh_activity_updates_in_place_without_moving_the_fence():
    inventory, state = _inventory([AppObservation(APP, 1, output_active=False)])
    fence = inventory.snapshot()
    state["rows"] = [AppObservation(APP, 1, output_active=True)]
    assert inventory.refresh_activity() is ActivityRefresh.UPDATED
    after = inventory.snapshot()
    assert after["apps"][0]["output_active"] is True
    assert (after["revision"], after["generation"], after["availability"]) == (
        fence["revision"],
        fence["generation"],
        "available",
    )
    assert inventory.refresh_activity() is ActivityRefresh.UNCHANGED


@pytest.mark.parametrize(
    "rows",
    [
        [AppObservation(APP, 1), AppObservation(OTHER, 2)],  # an app appeared
        [],  # the app left
        [AppObservation(APP, 3)],  # the pid changed
        [AppObservation(OTHER, 1)],  # the identity changed
        [AppObservation(APP, 1, app_bundle_id="com.example.host")],
    ],
)
def test_refresh_activity_reports_membership_changes_without_publishing(rows):
    inventory, state = _inventory([AppObservation(APP, 1, output_active=False)])
    before = inventory.snapshot()
    state["rows"] = rows
    assert inventory.refresh_activity() is ActivityRefresh.MEMBERSHIP
    assert inventory.snapshot() == before


def test_refresh_activity_failure_or_bad_rows_keep_the_last_snapshot():
    inventory, state = _inventory([AppObservation(APP, 1, output_active=False)])
    before = inventory.snapshot()
    state["fail"] = True
    assert inventory.refresh_activity() is ActivityRefresh.FAILED
    state["fail"] = False
    state["rows"] = [AppObservation(APP, 1), AppObservation(OTHER, 1)]  # duplicate pid
    assert inventory.refresh_activity() is ActivityRefresh.FAILED
    assert inventory.snapshot() == before


def test_refresh_activity_declines_a_stale_closed_or_providerless_cache():
    inventory, _ = _inventory([AppObservation(APP, 1)])
    inventory.invalidate()
    assert inventory.refresh_activity() is ActivityRefresh.FAILED  # stale
    assert AudioAppInventory().refresh_activity() is ActivityRefresh.FAILED


def test_refresh_activity_drops_a_result_the_generation_has_superseded():
    holder: dict = {}

    def provider():
        if "inventory" in holder and holder.pop("bump", False):
            holder["inventory"].invalidate()  # an observer fires mid-query
        return [AppObservation(APP, 1, output_active=True)]

    inventory = AudioAppInventory(provider)
    holder["inventory"] = inventory
    inventory._started = True
    inventory.refresh()
    holder["bump"] = True
    assert inventory.refresh_activity() is ActivityRefresh.FAILED
    assert inventory.snapshot()["availability"] == "stale"

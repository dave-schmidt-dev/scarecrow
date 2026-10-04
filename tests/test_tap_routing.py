"""Hermetic fixture evidence, including real lifecycle admission and late fences."""

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

import pytest

from scarecrow.audio_app_inventory import AppObservation, AudioAppInventory
from scarecrow.capture_lifecycle import CaptureLifecycle, OperationKind, OperationToken
from scarecrow.capture_preferences import CapturePreferences
from scarecrow.tap_routing import (
    InjectedHAL,
    SelfIdentityProof,
    TapIdentity,
    TapRoutingFixture,
)

SELF = "com.zerodelta.scarecrow.mac"
HELPER = "com.zerodelta.scarecrow.helper"
MUSIC = "com.example.music"
STOPPED = "com.example.stopped"
OTHER = "com.example.other"


class Scheduler:
    """Queued, deterministic scheduler: no threads or wall-clock sleeps."""

    def __init__(self):
        self.work = []
        self.timers = []

    def submit(self, callback):
        future = Future()
        self.work.append((callback, future))
        return future

    def call_later(self, delay, callback):
        self.timers.append(callback)

    def run(self):
        callback, future = self.work.pop(0)
        future.set_result(callback())


@pytest.fixture
def rig():
    rows = [
        AppObservation(MUSIC, 101),
        AppObservation(SELF, 102),
        AppObservation(HELPER, 103),
    ]
    inventory = AudioAppInventory(lambda: rows, self_bundle_ids={HELPER})
    inventory.refresh()
    now = [10.0]
    scheduler = Scheduler()
    lifecycle = CaptureLifecycle(clock=lambda: now[0], scheduler=scheduler)
    calls = []
    state = [None]

    def setter(identity, description):
        calls.append(("set", identity, description))
        state[0] = description

    def reader(identity):
        calls.append(("read", identity))
        return state[0]

    hal = InjectedHAL(setter, reader, True, True)
    identity = TapIdentity("synthetic-existing-tap", "synthetic-existing-uuid")
    helper = TapRoutingFixture(
        lifecycle,
        inventory,
        identity=identity,
        hal=hal,
        fixture_only=True,
        clock=lambda: now[0],
    )
    r = SimpleNamespace(
        rows=rows,
        inventory=inventory,
        now=now,
        scheduler=scheduler,
        lifecycle=lifecycle,
        calls=calls,
        state=state,
        hal=hal,
        identity=identity,
        helper=helper,
    )
    yield r
    helper.close()
    inventory.close()
    lifecycle.close()
    assert not scheduler.work


def proof(r):
    return SelfIdentityProof(
        r.inventory.self_bundle_ids, r.inventory.snapshot()["generation"]
    )


def dispatch(
    r, preferences=None, *, self_proof=None, kind=OperationKind.COMMAND, helper=None
):
    helper = helper or r.helper
    handle = r.lifecycle.dispatch_operation(
        kind,
        lambda token: helper.apply(
            token, preferences or CapturePreferences(), self_proof or proof(r)
        ),
        success=lambda result: result.get("fixture_availability") == "verified",
    )
    r.scheduler.run()
    return handle.wait(0.1)


def assert_unavailable(result):
    assert result["availability"] == "unsupported"
    assert result["applied"] is None
    assert result["timing"]["availability"] == "unavailable"
    assert result["timing"]["unknown_reason"]
    assert "fixture_readback" not in result


@pytest.mark.parametrize(
    "mode,bundles,exclusive",
    [
        ("include", (MUSIC, STOPPED), False),
        ("exclude", tuple(sorted((SELF, HELPER, OTHER))), True),
        ("all", tuple(sorted((SELF, HELPER))), True),
    ],
)
def test_persistent_bundle_policy_on_same_existing_tap(rig, mode, bundles, exclusive):
    desired = CapturePreferences(
        revision=4,
        routing_mode=mode,
        include_bundle_ids=(STOPPED, MUSIC),
        exclude_bundle_ids=(OTHER,),
    )
    outcome = dispatch(rig, desired)
    assert outcome.ok
    actual = outcome.result["fixture_readback"]
    assert actual.bundle_ids == bundles
    assert actual.exclusive is exclusive
    assert actual.process_restore_enabled is True
    assert actual.mute_behavior == 0
    assert actual.identity is rig.identity
    assert actual.preferences_revision == 4
    assert actual.operation_generation == outcome.generation
    assert [call[:2] for call in rig.calls] == [
        ("set", rig.identity),
        ("read", rig.identity),
    ]
    assert outcome.result["applied"] is None
    assert outcome.result["evidence_kind"] == "injected-hal-fixture"
    assert outcome.result["timing"]["availability"] == "unavailable"
    assert desired.include_bundle_ids == (STOPPED, MUSIC)
    assert rig.inventory.snapshot()["apps"][0]["output_active"] is None


def test_empty_include_is_silent_and_never_global(rig):
    actual = dispatch(rig, CapturePreferences(routing_mode="include")).result[
        "fixture_readback"
    ]
    assert actual.bundle_ids == ()
    assert actual.exclusive is False
    assert actual.process_restore_enabled is True


def test_initially_stopped_launch_exit_restart_and_helper_churn(rig):
    desired = CapturePreferences(routing_mode="include", include_bundle_ids=(STOPPED,))
    descriptions = []
    for rows in (
        [],
        [AppObservation(STOPPED, 201)],
        [],
        [
            AppObservation(STOPPED, 301),
            AppObservation(STOPPED, 302),
            AppObservation(HELPER, 303),
        ],
    ):
        rig.rows[:] = rows
        rig.inventory.refresh()
        outcome = dispatch(rig, desired)
        assert outcome.ok
        descriptions.append(outcome.result["fixture_readback"])
    assert {item.bundle_ids for item in descriptions} == {(STOPPED,)}
    assert len({item.inventory_generation for item in descriptions}) == 4
    assert {item.identity for item in descriptions} == {rig.identity}
    assert len(rig.calls) == 8
    assert desired.include_bundle_ids == (STOPPED,)
    apps = {app["bundle_id"]: app for app in rig.inventory.snapshot()["apps"]}
    assert apps[STOPPED]["pids"] == [301, 302]


@pytest.mark.parametrize(
    "field,value",
    [
        ("identity", TapIdentity("second-tap", "other-uuid")),
        ("bundle_ids", (OTHER,)),
        ("exclusive", False),
        ("process_restore_enabled", False),
        ("mute_behavior", 1),
        ("preferences_revision", 999),
        ("inventory_revision", 999),
        ("inventory_generation", 999),
        ("operation_generation", 999),
        ("exclusive", 1),
        ("mute_behavior", False),
    ],
)
def test_readback_mismatch_cannot_publish_success(rig, field, value):
    hal = replace(
        rig.hal,
        read_description=lambda _identity: replace(rig.state[0], **{field: value}),
    )
    helper = TapRoutingFixture(
        rig.lifecycle,
        rig.inventory,
        identity=rig.identity,
        hal=hal,
        fixture_only=True,
        clock=lambda: rig.now[0],
    )
    try:
        outcome = dispatch(rig, helper=helper)
        assert not outcome.ok
        assert_unavailable(outcome.result)
        assert_unavailable(helper.snapshot())
    finally:
        helper.close()


@pytest.mark.parametrize("stage", ["setter", "readback"])
def test_hal_exception_is_unavailable(rig, stage):
    def fail(*_args):
        raise RuntimeError("injected failure")

    hal = replace(
        rig.hal,
        **{"set_description" if stage == "setter" else "read_description": fail},
    )
    helper = TapRoutingFixture(
        rig.lifecycle,
        rig.inventory,
        identity=rig.identity,
        hal=hal,
        fixture_only=True,
        clock=lambda: rig.now[0],
    )
    try:
        outcome = dispatch(rig, helper=helper)
        assert not outcome.ok
        assert_unavailable(outcome.result)
        assert_unavailable(helper.snapshot())
    finally:
        helper.close()


@pytest.mark.parametrize(
    "change",
    [
        "unavailable",
        "stale",
        "duplicate_pid",
        "self_selected",
        "unknown_self",
        "missing_helper",
        "old_self",
    ],
)
def test_untrusted_inventory_or_self_identity_denies_setter(rig, change):
    self_proof = proof(rig)
    desired = CapturePreferences()
    if change == "unavailable":
        rig.inventory.close()
        rig.inventory = AudioAppInventory()
        rig.helper._inventory = rig.inventory
    elif change == "stale":
        rig.inventory.invalidate()
    elif change == "duplicate_pid":
        rig.rows[:] = [AppObservation(MUSIC, 11), AppObservation(OTHER, 11)]
        rig.inventory.refresh()
    elif change == "self_selected":
        desired = CapturePreferences(
            routing_mode="include", include_bundle_ids=(HELPER,)
        )
    elif change == "unknown_self":
        self_proof = replace(self_proof, bundle_ids=frozenset())
    elif change == "missing_helper":
        self_proof = replace(self_proof, bundle_ids=frozenset({SELF}))
    else:
        rig.inventory.refresh()
    outcome = dispatch(rig, desired, self_proof=self_proof)
    assert not outcome.ok
    assert rig.calls == []
    assert_unavailable(outcome.result)


@pytest.mark.parametrize(
    "capability", ["bundle_ids_supported", "process_restore_supported"]
)
def test_missing_bundle_or_restoration_capability_has_no_process_fallback(
    rig, capability
):
    helper = TapRoutingFixture(
        rig.lifecycle,
        rig.inventory,
        identity=rig.identity,
        hal=replace(rig.hal, **{capability: False}),
        fixture_only=True,
    )
    try:
        assert not dispatch(rig, helper=helper).ok
        assert rig.calls == []
    finally:
        helper.close()


@pytest.mark.parametrize(
    "binding,clock",
    [
        (None, None),
        ({}, {}),
        (
            {"producer": "Voices5.1", "actual": True, "tap": "plausible"},
            {"origin": "device", "offset": 0, "authentic": True},
        ),
        ({"synthetic": True}, {"synthetic": True}),
    ],
)
def test_live_activation_permanently_unavailable_even_with_claimed_producer(
    rig, binding, clock
):
    assert_unavailable(TapRoutingFixture.runtime_capability(binding, clock))
    helper = TapRoutingFixture(
        rig.lifecycle, rig.inventory, identity=rig.identity, hal=rig.hal
    )
    try:
        assert_unavailable(dispatch(rig, helper=helper).result)
        assert rig.calls == []
    finally:
        helper.close()


def test_default_missing_injections_do_not_touch_hardware(rig, monkeypatch):
    import builtins
    import ctypes

    real_import = builtins.__import__

    def restricted(name, *args, **kwargs):
        if name in ("sounddevice", "AppKit", "CoreAudio", "scarecrow.audio_tap"):
            pytest.fail("hardware constructor/import attempted")
        return real_import(name, *args, **kwargs)

    def forbidden(*args, **kwargs):
        pytest.fail("framework or hardware loader attempted")

    monkeypatch.setattr(builtins, "__import__", restricted)
    monkeypatch.setattr(ctypes, "CDLL", forbidden)
    helper = TapRoutingFixture(rig.lifecycle, rig.inventory)
    try:
        assert_unavailable(dispatch(rig, helper=helper).result)
    finally:
        helper.close()


@pytest.mark.parametrize("stage", ["before_set", "after_set", "after_read"])
@pytest.mark.parametrize("fence", ["deadline", "expire", "stop", "close", "inventory"])
def test_every_mutation_and_publication_boundary_is_fenced(rig, stage, fence):
    def invalidate():
        if fence == "deadline":
            rig.now[0] = 100.0
        elif fence == "expire":
            rig.lifecycle.expire(rig.lifecycle.active.token.operation_id)
        elif fence == "stop":
            rig.lifecycle.stop_admission(expire_active=False)
        elif fence == "close":
            rig.helper.close()
        else:
            rig.inventory.invalidate()

    def setter(identity, description):
        rig.calls.append(("set", identity))
        rig.state[0] = description
        if stage == "after_set":
            invalidate()

    def reader(identity):
        rig.calls.append(("read", identity))
        if stage == "after_read":
            invalidate()
        return rig.state[0]

    rig.helper._hal = InjectedHAL(setter, reader, True, True)
    handle = rig.lifecycle.dispatch_operation(
        OperationKind.COMMAND,
        lambda token: rig.helper.apply(token, CapturePreferences(), proof(rig)),
        success=lambda result: result.get("fixture_availability") == "verified",
    )
    if stage == "before_set":
        invalidate()
    rig.scheduler.run()
    outcome = handle.wait(0.1)
    assert not outcome.ok
    if outcome.result is not None:
        assert_unavailable(outcome.result)
    assert_unavailable(rig.helper.snapshot())
    assert len(rig.calls) == {"before_set": 0, "after_set": 1, "after_read": 2}[stage]


def test_real_lifecycle_exclusive_admission_and_immutable_token(rig):
    first = rig.lifecycle.dispatch_operation(
        OperationKind.COMMAND,
        lambda token: rig.helper.apply(token, CapturePreferences(), proof(rig)),
    )
    busy = rig.lifecycle.dispatch_operation(
        OperationKind.COMMAND, lambda _token: pytest.fail("busy ran")
    )
    assert busy.wait(0.1).error_code == "busy"
    forged = OperationToken(
        first.operation_id, first.generation, OperationKind.COMMAND, 10, 40
    )
    assert_unavailable(rig.helper.apply(forged, CapturePreferences(), proof(rig)))
    assert rig.calls == []
    rig.scheduler.run()
    assert first.wait(0.1).ok
    assert not dispatch(rig, kind=OperationKind.START).ok


def test_old_preferences_revision_cannot_override_newer_fixture(rig):
    assert dispatch(rig, CapturePreferences(revision=10)).ok
    assert not dispatch(rig, CapturePreferences(revision=9, routing_mode="include")).ok
    assert len(rig.calls) == 2


def test_held_old_inventory_cannot_overwrite_newer_observation_or_route(rig):
    entered, release = Event(), Event()

    def old_provider():
        entered.set()
        assert release.wait(2)
        return [AppObservation(OTHER, 401)]

    rig.inventory._provider = old_provider
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(rig.inventory.refresh)
        try:
            assert entered.wait(2)
            rig.inventory._provider = lambda: [AppObservation(MUSIC, 501)]
            newest = rig.inventory.refresh()
            applied = dispatch(
                rig,
                CapturePreferences(routing_mode="include", include_bundle_ids=(MUSIC,)),
            )
            assert applied.ok
        finally:
            release.set()
        old = pending.result(2)
    assert old == newest == rig.inventory.snapshot()
    assert (
        rig.helper.snapshot()["fixture_readback"] == applied.result["fixture_readback"]
    )
    assert len(rig.calls) == 2


def test_close_unsubscribes_and_old_callbacks_cannot_publish(rig):
    callbacks, cleanup = [], []

    def subscribe(callback):
        callbacks.append(callback)
        return lambda: cleanup.append(True)

    rig.inventory.close()
    rig.inventory = AudioAppInventory(
        lambda: rig.rows,
        process_subscribe=subscribe,
        workspace_subscribe=subscribe,
        self_bundle_ids={HELPER},
    )
    rig.helper._inventory = rig.inventory
    rig.inventory.start()
    assert dispatch(rig).ok
    rig.inventory.close()
    snapshot = rig.inventory.snapshot()
    for callback in callbacks:
        callback()
    assert cleanup == [True, True]
    assert rig.inventory.snapshot() == snapshot
    assert_unavailable(rig.helper.snapshot())


def test_expired_held_setter_cannot_publish_after_new_generation(rig):
    entered, release = Event(), Event()

    def held_setter(identity, description):
        entered.set()
        assert release.wait(2)
        rig.state[0] = description

    rig.helper._hal = replace(rig.hal, set_description=held_setter)
    # Run the existing lifecycle's queued work on one bounded thread.
    first = rig.lifecycle.dispatch_operation(
        OperationKind.COMMAND,
        lambda token: rig.helper.apply(token, CapturePreferences(), proof(rig)),
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(rig.scheduler.run)
        try:
            assert entered.wait(2)
            assert rig.lifecycle.expire(first.operation_id)
            rig.helper._hal = rig.hal
            newer = dispatch(
                rig, CapturePreferences(revision=2, routing_mode="include")
            )
            assert not newer.ok
            assert_unavailable(newer.result)
            assert rig.calls == []  # Unresolved setter quarantines the HAL seam.
        finally:
            release.set()
        pending.result(2)
    assert first.wait(0.1).quarantined
    assert_unavailable(rig.helper.snapshot())
    newest = dispatch(rig, CapturePreferences(revision=2, routing_mode="include"))
    assert newest.ok
    assert rig.state[0] == newest.result["fixture_readback"]
    assert (
        rig.helper.snapshot()["fixture_readback"] == newest.result["fixture_readback"]
    )
    assert len(rig.calls) == 2  # Old setter never read back or published success.


def test_explicitly_discarded_capability_inputs_cannot_activate_after_success(rig):
    assert dispatch(rig).ok
    claims = {"production": True, "verified": True, "candidate": "fixture"}
    result = TapRoutingFixture.runtime_capability(claims, claims)
    assert_unavailable(result)
    assert claims == {"production": True, "verified": True, "candidate": "fixture"}

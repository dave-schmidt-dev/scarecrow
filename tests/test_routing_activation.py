"""Receipt validation for routing activation; hermetic, no host or device calls."""

from __future__ import annotations

import itertools
from dataclasses import replace

import numpy as np
import pytest
import soundfile as sf

from scarecrow.routing_activation import (
    BindingReceipt,
    ReceiptProvenance,
    _issue_binding_receipt,
    decide_activation,
)
from scarecrow.source_sample_clock import (
    ArchiveReservation,
    ArchiveWriteAck,
    CallbackExtent,
    ClockContext,
    ClockEnvelope,
    SourceClockLedger,
)
from scarecrow.sys_audio import SystemAudioCapture
from scarecrow.system_routing_boundary import SystemRoutingBoundary
from tests.test_system_routing_boundary import staged_capture as staged_capture

CTX = ClockContext(
    "rec-1", 1, "system", "seg-1", "asset-1", "epoch-1", 16000,
    ("mono",), "0" * 64, "1", None, "res-1",
)  # fmt: skip
BIND = _issue_binding_receipt(
    BindingReceipt("cand-1", 7, "uuid-7", 9, 1, 3, 4, 1, True)
)
OWNER = SourceClockLedger(CTX)  # stands in for the owner-held producer ledger
_IDS = itertools.count()


def acked(start=0, count=160, tag="a", ledger=OWNER):
    """Mint a producer receipt through the real ledger path."""
    context, tag = ledger.context, f"{tag}-{next(_IDS)}"
    cb = CallbackExtent(context, f"cb-{tag}", count, monotonic_start_ns=0,
                        monotonic_end_ns=count * 1_000_000_000 // 16000)  # fmt: skip
    ledger.receive(cb)
    ledger.reserve(
        ArchiveReservation(context, f"rs-{tag}", cb.receipt_id, start, count)
    )
    return ledger.acknowledge(ArchiveWriteAck(context, f"rs-{tag}", start, count))


def _ctx(env, **fields):
    return replace(env, context=replace(env.context, **fields))


def _nopos(env):
    return replace(env, archive_sample_start=None, availability="partial")


def decide(binding=BIND, clocks=None, **kw):
    clocks = [acked()] if clocks is None else clocks
    return decide_activation(binding, clocks, expected_binding=BIND, ledger=OWNER, **kw)


def test_valid_receipts_are_only_eligible_until_host_gate_opens():
    assert decide()["state"] == "eligible" and not decide()["active"]
    assert decide(host_gate_open=True)["active"] is True
    assert decide(host_gate_open="yes")["active"] is False


def test_wire_decoded_receipt_is_equal_but_never_owner_minted():
    env = acked()
    back = ClockEnvelope.from_dict(env.to_dict(), resource_incarnation="res-1")
    assert back == env and decide(clocks=[env])["state"] == "eligible"
    out = decide(clocks=[back], host_gate_open=True)
    assert out["state"] == "disabled" and "provenance" in out["reason"]


def test_forged_or_foreign_archive_ack_never_activates():
    real = acked()
    forged = ClockEnvelope(
        CTX, 160, archive_sample_start=0, monotonic_start_ns=0,
        monotonic_end_ns=10_000_000, availability="available",
        unknown_reason="native monotonic bounds unavailable",
        evidence_kind="archive_write_ack",
    )  # fmt: skip
    foreign = acked(ledger=SourceClockLedger(CTX))  # caller-built, same context
    for env in (forged, foreign, replace(real, sample_count=160)):
        out = decide(clocks=[env], host_gate_open=True)
        assert out == {
            "state": "disabled",
            "active": False,
            "reason": "source-clock receipt provenance unproven",
        }
        assert decide(clocks=[real, env], host_gate_open=True)["active"] is False
        prov = ReceiptProvenance(
            OWNER, segment=1, capture_generation=1, routing_revision=1
        )
        assert not prov.offer(env)


@pytest.mark.parametrize(
    "binding,clocks,reason",
    [
        (None, None, "binding receipt absent"),
        (BIND, [None], "source-clock receipt absent"),
        (BIND, [], "source-clock receipt absent"),
        (replace(BIND, candidate_id="other"), None, "mismatch: candidate_id"),
        (replace(BIND, tap_id=8), None, "mismatch: tap_id"),
        (replace(BIND, preferences_revision=2), None, "mismatch: preferences"),
        (replace(BIND, capture_generation=2), None, "mismatch: capture_generation"),
        (replace(BIND, restoration_verified=False), None, "restoration unproven"),
        (replace(BIND, evidence_kind="injected-hal-fixture"), None, "injected-only"),
        ({"claimed": True}, None, "binding receipt invalid"),
        (BIND, [{"producer": "Voices5.1"}], "source-clock receipt invalid"),
    ],
)
def test_absent_or_mismatched_receipts_disable_active_routing(binding, clocks, reason):
    for gate in (False, True):
        out = decide(binding, clocks, host_gate_open=gate)
        assert out["state"] == "disabled" and out["active"] is False
        assert reason in out["reason"]


@pytest.mark.parametrize(
    "mutate,reason",
    [
        (lambda e: replace(e, evidence_kind="injected_clock"), "not an actual"),
        (lambda e: replace(e, evidence_kind="archive_reservation"), "not an actual"),
        (lambda e: replace(e, evidence_kind="callback_extent"), "not an actual"),
        (lambda e: _nopos(e), "unavailable"),
        (lambda e: _ctx(e, routing_revision="2"), "context"),
        (lambda e: _ctx(e, capture_generation=2), "context"),
        (lambda e: _ctx(e, resource_incarnation="x"), "context"),
    ],
)  # fmt: skip
def test_injected_or_mismatched_clock_evidence_is_rejected(mutate, reason):
    out = decide(clocks=[mutate(acked())], host_gate_open=True)
    assert out["active"] is False and reason in out["reason"]
    assert decide(clocks=[acked(), mutate(acked(tag="b"))])["active"] is False


def test_every_receipt_must_be_valid():
    assert decide(clocks=[acked(), acked(tag="b", start=160)])["state"] == "eligible"
    bad = replace(acked(tag="b", start=160), evidence_kind="callback_gap")
    assert decide(clocks=[acked(), bad])["state"] == "disabled"


@pytest.fixture
def capture(tmp_path):
    value = SystemAudioCapture(tmp_path / "sys.wav", sample_rate=16000)
    value.start()
    yield value
    value.stop()


def test_receipt_provenance_round_trips_through_capture_boundary(capture):
    prov = ReceiptProvenance(OWNER, segment=1, capture_generation=1, routing_revision=1)
    assert not prov.offer(replace(acked(), evidence_kind="injected_clock"))
    assert prov.offer(acked(start=500))
    boundary = SystemRoutingBoundary(provenance=prov)
    boundary.bind(capture, generation=1, segment=1, revision=1)
    boundary.quiesce("test")
    proof = boundary.fresh_proof()
    assert proof is not None and proof.start_sample == 500
    assert boundary.resume(proof)
    got = []
    epoch, allowed = boundary.callback(np.zeros(160, np.float32), got.append)
    assert allowed and len(got) == 1 and epoch == boundary.epoch


def test_absent_or_wrong_count_receipt_closes_boundary_never_guesses(capture):
    prov = ReceiptProvenance(OWNER, segment=1, capture_generation=1, routing_revision=1)
    boundary = SystemRoutingBoundary(provenance=prov)
    boundary.bind(capture, generation=1, segment=1, revision=1)
    assert boundary.fresh_proof() is None
    got = []
    assert boundary.callback(np.zeros(160, np.float32), got.append)[1] is False
    assert boundary.close_requested and not got
    assert prov.offer(acked(count=161))
    assert boundary.callback(np.zeros(160, np.float32), got.append)[1] is False
    capture.stop()
    assert sf.info(capture._output_path).frames == 0


def _caps(binding=BIND, clocks=None, gate=False):
    from scarecrow.tap_routing import TapRoutingFixture

    return TapRoutingFixture.runtime_capability(
        binding,
        [acked()] if clocks is None else clocks,
        expected_binding=BIND,
        ledger=OWNER,
        host_gate_open=gate,
    )


def test_fixture_capability_default_disabled_and_active_only_with_all_inputs():
    from scarecrow.tap_routing import TapRoutingFixture

    default = TapRoutingFixture.runtime_capability()
    assert default["availability"] == "unsupported" and default["applied"] is None
    assert _caps()["availability"] == "unsupported"  # receipts ok, gate closed
    on = _caps(gate=True)
    assert on["availability"] == "active" and on["applied"] is True
    for bad in (
        _caps(None, gate=True),
        _caps(replace(BIND, tap_id=1), gate=True),
        _caps(clocks=[replace(acked(), evidence_kind="injected_clock")], gate=True),
        _caps(clocks=[_nopos(acked())], gate=True),
    ):
        assert bad["availability"] == "unsupported" and bad["applied"] is None
        assert bad["timing"]["unknown_reason"]


def test_owner_activation_gate_comes_only_from_config_and_sys_receipts_absent():
    from types import SimpleNamespace

    from scarecrow.config import Config
    from scarecrow.tap_routing_owner import OwnerTapRouting

    assert Config().ROUTING_HOST_GATE_OPEN is False

    def owner(open_, held=True):
        cfg = Config()
        cfg.ROUTING_HOST_GATE_OPEN = open_
        routing = OwnerTapRouting(
            SimpleNamespace(_default_cfg=lambda: cfg, _capture_generation=1),
            adapter=SimpleNamespace(fixture_only=True),
        )
        if held:  # owner's own readback receipt, verified context and ledger
            routing._binding_receipt = BIND
            routing._expected_binding = replace(BIND)
            routing._binding = SimpleNamespace(
                tap_id=7, tap_uuid="uuid-7", aggregate_id=9
            )
            routing._verified_context = (None, 1, 3, 4, 1)
            routing._clock_ledger = OWNER
        return routing

    closed, opened = owner(False), owner(True)
    assert opened.activation([acked()])["availability"] == "unsupported"
    assert closed.activation([acked()])["availability"] == "unsupported"
    assert "absent" in opened.activation(None)["unknown_reason"]
    # Production holds no receipt or system ledger (no sys PassiveSourceClock).
    assert owner(True, held=False).activation([acked()])["availability"] == (
        "unsupported"
    )


def test_owner_activation_ignores_caller_fabricated_binding_and_context():
    from types import SimpleNamespace

    from scarecrow.config import Config
    from scarecrow.tap_routing_owner import OwnerTapRouting

    cfg = Config()
    cfg.ROUTING_HOST_GATE_OPEN = True
    routing = OwnerTapRouting(
        SimpleNamespace(_default_cfg=lambda: cfg, _capture_generation=1),
        adapter=SimpleNamespace(fixture_only=True),
    )
    forged_ctx = replace(CTX, resource_incarnation="forged")
    for kw in (
        {"expected_binding": BIND, "context": CTX},
        {"expected_binding": BIND, "ledger": SourceClockLedger(forged_ctx)},
    ):
        with pytest.raises(TypeError):
            routing.activation([acked()], **kw)
    # Caller-built binding plus a receipt from the caller's own ledger: disabled.
    caller_ledger = SourceClockLedger(CTX)
    out = routing.activation([acked(ledger=caller_ledger)])
    assert out["availability"] == "unsupported" and out["applied"] is None
    routing._binding_receipt = BIND
    routing._expected_binding = replace(BIND)
    routing._clock_ledger = OWNER
    routing._verified_context = (None, 1, 3, 4, 1)
    assert routing.activation([acked()])["applied"] is None  # no owner tap bound
    routing._binding = SimpleNamespace(tap_id=8, tap_uuid="uuid-7", aggregate_id=9)
    assert routing.activation([acked()])["applied"] is None  # other tap
    routing._binding = SimpleNamespace(tap_id=7, tap_uuid="uuid-7", aggregate_id=9)
    assert routing.activation([acked(ledger=caller_ledger)])["applied"] is None
    # A held receipt that no longer matches the owner's verified readback.
    routing._verified_context = (None, 2, 3, 4, 1)
    assert routing.activation([acked()])["applied"] is None
    routing._verified_context = (None, 1, 3, 4, 1)
    routing.owner._capture_generation = 2
    assert routing.activation([acked()])["applied"] is None
    routing.owner._capture_generation = 1
    assert routing.activation([acked()])["applied"] is None


def test_routing_and_aec_observations_reach_session_events_unmodified(tmp_path):
    import json

    from scarecrow.capture_executor import HeadlessCaptureExecutor
    from tests._native_runtime_support import _HeadlessSession

    session = _HeadlessSession(tmp_path)
    owner = HeadlessCaptureExecutor(
        strict_system_routing=True, session_factory=lambda **_kw: session
    )
    owner._session = session
    boundary = owner._system_boundary
    assert boundary is not None
    boundary.quiesce("policy_transition")  # clocks unavailable: no positions
    boundary.flush_events()
    boundary.publish(
        {"type": "aec_gap", "start_sample": None, "end_sample": None, "state": "x"}
    )
    kinds = [e["type"] for e in session.events]
    assert kinds == ["routing_unavailable", "aec_gap"]
    for event in session.events:
        assert event["start_sample"] is None and event["end_sample"] is None
    replayed = [json.loads(json.dumps(e)) for e in session.events]
    assert replayed == session.events


@pytest.fixture
def production_owner(tmp_path, monkeypatch):
    """Run nonfixture owner branches with every host dependency replaced."""
    from types import SimpleNamespace

    from scarecrow.audio_app_inventory import AppObservation, AudioAppInventory
    from scarecrow.capture_executor import HeadlessCaptureExecutor
    from scarecrow.capture_preferences import CapturePreferencesStore
    from scarecrow.native_runtime import RuntimeCoordinator
    from tests.test_tap_routing_owner import production_case

    adapter, api, binding, _desired, _expected = production_case()
    callbacks, cleanup, observations = [], [], []

    def subscribe(callback):
        callbacks.append(callback)
        return lambda: cleanup.append(True)

    def observe():
        observations.append(True)
        return [AppObservation("com.example.app", 111)]

    monkeypatch.setattr(
        "scarecrow.audio_app_inventory.subscribe_process_list", subscribe
    )
    monkeypatch.setattr("scarecrow.audio_app_inventory.subscribe_workspace", subscribe)
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.strict_process_observations", observe
    )
    old = AudioAppInventory(lambda: [AppObservation("com.example.app", 111)])
    old.refresh()
    owner = HeadlessCaptureExecutor(
        preferences_store=CapturePreferencesStore(tmp_path / "prefs.json"),
        app_inventory=old,
        routing_binding=adapter,
    )
    runtime = RuntimeCoordinator(capture=owner)
    handle = binding.resource
    owner._recording, owner._session, owner._capture_generation = (
        True,
        SimpleNamespace(append_event=lambda event: True),
        1,
    )
    owner._aec_capture = SimpleNamespace(_handle=handle)
    owner._routing_candidate_id = "a" * 40
    owner._tap_routing.bind_existing(
        handle, lambda: owner._aec_capture._handle is handle
    )
    rig = SimpleNamespace(
        owner=owner,
        runtime=runtime,
        api=api,
        old=old,
        callbacks=callbacks,
        cleanup=cleanup,
        observations=observations,
    )
    yield rig
    owner._recording = False
    owner._session = owner._aec_capture = None
    owner.close_capture_controls()
    runtime.shutdown()


def production_update(rig, mode="include"):
    from tests._native_runtime_support import command

    return rig.runtime.dispatch(
        command(
            "capture_preferences_update",
            changes={
                "routing_mode": mode,
                "include_bundle_ids": ["com.example.app"],
            },
            expected_revision=0,
        )
    )


@pytest.mark.parametrize("qualified,mode", [(False, "include"), (True, "all")])
def test_nonfixture_unqualified_or_fresh_all_never_starts_inventory_or_hal(
    production_owner, qualified, mode
):
    rig = production_owner
    if qualified:
        rig.owner._qualified_app_audio_route = "same-tap"
    previous = rig.old.snapshot()
    result = production_update(rig, mode)
    assert result.ok and rig.owner._tap_routing.diagnostic()["state"] == "unavailable"
    assert not rig.api.calls and not rig.callbacks and not rig.observations
    assert rig.owner._app_inventory is rig.old and rig.old.snapshot() == previous


def test_nonfixture_refresh_is_requested_without_io_and_scheduled_once(
    production_owner,
):
    rig = production_owner
    rig.owner._qualified_app_audio_route = "same-tap"
    assert production_update(rig).ok
    controller = rig.owner._tap_routing
    assert controller._production_inventory and rig.owner._app_inventory is not rig.old
    assert len(rig.observations) == 1 and len(rig.api.calls) == 3
    for callback in rig.callbacks:
        callback()
        callback()
    assert len(rig.observations) == 1 and len(rig.api.calls) == 3
    assert rig.owner._app_inventory.snapshot()["availability"] == "stale"
    controller.flush_requested()
    assert controller._pending.wait(2).ok
    assert len(rig.observations) == 2 and len(rig.api.calls) == 6
    controller.flush_requested()
    assert len(rig.observations) == 2 and len(rig.api.calls) == 6


@pytest.mark.parametrize("failure", ["subscribe", "start"])
def test_nonfixture_failed_replacement_start_closes_new_and_keeps_old(
    production_owner, monkeypatch, failure
):
    from types import SimpleNamespace

    rig = production_owner
    rig.owner._qualified_app_audio_route = "same-tap"
    previous = rig.old.snapshot()
    closed = []

    def failed(*args, **kwargs):
        raise RuntimeError("injected start failure")

    if failure == "subscribe":
        monkeypatch.setattr("scarecrow.audio_app_inventory.subscribe_workspace", failed)
    else:
        monkeypatch.setattr(
            "scarecrow.tap_routing_binding.observed_inventory",
            lambda **kw: SimpleNamespace(
                start=failed, close=lambda: closed.append(True)
            ),
        )
    assert production_update(rig).ok
    assert rig.owner._app_inventory is rig.old
    assert rig.old._started and rig.old.snapshot() == previous
    assert not rig.owner._tap_routing._production_inventory
    assert not rig.api.calls and not rig.observations
    assert (rig.cleanup if failure == "subscribe" else closed) == [True]
    requested = rig.owner._tap_routing._requested
    for callback in rig.callbacks:
        callback()
    assert rig.owner._tap_routing._requested == requested


@pytest.mark.parametrize("change", ["inventory", "preferences", "session", "resource"])
def test_nonfixture_activation_rechecks_current_owner_context(
    production_owner, monkeypatch, change
):
    from types import SimpleNamespace

    rig = production_owner
    rig.owner._qualified_app_audio_route = "same-tap"
    assert production_update(rig).ok
    controller = rig.owner._tap_routing
    controller._clock_ledger = SourceClockLedger(CTX)
    # Forwarding requires the actual owner-held system writer's current ledger.
    rig.owner._sys_capture = SimpleNamespace(
        source_clock_ledger=controller._clock_ledger
    )
    clocks = [acked(ledger=controller._clock_ledger)]
    monkeypatch.setattr(
        rig.owner, "_default_cfg", lambda: SimpleNamespace(ROUTING_HOST_GATE_OPEN=True)
    )
    # Synthetic readback cannot apply. Hold an unminted receipt-shaped value
    # only to test which owner evidence would be forwarded or revoked.
    controller._binding_receipt = replace(controller._expected_binding)
    assert controller.activation(clocks)["applied"] is None
    forwarded = []

    def observe_forwarding(binding, clocks, **kwargs):
        forwarded.append((binding, kwargs["ledger"]))
        return {"applied": None}

    monkeypatch.setattr(
        "scarecrow.tap_routing.TapRoutingFixture.runtime_capability", observe_forwarding
    )
    controller.activation(clocks)
    assert forwarded[-1] == (controller._binding_receipt, controller._clock_ledger)
    if change == "inventory":
        rig.owner._app_inventory.invalidate()
    elif change == "preferences":
        rig.owner._preferences_store.update({"routing_mode": "exclude"}, 1)
    elif change == "session":
        rig.owner._session = object()
    else:
        rig.owner._aec_capture._handle = object()
    assert controller.activation(clocks)["applied"] is None
    assert forwarded[-1] == (None, None)
    assert len(rig.api.calls) == 3  # Activation checks cache/owner state, never HAL.


@pytest.mark.parametrize("scope", ["instance", "class"])
@pytest.mark.parametrize(
    "method",
    [
        "read_description",
        "set_description",
        "aggregate_composition",
        "aggregate_tap_uuids",
        "supports_bundle_routing",
    ],
)
def test_each_method_override_revokes_native_api_identity_without_host_calls(
    monkeypatch, scope, method
):
    from scarecrow.tap_routing_binding import LazyCoreAudioTapAPI, _declared_native_api

    api = LazyCoreAudioTapAPI()
    assert _declared_native_api(api)
    monkeypatch.setattr(
        api if scope == "instance" else LazyCoreAudioTapAPI, method, lambda *args: None
    )
    assert not _declared_native_api(api)


@pytest.mark.parametrize("scope", ["instance", "class"])
def test_patched_actual_api_can_only_publish_synthetic_diagnostic(monkeypatch, scope):
    from scarecrow.tap_routing_binding import CATapRoutingBinding, LazyCoreAudioTapAPI
    from tests.test_tap_routing_owner import production_case

    synthetic, fake, binding, desired, expected = production_case()
    api = LazyCoreAudioTapAPI()
    for name in (
        "read_description",
        "set_description",
        "aggregate_composition",
        "aggregate_tap_uuids",
        "supports_bundle_routing",
    ):
        callback = getattr(synthetic.api, name)
        if scope == "class":

            def delegated(_self, *args, _callback=callback):
                return _callback(*args)

            monkeypatch.setattr(LazyCoreAudioTapAPI, name, delegated)
        else:
            monkeypatch.setattr(api, name, callback)
    result = CATapRoutingBinding(api).verify_production(
        binding, desired, lambda: True, expected=expected
    )
    assert fake.calls == [("read", 31), ("set", 31), ("read", 31)]
    assert result["receipt"] is None
    assert result["evidence_kind"] == "synthetic-catap-readback"


def test_explicitly_synthetic_owner_admits_writer_epoch_then_activation(
    staged_capture,
    monkeypatch,
):
    """Controlled binding policy tests integration; no production receipt is minted."""
    import threading
    import time
    from types import SimpleNamespace

    from scarecrow.capture_lifecycle import OperationKind
    from scarecrow.tap_routing_owner import OwnerTapRouting

    capture, boundary, _current, _receipts, _completed, _acknowledged = staged_capture
    token = SimpleNamespace(deadline=time.monotonic() + 3, kind=OperationKind.COMMAND)
    session = object()
    prefs = SimpleNamespace(revision=1)
    inventory = {"availability": "available", "revision": 3, "generation": 4}
    owner = SimpleNamespace(
        _system_boundary=boundary,
        _sys_capture=capture,
        _session=session,
        _recording=True,
        _capture_generation=1,
        _qualified_app_audio_route="same-tap",
        _default_cfg=lambda: SimpleNamespace(ROUTING_HOST_GATE_OPEN=True),
        _app_inventory=SimpleNamespace(snapshot=lambda: inventory),
        _preferences_store=SimpleNamespace(snapshot=lambda: prefs),
        _capture_controls_runtime=SimpleNamespace(
            lifecycle=SimpleNamespace(
                active=SimpleNamespace(token=token, expired=False)
            )
        ),
        _monotonic=time.monotonic,
    )
    controller = OwnerTapRouting(owner, adapter=SimpleNamespace(fixture_only=False))
    receipt = BindingReceipt(
        "synthetic",
        7,
        "synthetic-tap",
        9,
        1,
        3,
        4,
        1,
        True,
        evidence_kind="explicit-synthetic-owner-test",
    )
    expected = replace(receipt)
    # The actual policy rejects these values; the controlled predicate exercises
    # owner/writer joining without disguising a fixture as native CATap proof.
    from scarecrow.routing_activation import binding_reason

    assert binding_reason(receipt, expected) is not None
    monkeypatch.setattr(
        "scarecrow.routing_activation.binding_reason",
        lambda r, e: None if r is receipt and e is expected else "synthetic mismatch",
    )
    controller._binding_receipt, controller._expected_binding = receipt, expected
    controller._binding = SimpleNamespace(
        tap_id=7, tap_uuid="synthetic-tap", aggregate_id=9
    )
    controller._resource_current = lambda: True
    controller._verified_context = (session, 1, 3, 4, 1)
    boundary.revision = 1
    previous_ledger = capture.source_clock_ledger
    assert controller.admit_boundary(token, prefs)
    assert capture._clock_context.routing_revision == "1"
    assert capture.source_clock_ledger is not previous_ledger
    assert boundary.reference_ready and not boundary.known
    completed = threading.Event()
    tail = capture._ingest_tail

    def observed(*args):
        tail(*args)
        completed.set()

    monkeypatch.setattr(capture, "_ingest_tail", observed)

    # No owner predicate may be reached from callbacks, DSP properties or writes.
    def forbidden():
        pytest.fail("owner predicate reached from the audio path")

    for name in ("_default_cfg", "_resource_current"):
        monkeypatch.setattr(
            owner if name == "_default_cfg" else controller, name, forbidden
        )
    monkeypatch.setattr(owner._app_inventory, "snapshot", forbidden)
    monkeypatch.setattr(owner._preferences_store, "snapshot", forbidden)
    capture.ingest_frames(np.full(160, 0.25, np.float32))
    assert completed.wait(1) and boundary.reference_ready
    with boundary.processing(boundary.epoch) as allowed:
        assert allowed
    monkeypatch.undo()
    assert controller.activation(capture.source_clock_ack)["applied"] is None
    # Re-enable only the explicit synthetic policy for the controlled decision.
    monkeypatch.setattr(
        "scarecrow.routing_activation.binding_reason",
        lambda r, e: None if r is receipt and e is expected else "synthetic mismatch",
    )
    assert controller.activation(capture.source_clock_ack)["applied"] is True
    controller._clock_ledger = previous_ledger
    assert controller.activation(capture.source_clock_ack)["applied"] is None
    controller.request_refresh()
    assert not boundary.reference_ready


def test_owner_event_during_validation_cannot_reopen_revoked_admission(staged_capture):
    capture, boundary, _current, _receipts, _completed, _acknowledged = staged_capture

    def revoked():
        boundary.revoke_intake()
        return True

    assert not boundary.admit_intake(capture._clock, current=revoked)
    assert not boundary.reference_ready


@pytest.mark.parametrize("rejection", ["format", "capacity", "stale"])
def test_epoch_precondition_rejection_preserves_exact_asset_and_stop(
    staged_capture,
    monkeypatch,
    rejection,
):
    import copy
    import time

    from scarecrow.session.archive_spans import ArchiveSpanError

    capture, _boundary, _current, _receipts, _completed, _acknowledged = staged_capture
    registry, context = capture._archive_registry, capture._clock_context
    before = copy.deepcopy(registry.assets)
    path = capture._output_path.parent / "archive_spans.json"
    before_bytes = path.read_bytes()
    candidate = replace(
        context,
        clock_epoch_id="rejected-epoch",
        sample_rate=48000 if rejection == "format" else context.sample_rate,
    )
    if rejection == "capacity":
        monkeypatch.setattr("scarecrow.session.archive_spans.MAX_CONTEXTS", 0)
    checks = []

    def current():
        checks.append(True)
        return rejection != "stale" or len(checks) < 2

    with pytest.raises((RuntimeError, ArchiveSpanError)):
        capture.routing_writer_barrier(
            current=current, context=candidate, deadline=time.monotonic() + 1
        )
    assert registry.assets == before and path.read_bytes() == before_bytes
    assert not registry.context_commit_failed(context) and not capture.disk_write_failed
    assert capture._clock_context is context
    capture.stop()
    assert capture.is_durably_closed


@pytest.mark.parametrize("state", ["unstarted", "stopped", "dead"])
def test_inactive_writer_barrier_rejects_without_queue_or_deadline_wait(
    staged_capture,
    monkeypatch,
    state,
):
    import threading
    import time

    capture, _boundary, _current, _receipts, _completed, _acknowledged = staged_capture
    if state == "stopped":
        capture.stop()
    elif state == "unstarted":
        monkeypatch.setattr(capture, "_writer_thread", None)
        monkeypatch.setattr(capture, "_recording", False)
    else:
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        monkeypatch.setattr(capture, "_writer_thread", dead)
    size = capture._write_queue.qsize()
    with pytest.raises(RuntimeError, match="inactive"):
        capture.routing_writer_barrier(
            current=lambda: True, deadline=time.monotonic() + 30
        )
    assert capture._write_queue.qsize() == size
    monkeypatch.undo()  # Restore real writer ownership before fixture Stop.

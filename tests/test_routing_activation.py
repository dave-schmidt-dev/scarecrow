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

CTX = ClockContext(
    "rec-1", 1, "system", "seg-1", "asset-1", "epoch-1", 16000,
    ("mono",), "0" * 64, "1", None, "res-1",
)  # fmt: skip
BIND = BindingReceipt("cand-1", 7, "uuid-7", 9, 1, 3, 4, 1, True)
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
    from scarecrow.tap_routing import OwnerTapRouting

    assert Config().ROUTING_HOST_GATE_OPEN is False

    def owner(open_, held=True):
        cfg = Config()
        cfg.ROUTING_HOST_GATE_OPEN = open_
        routing = OwnerTapRouting(
            SimpleNamespace(_default_cfg=lambda: cfg, _capture_generation=1)
        )
        if held:  # owner's own readback receipt, verified context and ledger
            routing._binding_receipt = BIND
            routing._binding = SimpleNamespace(
                tap_id=7, tap_uuid="uuid-7", aggregate_id=9
            )
            routing._verified_context = (None, 1, 3, 4, 1)
            routing._clock_ledger = OWNER
        return routing

    closed, opened = owner(False), owner(True)
    assert opened.activation([acked()])["availability"] == "active"
    assert closed.activation([acked()])["availability"] == "unsupported"
    assert "absent" in opened.activation(None)["unknown_reason"]
    # Production holds no receipt or system ledger (no sys PassiveSourceClock).
    assert owner(True, held=False).activation([acked()])["availability"] == (
        "unsupported"
    )


def test_owner_activation_ignores_caller_fabricated_binding_and_context():
    from types import SimpleNamespace

    from scarecrow.config import Config
    from scarecrow.tap_routing import OwnerTapRouting

    cfg = Config()
    cfg.ROUTING_HOST_GATE_OPEN = True
    routing = OwnerTapRouting(
        SimpleNamespace(_default_cfg=lambda: cfg, _capture_generation=1)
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
    assert routing.activation([acked()])["applied"] is True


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

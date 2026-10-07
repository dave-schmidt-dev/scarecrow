"""Echo candidates stay visible, keep their history, and restore pins visibility."""

import copy

import pytest

from scarecrow.live_speaker_reconciliation import (
    SuggestionConfig,
    TurnEvidence,
    _strip,
    merge,
)
from scarecrow.live_speaker_shadow import LiveSpeakerShadow
from scarecrow.recording_document import DocumentValidationError
from scarecrow.recording_machine_projection import (
    suggestion_digest,
    validate_suggestion,
)
from scarecrow.transcript_echo_review import EchoSide, echo_candidate, restore
from tests._live_speaker_support import Rig
from tests.test_recording_document_live import clock

CFG = SuggestionConfig("run-1", "cfg-1")
VEC = (0.3, 0.5, 0.2, 0.8)
SIDES = (EchoSide("ev-mic", VEC), EchoSide("ev-sys", VEC))


def side(turn_id, source, **over):
    over = {"clock": clock(0, source=source), **over}
    return TurnEvidence(turn_id, source, **over)


def candidate(dup=None, orig=None, sides=SIDES, **kw):
    return echo_candidate(
        CFG, dup or side("t0", "mic"), orig or side("t1", "sys"), sides, **kw
    )


def test_matching_pair_is_a_visible_unapplied_candidate_with_evidence():
    cand = candidate()
    assert (cand["status"], cand["reason"]) == ("suggested", "possible_echo_duplicate")
    assert cand["applied"] is False and cand["visibility"] == "visible"
    assert [
        (e["turn_id"], e["source"], e["evidence_id"]) for e in cand["evidence"]
    ] == [
        ("t0", "mic", "ev-mic"),
        ("t1", "sys", "ev-sys"),
    ]
    assert cand["history"] == [
        {
            "seq": 1,
            "status": "suggested",
            "reason": "possible_echo_duplicate",
            "visibility": "visible",
        }
    ]
    validate_suggestion(cand, "echo")
    with pytest.raises(DocumentValidationError):
        validate_suggestion(cand, "speaker")
    assert candidate(prior=cand) is cand  # duplicate evidence is a no-op


@pytest.mark.parametrize(
    ("dup", "orig", "sides", "status", "reason"),
    [
        (dict(overlap=True), {}, SIDES, "withheld", "overlap"),
        (dict(deliberate_repeat=True), {}, SIDES, "withheld", "deliberate_repeat"),
        (
            {},
            {},
            (EchoSide("a", VEC), EchoSide("b", (0.9, -0.5, 0.1, 0.0))),
            "withheld",
            "different_voice",
        ),
        (dict(aec="missing"), {}, SIDES, "unavailable", "missing_aec"),
        (dict(clock=None), {}, SIDES, "unavailable", "missing_clock"),
        ({}, dict(clock=None), SIDES, "unavailable", "missing_clock"),
        ({}, {}, (EchoSide("a"), EchoSide("b", VEC)), "unavailable", "no_embedding"),
    ],
)
def test_negative_cases_keep_the_candidate_visible_and_explain_why(
    dup, orig, sides, status, reason
):
    cand = candidate(side("t0", "mic", **dup), side("t1", "sys", **orig), sides)
    assert (cand["status"], cand["reason"]) == (status, reason)
    assert cand["visibility"] == "visible" and cand["applied"] is False


def test_restore_pins_visibility_and_later_evidence_cannot_unpin():
    cand = candidate()
    restored = restore(cand)
    assert restored["visibility_pinned"] is True and restored["visibility"] == "visible"
    assert restored["reason"] == "restored_by_user" and len(restored["history"]) == 2
    assert restore(restored) is restored
    later = candidate(side("t0", "mic", overlap=True), prior=restored)
    assert later["visibility_pinned"] is True and later["visibility"] == "visible"
    assert [h["reason"] for h in later["history"]] == [
        "possible_echo_duplicate",
        "restored_by_user",
        "overlap",
    ]
    assert all(h["visibility"] == "visible" for h in later["history"])
    validate_suggestion(later, "echo")


def test_validator_rejects_any_applied_or_hidden_candidate():
    cand = dict(candidate())
    for bad in ({"applied": True}, {"visibility": "hidden"}, {"status": "hidden"}):
        with pytest.raises(DocumentValidationError):
            forged = {**cand, **bad}
            forged["digest"] = suggestion_digest(forged)  # only the rule rejects
            validate_suggestion(forged, "echo")


def test_shadow_publishes_echo_without_changing_effective_fields_or_enrolling():
    rig = Rig()
    shadow = LiveSpeakerShadow(
        CFG, rig.publisher, rig.live, get_supervisor=lambda: rig.sup
    )
    try:
        baseline = rig.effective_fields()
        cand = shadow.observe_echo(side("t0", "mic"), side("t1", "sys"), SIDES)
        entry = rig.live.project()["entries"][0]
        assert (
            entry["echo_suggestion"]["digest"] == cand["digest"]
            and not entry["is_deleted"]
        )
        assert rig.effective_fields() == baseline
        restored = shadow.restore_echo("t0")
        assert restored["visibility_pinned"]
        assert (
            rig.live.project()["entries"][0]["echo_suggestion"]["digest"]
            == restored["digest"]
        )
        assert shadow.restore_echo("missing") is None
        shadow.observe_echo(side("t0", "mic", overlap=True), side("t1", "sys"), SIDES)
        final = shadow.candidates()["echo:t0"]
        assert final["visibility_pinned"] and final["visibility"] == "visible"
        assert rig.effective_fields() == baseline
        receipt = shadow.receipt()
        assert receipt["applied"] == 0 and not receipt["automatic_enrollment"]
    finally:
        shadow.scheduler.stop()
        rig.close()


def test_shadow_live_receipt_passes_the_live_check_and_nothing_else():
    rig = Rig()
    shadow = LiveSpeakerShadow(
        CFG, rig.publisher, rig.live, get_supervisor=lambda: rig.sup
    )
    try:
        shadow.observe_echo(side("t0", "mic"), side("t1", "sys"), SIDES)
        receipt = shadow.receipt()
        assert receipt["kind"] == "live"
        assert receipt["candidate_digest"] == shadow.digests()["candidate"]
        decision = shadow.request_activation({"live": receipt})
        assert decision.status == "rejected"
        assert "live" not in decision.missing
        assert set(decision.missing) == {
            "candidate",
            "configuration",
            "held_out",
            "authority",
        }
    finally:
        shadow.scheduler.stop()
        rig.close()


def test_shadow_candidates_are_deeply_detached_from_the_ledger():
    rig = Rig()
    shadow = LiveSpeakerShadow(
        CFG, rig.publisher, rig.live, get_supervisor=lambda: rig.sup
    )
    try:
        shadow.observe_echo(side("t0", "mic"), side("t1", "sys"), SIDES)
        baseline, receipt = copy.deepcopy(shadow.candidates()), shadow.receipt()
        leaked = shadow.candidates()["echo:t0"]
        leaked["history"][0]["status"] = "hidden"
        leaked["history"].append({"seq": 99})
        leaked["evidence"][0]["turn_id"] = "forged"
        assert shadow.candidates() == baseline
        assert shadow.receipt() == receipt
    finally:
        shadow.scheduler.stop()
        rig.close()


def test_validator_requires_the_canonical_candidate_digest():
    cand = candidate()
    validate_suggestion(cand, "echo")
    missing = {k: v for k, v in cand.items() if k != "digest"}
    stale = {**cand, "reason": "overlap"}  # body changed, old digest kept
    for bad in (missing, stale, {**cand, "digest": 7}):
        with pytest.raises(DocumentValidationError):
            validate_suggestion(bad, "echo")
    named = merge(None, {**_strip(cand), "label": "Zoë"})  # non-ASCII body
    validate_suggestion(named, "echo")

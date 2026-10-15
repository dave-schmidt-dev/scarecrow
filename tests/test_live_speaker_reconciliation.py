"""Shadow speaker reconciliation: suggestions only, human fields always win."""

import time

import pytest

from scarecrow.batch_jobs.live_sink import (
    LiveSessionBinder,
    LiveTurnSink,
    PersistedEvents,
)
from scarecrow.diarizer.excerpt_embeddings import ExcerptEmbedding, build_provenance
from scarecrow.live_speaker_activation import (
    REQUIRED_RECEIPTS,
    evaluate_activation,
    receipt_digest,
)
from scarecrow.live_speaker_reconciliation import (
    SuggestionConfig,
    TurnEvidence,
    speaker_candidate,
)
from scarecrow.live_speaker_shadow import RECEIPT_SCHEMA, LiveSpeakerShadow
from scarecrow.recording_machine_projection import suggestion_digest
from scarecrow.voice_reference_store import VoiceReferenceStore
from tests._live_speaker_support import Rig, fake_turn, make_pcm
from tests.test_recording_document_live import clock

CFG = SuggestionConfig("run-1", "cfg-1")
GOOD = clock(0)


def ev(**over):
    return TurnEvidence("t0", "mic", **{"clock": GOOD, **over})


def test_automatic_actions_cannot_be_enabled():
    for flag in ("automatic_naming", "automatic_hiding", "automatic_enrollment"):
        with pytest.raises(ValueError):
            SuggestionConfig("r", "c", **{flag: True})


def test_decisions_overlap_clock_voice_and_human_precedence():
    match = [("Speaker A", 0.93)]
    cand = speaker_candidate(CFG, ev(), matches=match)
    assert (cand["status"], cand["label"], cand["applied"]) == (
        "suggested",
        "Speaker A",
        False,
    )
    assert cand["visibility"] == "visible" and cand["run_id"] == "run-1"
    assert cand["config_digest"] == "cfg-1"
    cases = {
        "overlap": speaker_candidate(CFG, ev(overlap=True), matches=match),
        "missing_clock": speaker_candidate(CFG, ev(clock=None), matches=match),
        "different_voice": speaker_candidate(CFG, ev(), matches=[("B", 0.2)]),
        "no_active_reference": speaker_candidate(CFG, ev(), matches=[]),
        "no_embedding": speaker_candidate(CFG, ev(), matches=None),
        "worker_crashed": speaker_candidate(
            CFG, ev(), matches=None, failure="worker_crashed"
        ),
    }
    for reason, c in cases.items():
        assert c["reason"] == reason and c["applied"] is False and "label" not in c
    assert cases["overlap"]["status"] == "withheld"
    assert cases["missing_clock"]["status"] == "unavailable"
    late = speaker_candidate(
        CFG, ev(human_fields=frozenset({"speaker"}), human_speaker="Pat"), matches=match
    )
    assert (late["status"], late["reason"]) == (
        "superseded",
        "human_speaker_precedence",
    )
    assert (
        late["field_precedence"]["speaker"] == "human" and late["label"] == "Speaker A"
    )
    race = speaker_candidate(
        CFG,
        ev(human_fields=frozenset({"speaker"}), human_revision=3, basis_revision=2),
        matches=match,
    )
    assert race["reason"] == "human_edit_race"


def test_duplicate_is_idempotent_and_history_is_bounded_and_ordered():
    first = speaker_candidate(CFG, ev(), matches=[("A", 0.9)])
    again = speaker_candidate(CFG, ev(), matches=[("A", 0.9)], prior=first)
    assert again is first and len(first["history"]) == 1
    prior = first
    for n in range(30):
        prior = speaker_candidate(
            CFG, ev(overlap=bool(n % 2)), matches=[("A", 0.9)], prior=prior
        )
    assert len(prior["history"]) == 8 and prior["folded"] == 30 - 8
    seqs = [h["seq"] for h in prior["history"]]
    assert seqs == sorted(seqs) and seqs[-1] == 30
    assert all(h["visibility"] == "visible" for h in prior["history"])


def test_pending_references_never_match(tmp_path):
    rig = Rig()
    try:
        pcm = make_pcm()
        prov = build_provenance(
            pcm, rig.sup, source_digest=pcm.metadata.sha256, calibration_receipt="cal-1"
        )
        emb = ExcerptEmbedding((0.1,) * 8, prov)
        store = VoiceReferenceStore(tmp_path / "refs.json")
        store.remember(
            "SPEAKER_00", "Pat", remember_on=True, confirmed=True, embedding=emb
        )
        assert store.pending_count() == 1
        assert store.suggest(emb) == []  # pending + calibration receipt present
    finally:
        rig.close()


class Store:
    def __init__(self, matches):
        self.matches = matches

    def suggest(self, _query):
        return self.matches


def shadow_for(rig, matches=(("Speaker A", 0.95),), provider=True, **kw):
    return LiveSpeakerShadow(
        CFG,
        rig.publisher,
        rig.live,
        get_supervisor=lambda: rig.sup,
        store=Store(list(matches)),
        pcm_provider=rig.pcm if provider else None,
        **kw,
    )


def wait(cond, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_suggestion_is_published_read_only_and_never_applied():
    rig = Rig()
    shadow = shadow_for(rig)
    try:
        baseline = rig.effective_fields()
        started = time.monotonic()
        shadow.observe(fake_turn(0), "t0")
        assert time.monotonic() - started < 0.5  # enqueue only
        assert wait(lambda: "speaker:t0" in shadow.candidates())
        cand = shadow.candidates()["speaker:t0"]
        assert cand["status"] == "suggested" and cand["label"] == "Speaker A"
        proj = rig.live.project()
        assert proj["entries"][0]["suggestion"]["digest"] == cand["digest"]
        assert "suggestion" not in proj["entries"][1]
        assert rig.effective_fields() == baseline  # speaker/visibility/text untouched
        assert any(e["kind"] == "delta" for e in rig.events)
        assert shadow.receipt()["applied"] == 0
    finally:
        shadow.scheduler.stop()
        rig.close()


def test_late_label_and_human_edit_race_keep_the_human_speaker():
    rig = Rig()
    shadow = shadow_for(rig)
    try:
        decision = {
            "recording_id": "synthetic",
            "run_id": "r",
            "segment_id": "1",
            "source": "mic",
            "cluster_label": "A",
            "name": "Human",
            "remember": False,
            "provenance": "human",
            "entry_id": "line_0",
            "confirm_whole_entry": True,
        }
        rig.live.set_human_state(1, {}, {"line_0": decision})
        shadow.observe(fake_turn(0), "t0")
        assert wait(lambda: "speaker:t0" in shadow.candidates())
        cand = shadow.candidates()["speaker:t0"]
        assert (
            cand["status"] == "superseded"
            and cand["field_precedence"]["speaker"] == "human"
        )
        assert rig.live.project()["entries"][0]["speaker"] == "Human"
    finally:
        shadow.scheduler.stop()
        rig.close()


def test_missing_clock_missing_provider_and_runtime_failure_are_unavailable():
    rig = Rig(crash_always=True)
    shadow = shadow_for(rig, deadline_s=15)
    none = shadow_for(rig, provider=False)
    try:
        none.observe(fake_turn(1), "t1")
        assert none.candidates()["speaker:t1"]["reason"] == "source_span_unavailable"
        shadow.observe(fake_turn(2, available=False), "t2")
        assert shadow.candidates()["speaker:t2"]["reason"] == "missing_clock"
        started = time.monotonic()
        shadow.observe(fake_turn(0), "t0")
        assert time.monotonic() - started < 0.5  # capture never waits on a crash
        assert wait(lambda: "speaker:t0" in shadow.candidates())
        cand = shadow.candidates()["speaker:t0"]
        assert (cand["status"], cand["reason"]) == ("unavailable", "worker_crashed")
        assert "label" not in cand and shadow.scheduler.status()["state"] == "degraded"
    finally:
        shadow.scheduler.stop()
        none.scheduler.stop()
        rig.close()


def test_backlog_overflow_publishes_unavailable_suggestion():
    rig = Rig(delay_s=1.0)
    shadow = shadow_for(rig, max_backlog=1, deadline_s=30)
    try:
        shadow.observe(fake_turn(0), "t0")
        shadow.observe(fake_turn(1), "t1")
        assert shadow.candidates()["speaker:t1"]["reason"] == "backlog_full"
        assert wait(lambda: "speaker:t0" in shadow.candidates())
    finally:
        shadow.scheduler.stop()
        rig.close()


def test_activation_rejects_each_missing_receipt_and_never_applies():
    rig = Rig()
    shadow = shadow_for(rig)
    try:
        shadow.observe(fake_turn(0), "t0")
        assert wait(lambda: "speaker:t0" in shadow.candidates())
        before = shadow.digests()
        cand_digest = before["candidate"]

        def receipts():
            out = {}
            for name in REQUIRED_RECEIPTS:
                r = {
                    "kind": name,
                    "candidate_digest": cand_digest,
                    "config_digest": "cfg-1",
                }
                out[name] = {**r, "receipt_digest": receipt_digest(r)}
            return out

        assert shadow.request_activation(None).missing == REQUIRED_RECEIPTS
        for name in REQUIRED_RECEIPTS:
            partial = receipts()
            del partial[name]
            decision = shadow.request_activation(partial)
            assert (decision.status, decision.missing) == ("rejected", (name,))
        forged = receipts()
        forged["live"]["receipt_digest"] = "0" * 64
        assert shadow.request_activation(forged).missing == ("live",)
        wrong = {**receipts()["authority"], "candidate_digest": "f" * 64}
        assert evaluate_activation(
            cand_digest, "cfg-1", {**receipts(), "authority": wrong}
        ).missing == ("authority",)
        assert shadow.request_activation(receipts()).status == "eligible"
        assert shadow.digests() == before  # evaluation changes nothing
        assert shadow.receipt()["activation"] == "none"
    finally:
        shadow.scheduler.stop()
        rig.close()


def test_rollback_terminates_owned_inference_and_digests_are_unchanged():
    rig = Rig(delay_s=0.5)
    shadow = shadow_for(rig, deadline_s=30, max_backlog=4)
    try:
        shadow.observe(fake_turn(0), "t0")
        assert wait(lambda: "speaker:t0" in shadow.candidates())
        shadow.observe(fake_turn(1), "t1")
        shadow.observe(fake_turn(2), "t2")
        before = shadow.digests()
        outcome = shadow.rollback(timeout=15)
        assert outcome["owned_inference_terminated"] and outcome["unchanged"]
        assert outcome["digests"] == before == shadow.digests()
        st = shadow.scheduler.status()
        assert st["backlog"] == st["inflight"] == 0
        sup = rig.sup.status()["jobs"]
        assert all(j["state"] in ("done", "cancelled", "failed") for j in sup.values())
    finally:
        rig.close()
    assert rig.sup._proc is None or rig.sup._proc.poll() is not None


def test_receipt_binds_identity_and_asserts_nothing_applied():
    rig = Rig()
    shadow = shadow_for(rig)
    try:
        shadow.observe(fake_turn(0), "t0")
        assert wait(lambda: "speaker:t0" in shadow.candidates())
        r = shadow.receipt()
        assert r["schema"] == RECEIPT_SCHEMA and r["run_id"] == "run-1"
        assert r["config_digest"] == "cfg-1" and r["statuses"] == {"suggested": 1}
        assert not (
            r["automatic_naming"] or r["automatic_hiding"] or r["automatic_enrollment"]
        )
        assert r == shadow.receipt()
    finally:
        shadow.scheduler.stop()
        rig.close()


def test_turn_sink_observer_runs_after_the_span_map_and_failures_are_contained():
    rig = Rig(turns=0)
    seen = []
    from types import SimpleNamespace

    persisted = PersistedEvents()
    sink = LiveTurnSink(rig.publisher, rig.live, persisted, lambda t, i: seen.append(i))
    turn = SimpleNamespace(source="mic", elapsed=1, text="x", span_map=None)
    persisted.record({"source": "mic", "elapsed": 1, "text": "x"}, "line-0")
    # not appended to the live prefix, so the publisher refuses; the observer still runs
    assert sink(turn)["kind"] == "no_span_map" and seen == ["line-0"]
    boom = LiveTurnSink(rig.publisher, rig.live, persisted, lambda t, i: 1 / 0)
    persisted.record({"source": "mic", "elapsed": 1, "text": "x"}, "line-0")
    assert boom(turn)["kind"] == "no_span_map"
    binder = LiveSessionBinder(rig.publisher, observer_factory=lambda live: None)
    assert binder.live_recording_id is None
    rig.close()


def test_machine_stream_rejects_applied_hidden_and_wrong_field_candidates():
    from scarecrow.recording_document import DocumentValidationError

    rig = Rig()
    try:
        good = speaker_candidate(CFG, ev(), matches=[("A", 0.9)])

        def forged(**over):  # re-digested so only the named rule can reject
            value = {**good, **over}
            return {**value, "digest": suggestion_digest(value)}

        for fields in (
            {"suggestion": forged(applied=True)},
            {"suggestion": forged(visibility="hidden")},
            {"echo_suggestion": good},  # speaker candidate in the echo slot
            {"suggestion": forged(reason="")},
        ):
            with pytest.raises(DocumentValidationError):
                rig.live.machine_update("t0", fields, generation=0)
    finally:
        rig.close()


def test_poststop_membership_never_enables_live_automatic_actions():
    from scarecrow.live_speaker_reconciliation import SuggestionConfig

    with pytest.raises(ValueError):
        SuggestionConfig("archived-invocation", "a" * 64, automatic_naming=True)
    assert (
        speaker_candidate(CFG, ev(clock=None), matches=[("Avery", 1.0)])["applied"]
        is False
    )

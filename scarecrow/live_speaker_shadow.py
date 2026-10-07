"""Live shadow coordinator: turns in, read-only candidates out, nothing applied.

``observe`` runs on the batch/capture side and only builds evidence and offers
a bounded job; results arrive on the scheduler thread and are published as
machine ``suggestion`` fields, which materialization never reads. The shared
3.2 child does all inference. Runtime failure publishes ``unavailable``.
"""

from __future__ import annotations

import copy
import logging
import threading
from collections.abc import Callable
from dataclasses import replace

from scarecrow.diarizer.excerpt_embeddings import ExcerptEmbedding, build_provenance
from scarecrow.live_diarization_ipc import LiveJob, capture_callback
from scarecrow.live_diarization_supervisor import (
    LiveDiarizationScheduler,
    LiveResult,
)
from scarecrow.live_speaker_activation import (
    ActivationDecision,
    evaluate_activation,
    receipt_digest,
)
from scarecrow.live_speaker_reconciliation import (
    SuggestionConfig,
    TurnEvidence,
    candidate_digest,
    clock_available,
    evidence_digest,
    speaker_candidate,
    visibility_digest,
)
from scarecrow.transcript_echo_review import EchoSide, echo_candidate, restore

log = logging.getLogger(__name__)
RECEIPT_SCHEMA = "voices-canonical-events-shadow.v1"
FIELDS = {"speaker": "suggestion", "echo": "echo_suggestion"}


def clock_of(turn) -> dict | None:
    """First available exact clock span of a batch turn, else None."""
    span_map = getattr(turn, "span_map", None)
    for span in getattr(span_map, "spans", ()):
        if span.availability == "available":
            return span.to_dict()
    return None


class LiveSpeakerShadow:
    """One recording's shadow suggestions with rollback and an exact receipt."""

    def __init__(
        self,
        config: SuggestionConfig,
        publisher,
        live,
        *,
        get_supervisor: Callable,
        store=None,
        pcm_provider: Callable | None = None,
        overlap_of: Callable[[object], bool] = lambda turn: False,
        **scheduler_kwargs,
    ) -> None:
        self.config, self._publisher, self._live = config, publisher, live
        self._get_supervisor, self._store = get_supervisor, store
        self._pcm_provider, self._overlap_of = pcm_provider, overlap_of
        self._lock = threading.Lock()
        self._cands: dict[str, dict] = {}
        self._pending: dict[str, tuple[TurnEvidence, LiveJob]] = {}
        self._frozen = False
        self.publish_failures = 0
        self.scheduler = LiveDiarizationScheduler(
            get_supervisor, self._on_result, **scheduler_kwargs
        )

    # -- producer side (never loads, infers or waits) ----------------------
    def _evidence(self, turn, turn_id: str) -> TurnEvidence:
        fields, speaker, revision = self._live.human_view(turn_id)
        return TurnEvidence(
            turn_id,
            turn.source,
            clock=clock_of(turn),
            overlap=bool(self._overlap_of(turn)),
            human_fields=fields,
            human_speaker=speaker,
            human_revision=revision,
            basis_revision=revision,
        )

    def observe(self, turn, turn_id: str) -> None:
        """Offer one persisted turn; any problem becomes an unavailable candidate."""
        with capture_callback():
            evidence = self._evidence(turn, turn_id)
            if not clock_available(evidence.clock):  # no exact clock, no job
                return self._decide(evidence, None, "missing_clock")
            pcm = None
            try:
                pcm = self._pcm_provider(turn) if self._pcm_provider else None
            except Exception:
                log.warning("live source span provider failed", exc_info=True)
            if pcm is None:
                return self._decide(evidence, None, "source_span_unavailable")
            job = LiveJob(
                self.config.run_id,
                turn_id,
                turn.source,
                self.config.config_digest,
                pcm,
                evidence.human_revision,
            )
            with self._lock:
                self._pending[turn_id] = (evidence, job)
            decision = self.scheduler.offer(job)
            if not decision.accepted:
                with self._lock:
                    self._pending.pop(turn_id, None)
                self._decide(evidence, None, decision.reason)

    # -- scheduler thread --------------------------------------------------
    def _on_result(self, result: LiveResult) -> None:
        with self._lock:
            pending = self._pending.pop(result.job.turn_id, None)
            if self._frozen or pending is None:
                return
        evidence, job = pending
        matches, failure = None, None
        if result.status == "done" and result.vector is not None:
            try:
                prov = build_provenance(
                    job.pcm,
                    self._get_supervisor(),
                    source_digest=job.pcm.metadata.sha256,
                    calibration_receipt=self.config.calibration_receipt,
                )
                query = ExcerptEmbedding(result.vector, prov)
                matches = self._store.suggest(query) if self._store else []
            except Exception:
                failure = "reconciliation_failed"
        else:
            failure = result.reason or "unavailable"
        fields, speaker, revision = self._live.human_view(job.turn_id)
        evidence = replace(
            evidence,
            human_fields=fields,
            human_speaker=speaker,
            human_revision=revision,
        )
        self._decide(evidence, matches, failure)

    def _decide(self, evidence, matches, failure) -> None:
        with self._lock:
            if self._frozen:
                return
            key = f"speaker:{evidence.turn_id}"
            cand = speaker_candidate(
                self.config,
                evidence,
                matches=matches,
                failure=failure,
                prior=self._cands.get(key),
            )
            self._cands[key] = cand
        self._publish(evidence.turn_id, "suggestion", cand)

    def _publish(self, turn_id: str, field: str, cand: dict) -> None:
        try:
            self._publisher.update(
                self._live.recording_id,
                turn_id,
                {field: cand},
                generation=self._live.generation,
            )
        except Exception:  # capacity or guard: the candidate stays in the ledger
            self.publish_failures += 1
            log.warning("shadow candidate not published", exc_info=True)

    # -- echo candidates ---------------------------------------------------
    def observe_echo(
        self,
        duplicate: TurnEvidence,
        original: TurnEvidence,
        sides: tuple[EchoSide, EchoSide],
    ) -> dict:
        """Record a visible echo candidate for ``duplicate``; never hides it."""
        with self._lock:
            key = f"echo:{duplicate.turn_id}"
            cand = echo_candidate(
                self.config, duplicate, original, sides, prior=self._cands.get(key)
            )
            self._cands[key] = cand
        self._publish(duplicate.turn_id, "echo_suggestion", cand)
        return cand

    def restore_echo(self, turn_id: str) -> dict | None:
        """Pin the restored turn visible; later evidence cannot unpin it."""
        with self._lock:
            prior = self._cands.get(f"echo:{turn_id}")
            if prior is None:
                return None
            cand = self._cands[f"echo:{turn_id}"] = restore(prior)
        self._publish(turn_id, "echo_suggestion", cand)
        return cand

    # -- ledger, receipt, activation, rollback -----------------------------
    def candidates(self) -> dict[str, dict]:
        """Deep detached copy of every candidate by ``kind:turn_id``."""
        with self._lock:
            return copy.deepcopy(self._cands)

    def digests(self, cands: dict | None = None) -> dict:
        """Candidate, evidence and visibility digests of ``cands`` or the ledger."""
        cands = self.candidates() if cands is None else cands
        return {
            "candidate": candidate_digest(cands),
            "evidence": evidence_digest(cands),
            "visibility": visibility_digest(cands),
        }

    def receipt(self) -> dict:
        """Exact ``live`` activation receipt; asserts nothing was applied.

        Carries the top-level ``kind``/``candidate_digest`` that
        ``evaluate_activation`` binds, all from one ledger snapshot.
        """
        cands = self.candidates()
        digests = self.digests(cands)
        statuses: dict[str, int] = {}
        for cand in cands.values():
            statuses[cand["status"]] = statuses.get(cand["status"], 0) + 1
        body = {
            "schema": RECEIPT_SCHEMA,
            "kind": "live",
            "candidate_digest": digests["candidate"],
            "run_id": self.config.run_id,
            "config_digest": self.config.config_digest,
            "digests": digests,
            "candidates": len(cands),
            "statuses": statuses,
            "applied": 0,
            "automatic_naming": False,
            "automatic_hiding": False,
            "automatic_enrollment": False,
            "activation": "none",
        }
        return {**body, "receipt_digest": receipt_digest(body)}

    def request_activation(self, receipts: dict | None) -> ActivationDecision:
        """Evaluate only; no candidate, evidence or visibility ever changes."""
        return evaluate_activation(
            self.digests()["candidate"], self.config.config_digest, receipts
        )

    def rollback(self, timeout: float = 5.0) -> dict:
        """Stop owned live inference and prove the ledger is unchanged."""
        before = self.digests()
        with self._lock:
            self._frozen = True
        terminated = self.scheduler.stop(timeout)
        after = self.digests()
        return {
            "owned_inference_terminated": terminated,
            "unchanged": before == after,
            "digests": after,
        }

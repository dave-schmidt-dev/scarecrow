"""SpeakerLibrary embedding match and admit."""

from __future__ import annotations

import math
from dataclasses import asdict

import numpy as np

from .primitives import (
    EMBEDDING_DIM,
    MAX_SAMPLES_PER_PERSON,
    MIN_DURATION_S,
    AdmitResult,
    Match,
    SampleMeta,
    _cosine_sim,
    _make_sample_id,
    _normalize,
    log,
)


def validate_admission(
    embedding: np.ndarray, meta: SampleMeta, model: str
) -> str | None:
    """Reuse legacy admission gates for explicit schema-2 reference ingestion."""
    if not np.isfinite(embedding).all():
        return "non_finite"
    duration_reason = _duration_admission_reason(meta)
    if duration_reason is not None:
        return duration_reason
    if float(np.linalg.norm(embedding)) <= 0.0:
        return "zero_norm"
    if embedding.shape != (EMBEDDING_DIM,):
        return "wrong_dim"
    if meta.embedding_model != model:
        return "model_mismatch"
    return None


def _duration_admission_reason(meta: SampleMeta) -> str | None:
    """Reject non-finite durations and clips shorter than the shared minimum."""
    try:
        duration = float(meta.duration_s)
    except (TypeError, ValueError, OverflowError):
        return "invalid_duration"
    if not math.isfinite(duration):
        return "invalid_duration"
    if duration < MIN_DURATION_S:
        return "duration_below_10s"
    return None


class MatchMixin:
    """SpeakerLibrary embedding match/admit/evict."""

    # ------------------------------------------------------------------
    # Matching
    # ------------------------------------------------------------------

    def match(
        self, embedding: np.ndarray, *, corrected_origins: list[dict] | None = None
    ) -> list[Match]:
        """Find best-matching speakers for *embedding*.

        Performs explicit L2 normalization (V4: pyannote embeddings are not
        unit-normalized).  Zero-norm query returns empty list.  Stored
        zero-norm samples are skipped (V5).

        Person score = max cosine similarity over that person's samples.
        Results sorted descending by score; all persons included (even
        ``"none"``-tier) so callers can inspect the best non-suggestion match.

        Args:
            embedding: Raw 256-dim voice embedding from pyannote.

        Returns:
            List of :class:`Match` objects sorted by score descending, or
            ``[]`` if model is mismatched, the query is zero-norm, or the
            library is empty.
        """
        if not self._model_matches_flag:
            log.warning(
                "SpeakerLibrary.match: model mismatch -- returning [];"
                " rebuild library first"
            )
            return []

        query_norm = _normalize(embedding.astype(np.float64))
        if query_norm is None:
            log.warning(
                "SpeakerLibrary.match: zero-norm query embedding -- returning []"
            )
            return []

        results: list[Match] = []
        for name, samples in self._speakers.items():
            best_score: float | None = None
            for sample in samples:
                from scarecrow.recording_document_projection import (
                    reference_quarantined,
                )

                if reference_quarantined(sample, corrected_origins or []):
                    continue
                raw = np.array(sample["embedding"], dtype=np.float64)
                sv = _normalize(raw)
                if sv is None:
                    # Defensive: zero-norm stored sample -- skip (V5)
                    log.debug(
                        "SpeakerLibrary.match: skipping zero-norm sample"
                        " for %s (id=%s)",
                        name,
                        sample.get("sample_id", "?"),
                    )
                    continue
                score = _cosine_sim(query_norm, sv)
                if best_score is None or score > best_score:
                    best_score = score

            if best_score is None:
                # All samples for this person were zero-norm — skip
                continue

            if best_score >= self._t_high:
                tier = "high"
            elif best_score >= self._t_low:
                tier = "low"
            else:
                tier = "none"

            results.append(Match(name=name, score=best_score, tier=tier))

        results.sort(key=lambda m: m.score, reverse=True)
        return results

    # ------------------------------------------------------------------
    # Admission
    # ------------------------------------------------------------------

    def admit(
        self,
        name: str,
        embedding: np.ndarray,
        meta: SampleMeta,
    ) -> AdmitResult:
        """Attempt to admit a new embedding sample for *name*.

        Gates (all must pass):
        - ``meta.duration_s >= MIN_DURATION_S``
        - ``np.linalg.norm(embedding) > 0``
        - ``len(embedding) == EMBEDDING_DIM``
        - ``meta.embedding_model == self.embedding_model``

        Idempotent: the sample ID is derived from ``(name, meta.session,
        embedding)`` (see :func:`_make_sample_id`).  If a sample with that ID
        already exists for *name*, this call is a no-op -- no append, no
        eviction -- and returns ``reason="duplicate"``.  This makes
        re-labeling the same cluster in the same session safe to repeat.

        A person at MAX_SAMPLES_PER_PERSON is left unchanged and the new sample
        is refused. Existing profiles above the new limit remain readable and
        are never silently trimmed.

        Args:
            name: Speaker name (case-sensitive).
            embedding: Raw embedding vector.
            meta: Admission metadata.

        Returns:
            :class:`AdmitResult` with outcome details.  A non-finite
            (NaN/Infinity) embedding is rejected with ``reason="non_finite"``
            and a logged warning (INV-8) -- like the other gates it does not
            raise, so a poisoned sidecar cannot abort a batch admission run.
            The store's never-persist-non-finite guarantee is enforced
            separately at the write boundary by ``save(allow_nan=False)``.
        """
        # -- Gate: finiteness (INV-8) -- must run before the zero-norm check,
        # since a NaN embedding's norm is itself NaN and `NaN <= 0.0` is
        # False, so it would otherwise slip past that gate undetected.
        # Rejected gracefully (like the sibling gates below) rather than
        # raised: a poisoned per-session sidecar must not abort a whole batch
        # calibration/rebuild. The store's persist-guarantee is still held by
        # save(allow_nan=False); this gate + a warning surface the corruption
        # (INV-6) without crashing the caller.
        if not np.isfinite(embedding).all():
            log.warning(
                "SpeakerLibrary.admit: embedding for %r (session=%r) contains"
                " non-finite values (NaN/Infinity) -- rejected (INV-8)",
                name,
                meta.session,
            )
            return AdmitResult(
                ok=False,
                reason="non_finite",
                sample_id=None,
                evicted_sample_id=None,
            )

        # -- Gate: duration
        duration_reason = _duration_admission_reason(meta)
        if duration_reason is not None:
            return AdmitResult(
                ok=False,
                reason=duration_reason,
                sample_id=None,
                evicted_sample_id=None,
            )

        # -- Gate: zero-norm
        if float(np.linalg.norm(embedding)) <= 0.0:
            return AdmitResult(
                ok=False, reason="zero_norm", sample_id=None, evicted_sample_id=None
            )

        # -- Gate: dimension
        if embedding.ndim != 1 or embedding.shape[0] != EMBEDDING_DIM:
            return AdmitResult(
                ok=False, reason="wrong_dim", sample_id=None, evicted_sample_id=None
            )

        # -- Gate: model coupling
        if meta.embedding_model != self._embedding_model:
            return AdmitResult(
                ok=False,
                reason="model_mismatch",
                sample_id=None,
                evicted_sample_id=None,
            )

        sample_id = _make_sample_id(name, meta.session, embedding)

        # -- Idempotency: same (name, session, embedding) already admitted --
        if any(s["sample_id"] == sample_id for s in self._speakers.get(name, [])):
            log.debug(
                "SpeakerLibrary.admit: duplicate sample %s for %r (session=%s) "
                "-- no-op",
                sample_id,
                name,
                meta.session,
            )
            return AdmitResult(
                ok=False,
                reason="duplicate",
                sample_id=sample_id,
                evicted_sample_id=None,
            )

        if len(self._speakers.get(name, [])) >= MAX_SAMPLES_PER_PERSON:
            return AdmitResult(
                ok=False,
                reason="capacity_full",
                sample_id=None,
                evicted_sample_id=None,
            )

        sample_dict = {
            "sample_id": sample_id,
            "embedding": embedding.tolist(),
            "meta": asdict(meta),
        }

        self._speakers.setdefault(name, []).append(sample_dict)
        log.debug(
            "SpeakerLibrary.admit: admitted sample %s for %r",
            sample_id,
            name,
        )
        return AdmitResult(
            ok=True, reason="ok", sample_id=sample_id, evicted_sample_id=None
        )

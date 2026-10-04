"""SpeakerLibrary embedding match/admit/evict."""

from __future__ import annotations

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
    if meta.duration_s < MIN_DURATION_S:
        return "duration_below_5s"
    if float(np.linalg.norm(embedding)) <= 0.0:
        return "zero_norm"
    if embedding.shape != (EMBEDDING_DIM,):
        return "wrong_dim"
    if meta.embedding_model != model:
        return "model_mismatch"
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

        If the person's sample count exceeds MAX_SAMPLES_PER_PERSON after
        appending, the highest-mean-similarity-to-others sample is evicted
        (D8).  The just-admitted sample is never the eviction candidate.
        Tiebreaker: lexicographically smaller ``sample_id`` is evicted first.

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
        if meta.duration_s < MIN_DURATION_S:
            return AdmitResult(
                ok=False,
                reason="duration_below_5s",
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

        sample_dict = {
            "sample_id": sample_id,
            "embedding": embedding.tolist(),
            "meta": asdict(meta),
        }

        if name not in self._speakers:
            self._speakers[name] = []
        self._speakers[name].append(sample_dict)

        evicted_id: str | None = None

        if len(self._speakers[name]) > MAX_SAMPLES_PER_PERSON:
            evicted_id = self._evict_most_redundant(name, just_added_id=sample_id)

        reason = f"ok_evicted:{evicted_id}" if evicted_id is not None else "ok"

        log.debug(
            "SpeakerLibrary.admit: admitted sample %s for %r (evicted=%s)",
            sample_id,
            name,
            evicted_id,
        )
        return AdmitResult(
            ok=True, reason=reason, sample_id=sample_id, evicted_sample_id=evicted_id
        )

    def _evict_most_redundant(self, name: str, just_added_id: str) -> str:
        """Evict the most redundant sample from *name*'s list.

        Redundancy = mean cosine similarity to all OTHER samples for that
        person (excluding the sample being scored and the just-added sample
        from the eviction candidates, per D8).

        Tiebreaker: lexicographically smaller ``sample_id`` is evicted.

        Args:
            name: Speaker name.
            just_added_id: sample_id of the most-recently admitted sample
                (must never be evicted).

        Returns:
            The ``sample_id`` of the evicted sample.
        """
        samples = self._speakers[name]
        # Normalize all embeddings upfront
        norms: list[np.ndarray | None] = []
        for s in samples:
            raw = np.array(s["embedding"], dtype=np.float64)
            norms.append(_normalize(raw))

        n = len(samples)
        # Compute mean similarity for each sample to all OTHER samples
        mean_sims: list[tuple[float, str, int]] = []
        for i, sample in enumerate(samples):
            sid = sample["sample_id"]
            nv = norms[i]
            if nv is None:
                # Zero-norm: treat as maximally redundant (similarity=1.0) so
                # it gets evicted preferentially — but should not exist since
                # admit gates it out.
                mean_sims.append((1.0, sid, i))
                continue
            others = [norms[j] for j in range(n) if j != i and norms[j] is not None]
            if not others:
                sim = 0.0
            else:
                sim = float(np.mean([_cosine_sim(nv, ov) for ov in others]))
            mean_sims.append((sim, sid, i))

        # Eviction candidates: all except the just-added sample
        candidates = [
            (sim, sid, idx) for sim, sid, idx in mean_sims if sid != just_added_id
        ]

        # Sort: highest mean sim first (most redundant); tiebreak by sample_id ascending
        candidates.sort(key=lambda x: (-x[0], x[1]))

        _, evict_sid, evict_idx = candidates[0]

        del self._speakers[name][evict_idx]
        return evict_sid

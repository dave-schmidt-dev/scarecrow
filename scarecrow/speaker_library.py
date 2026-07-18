"""Persistent speaker fingerprint library for Scarecrow.

Stores best-of-N (N=5) voice embeddings per person, matches incoming embeddings
by cosine similarity, and gates admission on duration, norm, dimensionality, and
embedding model ID.

No pyannote, torch, or diarizer imports — pure numpy + stdlib.

Typical usage::

    library = SpeakerLibrary.load(SpeakerLibrary.default_path())
    matches = library.match(embedding)
    if matches and matches[0].tier == "high":
        print(f"Looks like {matches[0].name} ({matches[0].score:.2f})")
    result = library.admit("Alice", embedding, meta)
    library.save()
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import math
import os
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TypeVar

import numpy as np

from scarecrow.config import config

log = logging.getLogger(__name__)

T = TypeVar("T")

# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------

#: Embedding model used by the pyannote 3.1 pipeline internals (V3).
EMBEDDING_MODEL_ID: str = "pyannote/wespeaker-voxceleb-resnet34-LM"

#: Expected embedding dimensionality for the above model.
EMBEDDING_DIM: int = 256

#: Maximum samples stored per person (D1/D8).
MAX_SAMPLES_PER_PERSON: int = 5

#: Default minimum cluster speaking duration for admission gate (A1/D1).
MIN_DURATION_S: float = 5.0

#: Default thresholds before calibration (D5).
DEFAULT_T_HIGH: float = 0.70
DEFAULT_T_LOW: float = 0.55

#: JSON schema version for ``known_speakers.json``.
SCHEMA_VERSION: int = 1


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class SampleMeta:
    """Metadata stored alongside each voice embedding sample.

    Args:
        session: Session directory name the sample came from.
        date: ISO-format date string (YYYY-MM-DD).
        duration_s: Total speaking duration of the cluster in seconds.
        similarity_at_admission: Cosine similarity to the closest existing
            sample at the time of admission, or ``None`` for the first sample.
        embedding_model: Model ID that produced this embedding.
    """

    session: str
    date: str
    duration_s: float
    similarity_at_admission: float | None
    embedding_model: str


@dataclass
class Match:
    """A single speaker identification result.

    Args:
        name: Speaker name.
        score: Cosine similarity score (0-1 after normalization).
        tier: Confidence tier -- ``"high"`` (>=T_high), ``"low"`` (T_low-T_high),
            or ``"none"`` (<T_low).
    """

    name: str
    score: float
    tier: str  # "high" | "low" | "none"


@dataclass
class AdmitResult:
    """Result of a :meth:`SpeakerLibrary.admit` call.

    Args:
        ok: ``True`` if the sample was accepted.
        reason: Machine-readable reason string.  One of:
            ``"ok"``, ``"ok_evicted:<sample_id>"``, ``"non_finite"``
            (embedding contained NaN/Infinity -- INV-8),
            ``"duration_below_5s"``, ``"zero_norm"``, ``"wrong_dim"``,
            ``"model_mismatch"``, ``"duplicate"`` (same ``sample_id`` --
            i.e. same name/session/embedding -- already present; a no-op,
            not a rejection).
        sample_id: Hex ID of the admitted sample, or ``None`` on rejection.
        evicted_sample_id: Hex ID of the evicted sample when best-of-N
            eviction ran, otherwise ``None``.
    """

    ok: bool
    reason: str | None
    sample_id: str | None
    evicted_sample_id: str | None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _cosine_sim(a: np.ndarray, b: np.ndarray) -> float:
    """Return cosine similarity between two already-normalized vectors.

    Args:
        a: L2-normalized 1-D array.
        b: L2-normalized 1-D array.

    Returns:
        Dot product (cosine similarity in [-1, 1]).
    """
    return float(np.dot(a, b))


def _normalize(v: np.ndarray) -> np.ndarray | None:
    """L2-normalize *v*.  Returns ``None`` if the norm is zero or non-finite.

    Args:
        v: 1-D float array.

    Returns:
        Unit-norm array, or ``None`` for a zero-norm or non-finite (NaN/Infinity)
        vector -- treated the same as a zero-norm sample so a poisoned
        embedding is skipped rather than propagated into every cosine (INV-8).
    """
    norm = float(np.linalg.norm(v))
    if not np.isfinite(norm) or norm <= 0.0:
        return None
    return v / norm


def _make_sample_id(name: str, session: str, embedding: np.ndarray) -> str:
    """Generate a stable hex sample ID from (name, session, embedding bytes).

    Args:
        name: Speaker name.
        session: Session directory name.
        embedding: Raw embedding array (need not be normalized).

    Returns:
        40-character lowercase hex string (SHA-1).
    """
    h = hashlib.sha1(usedforsecurity=False)
    h.update(name.encode())
    h.update(b"\x00")
    h.update(session.encode())
    h.update(b"\x00")
    h.update(embedding.tobytes())
    return h.hexdigest()


@contextlib.contextmanager
def _library_lock(library_path: Path) -> Iterator[None]:
    """Hold an exclusive ``fcntl`` lock on ``<library_path>.lock``.

    Shared by :meth:`SpeakerLibrary.commit` and any caller (e.g. library
    rebuild) that must serialize a read-modify-write cycle against every
    other writer of *library_path*. All lockers MUST use this helper (or an
    equivalent that opens the SAME sibling ``.lock`` file) -- two callers
    locking different files provide no mutual exclusion at all.

    Args:
        library_path: Path to the JSON library file being guarded (e.g.
            ``known_speakers.json``). The lock file is a sibling named
            ``<library_path.name>.lock``.

    Yields:
        Nothing -- used purely for its ``with`` block scoping.
    """
    lock_path = library_path.parent / (library_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with open(lock_path, "a+") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# SpeakerLibrary
# ---------------------------------------------------------------------------


class SpeakerLibrary:
    """Persistent best-of-N voice fingerprint library.

    Backed by a single versioned JSON file at *path*.  All mutating operations
    (admit, evict, prune, set_thresholds) are in-memory until :meth:`save` is
    called.

    The library is "model-coupled": if the ``current_model`` passed to
    :meth:`load` differs from the ``embedding_model`` stored in the file,
    :meth:`model_matches` returns ``False`` and :meth:`match` returns an empty
    list with a warning rather than producing misleading scores.
    """

    def __init__(
        self,
        path: Path,
        embedding_model: str,
        t_high: float,
        t_low: float,
        speakers: dict[str, list[dict]],
        model_matches: bool,
    ) -> None:
        """Low-level constructor — use :meth:`load` instead.

        Args:
            path: Filesystem path of this library file.
            embedding_model: Model ID recorded in the file.
            t_high: High-confidence threshold.
            t_low: Low-confidence threshold.
            speakers: Raw speaker dict (name → list of sample dicts).
            model_matches: Whether *embedding_model* matches the current model.
        """
        self._path = path
        self._embedding_model = embedding_model
        self._t_high = t_high
        self._t_low = t_low
        self._speakers: dict[str, list[dict]] = speakers
        self._model_matches_flag = model_matches

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    @classmethod
    def load(
        cls,
        path: Path,
        current_model: str = EMBEDDING_MODEL_ID,
    ) -> SpeakerLibrary:
        """Load (or create) a library from *path*.

        If *path* does not exist, returns an empty library using defaults.
        Stray ``.tmp`` files next to *path* are silently ignored.

        Args:
            path: Path to ``known_speakers.json``.
            current_model: Embedding model ID in use now.  Compared to the
                stored ``embedding_model``; mismatch sets
                :meth:`model_matches` to ``False``.

        Returns:
            Populated :class:`SpeakerLibrary` instance.
        """
        if not path.exists():
            log.debug("SpeakerLibrary: no file at %s, starting empty", path)
            return cls(
                path=path,
                embedding_model=current_model,
                t_high=DEFAULT_T_HIGH,
                t_low=DEFAULT_T_LOW,
                speakers={},
                model_matches=True,
            )

        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            log.warning(
                "SpeakerLibrary: failed to read %s: %s — starting empty", path, exc
            )
            return cls(
                path=path,
                embedding_model=current_model,
                t_high=DEFAULT_T_HIGH,
                t_low=DEFAULT_T_LOW,
                speakers={},
                model_matches=True,
            )

        stored_model = data.get("embedding_model", current_model)
        matches = stored_model == current_model
        if not matches:
            log.warning(
                "SpeakerLibrary: stored embedding_model %r != current %r; "
                "match() will return [] until library is rebuilt",
                stored_model,
                current_model,
            )

        thresholds = data.get("thresholds", {})
        t_high = float(thresholds.get("T_high", DEFAULT_T_HIGH))
        t_low = float(thresholds.get("T_low", DEFAULT_T_LOW))
        if not (math.isfinite(t_high) and math.isfinite(t_low)):
            # INV-6/INV-8: a prior write somehow persisted a non-finite
            # threshold (e.g. NaN from a poisoned calibration run) -- heal to
            # defaults rather than silently disabling auto-suggest forever
            # (score >= NaN is always False).
            log.warning(
                "SpeakerLibrary: non-finite threshold(s) T_high=%r T_low=%r in"
                " %s -- healing to defaults (T_high=%.2f, T_low=%.2f)",
                t_high,
                t_low,
                path,
                DEFAULT_T_HIGH,
                DEFAULT_T_LOW,
            )
            t_high = DEFAULT_T_HIGH
            t_low = DEFAULT_T_LOW
        speakers = data.get("speakers", {})

        return cls(
            path=path,
            embedding_model=stored_model,
            t_high=t_high,
            t_low=t_low,
            speakers=speakers,
            model_matches=matches,
        )

    @classmethod
    def default_path(cls, recordings_dir: Path | None = None) -> Path:
        """Return the canonical library path for *recordings_dir*.

        Args:
            recordings_dir: Directory containing session recordings.
                Defaults to :data:`scarecrow.config.config.DEFAULT_RECORDINGS_DIR`.

        Returns:
            ``<recordings_dir>/known_speakers.json``.
        """
        base = (
            recordings_dir
            if recordings_dir is not None
            else config.DEFAULT_RECORDINGS_DIR
        )
        return base / "known_speakers.json"

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def save(self) -> None:
        """Atomically write the library to disk (temp-file + rename).

        Raises:
            OSError: If the parent directory is not writable.
            ValueError: If any numeric value in the library (thresholds or
                embedding components) is NaN/Infinity -- INV-8: the library
                never persists non-finite numeric values. This is a
                last-resort guard; ``set_thresholds``/``admit`` should have
                already rejected such input before it reached here.
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_suffix(".tmp")
        data: dict = {
            "version": SCHEMA_VERSION,
            "embedding_model": self._embedding_model,
            "thresholds": {"T_high": self._t_high, "T_low": self._t_low},
            "speakers": self._speakers,
        }
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, allow_nan=False)
            fh.flush()
            os.fsync(fh.fileno())
        # Restrict before the rename lands — voice-fingerprint data should
        # never be group/world-readable, and this is the one write site
        # every caller (admit/evict/prune/rebuild/calibrate) funnels through
        # via commit(), so it applies regardless of caller.
        os.chmod(tmp_path, 0o600)
        tmp_path.replace(self._path)
        log.debug(
            "SpeakerLibrary: saved %d speaker(s) to %s", len(self._speakers), self._path
        )

    def commit(self, operation: Callable[[SpeakerLibrary], T]) -> T:
        """Reload-mutate-save the on-disk library under an exclusive flock.

        Guards against the classic load-early/save-late race: a caller does
        ``lib = SpeakerLibrary.load(path)``, runs a long *interactive* review,
        then wants to mutate and persist. If two such callers overlap, the
        last ``save()`` clobbers whatever the other admitted, because each
        started from a copy loaded before the other's save.

        ``commit`` fixes this by taking the lock, discarding the caller's
        (possibly stale) in-memory copy, re-loading the CURRENT on-disk state
        into a fresh instance, applying *operation* to that fresh instance
        (a value-level ``admit``/``evict`` call, not a re-run of any
        interactive prompt), saving, and releasing. The lock is held only for
        reload -> mutate -> save -- a few milliseconds -- and must NEVER be
        held across a user-facing prompt; finish the interactive review
        *before* calling this method.

        After saving, ``self`` adopts the fresh instance's state so it is no
        longer stale relative to what was just written.

        Args:
            operation: Callable invoked with a freshly-loaded
                :class:`SpeakerLibrary` reflecting current on-disk state. May
                mutate it in place (e.g. call ``.admit(...)``) and return a
                result of any type.

        Returns:
            Whatever *operation* returned.

        Raises:
            OSError: Propagated from :meth:`save` if the parent directory is
                not writable. Left uncaught -- callers already handle it.
        """
        with _library_lock(self._path):
            fresh = SpeakerLibrary.load(self._path, current_model=EMBEDDING_MODEL_ID)
            result = operation(fresh)
            fresh.save()

        # Adopt the fresh (now-persisted) state so `self` isn't stale.
        self._speakers = fresh._speakers
        self._t_high = fresh._t_high
        self._t_low = fresh._t_low
        self._embedding_model = fresh._embedding_model
        self._model_matches_flag = fresh._model_matches_flag

        return result

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def embedding_model(self) -> str:
        """Embedding model ID recorded in this library."""
        return self._embedding_model

    @property
    def thresholds(self) -> tuple[float, float]:
        """Current ``(T_high, T_low)`` thresholds."""
        return (self._t_high, self._t_low)

    def model_matches(self) -> bool:
        """Return ``True`` if the stored model matches the current model.

        Returns:
            ``True`` when this library was loaded with a matching model ID.
        """
        return self._model_matches_flag

    # ------------------------------------------------------------------
    # Calibration
    # ------------------------------------------------------------------

    def set_thresholds(self, t_high: float, t_low: float) -> None:
        """Update confidence thresholds (e.g. after calibration).

        Does NOT call :meth:`save` -- caller must persist explicitly.

        Args:
            t_high: New high-confidence threshold (0-1).
            t_low: New low-confidence threshold (0-1).

        Raises:
            ValueError: If either threshold is not finite (NaN/Infinity) --
                INV-8: the library never persists non-finite numeric values.
        """
        if not (math.isfinite(t_high) and math.isfinite(t_low)):
            raise ValueError(
                "SpeakerLibrary.set_thresholds: non-finite threshold(s) "
                f"T_high={t_high!r} T_low={t_low!r} rejected (INV-8)"
            )
        self._t_high = t_high
        self._t_low = t_low
        log.debug(
            "SpeakerLibrary: thresholds updated T_high=%.3f T_low=%.3f", t_high, t_low
        )

    # ------------------------------------------------------------------
    # Matching
    # ------------------------------------------------------------------

    def match(self, embedding: np.ndarray) -> list[Match]:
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

    # ------------------------------------------------------------------
    # Eviction / pruning
    # ------------------------------------------------------------------

    def evict(self, name: str, sample_id: str) -> bool:
        """Remove a specific sample by ID.

        Args:
            name: Speaker name.
            sample_id: Hex sample ID to remove.

        Returns:
            ``True`` if the sample was found and removed, ``False`` otherwise.
        """
        samples = self._speakers.get(name)
        if not samples:
            return False
        before = len(samples)
        self._speakers[name] = [s for s in samples if s["sample_id"] != sample_id]
        if not self._speakers[name]:
            del self._speakers[name]
        return len(self._speakers.get(name, [])) < before

    def prune(self, name: str) -> int:
        """Remove all samples for *name*.

        Args:
            name: Speaker name to remove entirely.

        Returns:
            Number of samples that were removed.
        """
        samples = self._speakers.pop(name, [])
        count = len(samples)
        log.debug("SpeakerLibrary.prune: removed %d sample(s) for %r", count, name)
        return count

    # ------------------------------------------------------------------
    # Stats
    # ------------------------------------------------------------------

    def stats(self) -> dict:
        """Return a summary dict for the ``speakers list`` command.

        Returns:
            Dict with keys:
            - ``total_speakers`` (int)
            - ``total_samples`` (int)
            - ``samples_per_speaker`` (dict[str, int])
            - ``embedding_model`` (str)
            - ``thresholds`` (dict with ``T_high`` and ``T_low``)
        """
        samples_per_speaker = {
            name: len(samples) for name, samples in self._speakers.items()
        }
        return {
            "total_speakers": len(self._speakers),
            "total_samples": sum(samples_per_speaker.values()),
            "samples_per_speaker": samples_per_speaker,
            "embedding_model": self._embedding_model,
            "thresholds": {"T_high": self._t_high, "T_low": self._t_low},
        }

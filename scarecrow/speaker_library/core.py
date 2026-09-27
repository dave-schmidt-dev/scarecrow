"""SpeakerLibrary: construction, thresholds, and small housekeeping."""

from __future__ import annotations

import math
from collections.abc import Callable
from pathlib import Path

from .matching import MatchMixin
from .persistence import PersistenceMixin
from .primitives import (
    EMBEDDING_MODEL_ID,
    T,
    _library_lock,
    log,
)

# ---------------------------------------------------------------------------
# SpeakerLibrary
# ---------------------------------------------------------------------------


class SpeakerLibrary(PersistenceMixin, MatchMixin):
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

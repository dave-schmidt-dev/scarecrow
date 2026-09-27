"""SpeakerLibrary disk load/save/commit."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import TYPE_CHECKING

from scarecrow.config import config

from .primitives import (
    DEFAULT_T_HIGH,
    DEFAULT_T_LOW,
    EMBEDDING_MODEL_ID,
    SCHEMA_VERSION,
    log,
)

if TYPE_CHECKING:
    from .core import SpeakerLibrary


class PersistenceMixin:
    """SpeakerLibrary disk load/save/commit."""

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

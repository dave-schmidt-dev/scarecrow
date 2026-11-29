"""Constants, sample/match/admit records, and pure fingerprint-math helpers."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import logging
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

import numpy as np

log = logging.getLogger("scarecrow.speaker_library")

T = TypeVar("T")

# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------

#: Embedding model used by the pyannote 3.1 pipeline internals (V3).
EMBEDDING_MODEL_ID: str = "pyannote/wespeaker-voxceleb-resnet34-LM"

#: Expected embedding dimensionality for the above model.
EMBEDDING_DIM: int = 256

#: Maximum number of newly stored voice clips for one person.
MAX_SAMPLES_PER_PERSON: int = 10

#: Existing schema-1 files may contain up to this many historical samples.
#: Keep the storage bound separate from the lower admission limit so opening
#: or saving an older profile never erases its additional references.
MAX_STORED_SAMPLES_PER_PERSON: int = 64

#: Minimum speech duration for each newly stored voice reference.
MIN_REFERENCE_SECONDS: float = 10.0

#: Backwards-compatible name for the voice reference admission duration.
MIN_DURATION_S: float = MIN_REFERENCE_SECONDS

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
            ``"ok"``, ``"non_finite"``
            (embedding contained NaN/Infinity -- INV-8),
            ``"duration_below_10s"``, ``"invalid_duration"``,
            ``"zero_norm"``, ``"wrong_dim"``,
            ``"model_mismatch"``, ``"duplicate"`` (same ``sample_id`` --
            i.e. same name/session/embedding -- already present), or
            ``"capacity_full"`` (ten stored samples already exist).
        sample_id: Hex ID of the admitted sample, or ``None`` on rejection.
        evicted_sample_id: Retained for API compatibility; new admissions never
            evict an existing sample.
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


def _count_person_samples(
    member_refs: Iterable[tuple[str, str]],
    speakers: dict[str, list[dict]],
    voice_references: dict[str, dict],
) -> int:
    """Count stored samples for the explicitly linked source members."""
    count = 0
    seen: set[tuple[str, str]] = set()
    for source, member_id in member_refs:
        key = (source, member_id)
        if key in seen:
            continue
        seen.add(key)
        if source == "known_speakers":
            samples = speakers.get(member_id)
            if isinstance(samples, list):
                count += len(samples)
        elif source == "voice_references" and isinstance(
            voice_references.get(member_id), dict
        ):
            count += 1
    return count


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
    from scarecrow.voice_reference_lifecycle_storage import store_guard

    lock_path = library_path.parent / (library_path.name + ".lock")
    with store_guard(library_path.parent, create=True):  # noqa: SIM117
        with open(lock_path, "a+") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

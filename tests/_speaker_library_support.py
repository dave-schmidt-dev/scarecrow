"""Shared helpers and fixtures for the test_speaker_library_* test modules."""

from __future__ import annotations

import numpy as np

from scarecrow.speaker_library import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL_ID,
    AdmitResult,
    SampleMeta,
    SpeakerLibrary,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _rng(seed: int) -> np.random.Generator:
    return np.random.default_rng(seed=seed)


def _vec(seed: int, scale: float = 1.0) -> np.ndarray:
    """Return a random 256-dim float64 vector with norm ≈ scale."""
    v = _rng(seed).standard_normal(EMBEDDING_DIM).astype(np.float64)
    v = v / np.linalg.norm(v) * scale
    return v


def _meta(
    session: str = "session-001",
    date: str = "2026-06-10",
    duration_s: float = 12.0,
    similarity: float | None = None,
    model: str = EMBEDDING_MODEL_ID,
) -> SampleMeta:
    return SampleMeta(
        session=session,
        date=date,
        duration_s=duration_s,
        similarity_at_admission=similarity,
        embedding_model=model,
    )


def _admit_ok(
    library: SpeakerLibrary, name: str, seed: int, **meta_kwargs
) -> AdmitResult:
    v = _vec(seed)
    m = _meta(**meta_kwargs)
    result = library.admit(name, v, m)
    assert result.ok, f"Expected ok=True but got reason={result.reason!r}"
    return result

"""Sample admission limits and match-tier scoring."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import numpy as np

from scarecrow.speaker_library import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL_ID,
    MAX_SAMPLES_PER_PERSON,
    SpeakerLibrary,
)
from scarecrow.speaker_library.primitives import _make_sample_id
from tests._speaker_library_support import _admit_ok, _meta, _rng, _vec

# ---------------------------------------------------------------------------
# Admission limit and preservation of historical profiles
# ---------------------------------------------------------------------------


def test_ten_references_admit_and_eleventh_is_refused_without_loss(
    tmp_path: Path,
) -> None:
    path = tmp_path / "ks.json"
    lib = SpeakerLibrary.load(path)
    sample_ids = []
    for i in range(MAX_SAMPLES_PER_PERSON):
        result = lib.commit(
            lambda fresh, i=i: fresh.admit(
                "Recurring caller", _vec(9100 + i), _meta(session=f"call-{i}")
            )
        )
        assert result.ok and result.evicted_sample_id is None
        sample_ids.append(result.sample_id)

    refused = lib.commit(
        lambda fresh: fresh.admit(
            "Recurring caller", _vec(9200), _meta(session="eleventh-call")
        )
    )
    assert not refused.ok and refused.reason == "capacity_full"
    loaded = SpeakerLibrary.load(path)
    assert loaded.available
    assert [s["sample_id"] for s in loaded._speakers["Recurring caller"]] == sample_ids
    assert loaded.match(_vec(9100))[0].score > 0.999


def test_duplicate_at_capacity_is_still_reported_as_duplicate(tmp_path: Path) -> None:
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    vectors = [_vec(100 + i) for i in range(MAX_SAMPLES_PER_PERSON)]
    for i, vector in enumerate(vectors):
        assert lib.admit("Irene", vector, _meta(session=f"s{i}")).ok
    duplicate = lib.admit("Irene", vectors[0], _meta(session="s0"))
    assert duplicate.reason == "duplicate"
    assert len(lib._speakers["Irene"]) == MAX_SAMPLES_PER_PERSON


def test_above_cap_historical_profile_loads_and_survives_new_admission(
    tmp_path: Path,
) -> None:
    path = tmp_path / "ks.json"
    lib = SpeakerLibrary.load(path)
    historical_samples = []
    for i in range(13):
        vector = _vec(9300 + i)
        metadata = _meta(session=f"old-{i}")
        historical_samples.append(
            {
                "sample_id": _make_sample_id("Historical", metadata.session, vector),
                "embedding": vector.tolist(),
                "meta": asdict(metadata),
            }
        )
    # Seed a formerly valid 13-sample profile without using the new admission API.
    lib._speakers["Historical"] = historical_samples
    lib.save()

    reloaded = SpeakerLibrary.load(path)
    assert reloaded.available
    before = list(reloaded._speakers["Historical"])
    result = reloaded.admit("Historical", _vec(9400), _meta(session="new"))
    assert result.reason == "capacity_full"
    assert reloaded._speakers["Historical"] == before
    reloaded.save()
    preserved = SpeakerLibrary.load(path)
    assert preserved.available
    assert preserved._speakers["Historical"] == before


# ---------------------------------------------------------------------------
# 5. Match tiers
# ---------------------------------------------------------------------------


def test_match_tier_high(tmp_path: Path) -> None:
    """Query very close to person A → tier 'high'."""
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    v = _vec(500)
    _admit_ok(lib, "Nina", 500)  # Same base vector (seed 500 → same v)

    matches = lib.match(v)
    assert matches, "Expected at least one match"
    top = matches[0]
    assert top.name == "Nina"
    assert top.tier == "high"
    assert top.score >= 0.70


def test_match_tier_low(tmp_path: Path) -> None:
    """Query in gray zone → tier 'low'."""
    rng = _rng(600)
    base = rng.standard_normal(EMBEDDING_DIM).astype(np.float64)
    base /= np.linalg.norm(base)

    # Construct a query that has cosine ≈ 0.62 to base
    # Use Gram-Schmidt to build an orthogonal component
    perp = rng.standard_normal(EMBEDDING_DIM).astype(np.float64)
    perp -= np.dot(perp, base) * base
    perp /= np.linalg.norm(perp)

    target_cos = 0.62  # between T_low=0.55 and T_high=0.70
    query = target_cos * base + np.sqrt(1 - target_cos**2) * perp

    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    # Admit base as "Omar"
    lib.admit("Omar", base * 0.7, _meta())  # scale ≈ 0.7 (V4-like)
    matches = lib.match(query * 0.7)
    assert matches
    omar = next((m for m in matches if m.name == "Omar"), None)
    assert omar is not None
    assert omar.tier == "low", (
        f"Expected 'low', got {omar.tier!r} (score={omar.score:.3f})"
    )


def test_match_tier_none(tmp_path: Path) -> None:
    """Query far from stored sample -> tier 'none'; caller can still inspect result."""
    rng = _rng(700)
    base = rng.standard_normal(EMBEDDING_DIM).astype(np.float64)
    base /= np.linalg.norm(base)

    # Very different direction — orthogonal
    perp = rng.standard_normal(EMBEDDING_DIM).astype(np.float64)
    perp -= np.dot(perp, base) * base
    perp /= np.linalg.norm(perp)

    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    lib.admit("Pat", base * 0.7, _meta())

    matches = lib.match(perp * 0.7)
    assert matches
    pat = next((m for m in matches if m.name == "Pat"), None)
    assert pat is not None
    assert pat.tier == "none"
    assert pat.score < 0.55


def test_match_person_score_is_max_over_samples(tmp_path: Path) -> None:
    """Person score = MAX cosine over samples, not mean."""
    rng = _rng(800)
    high_v = rng.standard_normal(EMBEDDING_DIM).astype(np.float64)
    high_v /= np.linalg.norm(high_v)

    low_v = rng.standard_normal(EMBEDDING_DIM).astype(np.float64)
    low_v -= np.dot(low_v, high_v) * high_v
    low_v /= np.linalg.norm(low_v)  # orthogonal to high_v

    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    lib.admit("Quinn", high_v * 0.7, _meta(session="s1"))
    lib.admit("Quinn", low_v * 0.7, _meta(session="s2"))

    # Query almost identical to high_v
    query = high_v * 0.7
    matches = lib.match(query)
    assert matches
    quinn = next(m for m in matches if m.name == "Quinn")
    # Score should be close to 1.0 (driven by the high-similarity sample)
    assert quinn.score > 0.95, f"Expected max score close to 1.0, got {quinn.score:.3f}"
    assert quinn.tier == "high"


def test_match_results_sorted_descending(tmp_path: Path) -> None:
    """match() returns results sorted by score descending."""
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    base = _vec(900)
    lib.admit("Rosa", base * 0.7, _meta(session="s1"))

    # Different speaker with unrelated vector
    lib.admit("Sam", _vec(901) * 0.7, _meta(session="s1"))

    matches = lib.match(base * 0.7)
    scores = [m.score for m in matches]
    assert scores == sorted(scores, reverse=True)


# ---------------------------------------------------------------------------
# 6. Zero-norm match guard (V5)
# ---------------------------------------------------------------------------


def test_match_skips_zero_norm_stored_sample(tmp_path: Path) -> None:
    """Manually polluted zero-norm sample in library: match() skips it — no crash."""
    lib_path = tmp_path / "ks.json"
    lib = SpeakerLibrary.load(lib_path)

    # Admit a legitimate sample
    good_v = _vec(1000)
    lib.admit("Tara", good_v * 0.7, _meta())

    # Pollute the file: inject a zero-norm sample
    lib.save()
    data = json.loads(lib_path.read_text())
    data["speakers"]["Tara"].append(
        {
            "sample_id": "deadbeef" * 5,
            "embedding": [0.0] * EMBEDDING_DIM,
            "meta": {
                "session": "corrupt",
                "date": "2026-01-01",
                "duration_s": 10.0,
                "similarity_at_admission": None,
                "embedding_model": EMBEDDING_MODEL_ID,
            },
        }
    )
    lib_path.write_text(json.dumps(data))

    # Reload and match — must not crash, good sample still scores
    lib2 = SpeakerLibrary.load(lib_path)
    matches = lib2.match(good_v * 0.7)
    assert any(m.name == "Tara" for m in matches)
    tara = next(m for m in matches if m.name == "Tara")
    assert tara.score > 0.99  # driven by the good sample


def test_match_zero_norm_query_returns_empty(tmp_path: Path) -> None:
    """Zero-norm query embedding → match() returns []."""
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    lib.admit("Uma", _vec(1001) * 0.7, _meta())

    zero = np.zeros(EMBEDDING_DIM, dtype=np.float64)
    matches = lib.match(zero)
    assert matches == []

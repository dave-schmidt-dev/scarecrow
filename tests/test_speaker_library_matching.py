"""Sample eviction policy and match-tier scoring."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from scarecrow.speaker_library import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL_ID,
    MAX_SAMPLES_PER_PERSON,
    AdmitResult,
    SpeakerLibrary,
)
from tests._speaker_library_support import _admit_ok, _meta, _rng, _vec

# ---------------------------------------------------------------------------
# 4. Best-of-N eviction (D8)
# ---------------------------------------------------------------------------


def test_more_than_five_references_survive_commit_reload(tmp_path: Path) -> None:
    """A new call must not discard earlier references at the old five limit."""
    path = tmp_path / "ks.json"
    lib = SpeakerLibrary.load(path)
    samples = []
    for i in range(12):
        vector = _vec(9100 + i)
        result = lib.commit(
            lambda fresh, i=i, vector=vector: fresh.admit(
                "Recurring caller", vector, _meta(session=f"call-{i}")
            )
        )
        assert result.ok and result.evicted_sample_id is None
        samples.append(result.sample_id)
    loaded = SpeakerLibrary.load(path)
    assert loaded.available
    assert [s["sample_id"] for s in loaded._speakers["Recurring caller"]] == samples
    assert loaded.match(_vec(9100))[0].score > 0.999


def test_eviction_length_stays_at_n(tmp_path: Path) -> None:
    """Admitting N+1 samples keeps length at N."""
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    for i in range(MAX_SAMPLES_PER_PERSON + 1):
        r = lib.admit("Irene", _vec(100 + i), _meta(session=f"s{i}"))
        assert r.ok
    assert lib.stats()["samples_per_speaker"]["Irene"] == MAX_SAMPLES_PER_PERSON


def test_eviction_never_evicts_just_admitted(tmp_path: Path) -> None:
    """The most recently admitted sample must never be the one evicted."""
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    admitted_ids: list[str] = []
    for i in range(MAX_SAMPLES_PER_PERSON + 1):
        r = lib.admit("Jack", _vec(200 + i), _meta(session=f"s{i}"))
        assert r.ok
        admitted_ids.append(r.sample_id)

    last_admitted_id = admitted_ids[-1]
    remaining_ids = {s["sample_id"] for s in lib._speakers["Jack"]}
    assert last_admitted_id in remaining_ids, (
        "Last admitted sample must survive eviction"
    )


def test_eviction_removes_most_redundant(tmp_path: Path) -> None:
    """Evict the sample with the highest mean cosine to others (most redundant).

    Fill all but one slot with near-identical clones plus one unique outlier.
    Admit another clone to trigger eviction. One of the earlier clones must be
    evicted (the outlier is least redundant and must survive).
    """
    rng = _rng(42)
    base = rng.standard_normal(EMBEDDING_DIM).astype(np.float64)
    base /= np.linalg.norm(base)

    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    clone_ids: list[str] = []

    # Fill all but one slot with near-identical vectors.
    for i in range(MAX_SAMPLES_PER_PERSON - 1):
        noise = rng.standard_normal(EMBEDDING_DIM).astype(np.float64) * 0.01
        v = base + noise
        r = lib.admit("Kim", v, _meta(session=f"clone-{i}"))
        assert r.ok
        clone_ids.append(r.sample_id)

    # 1 unique outlier (orthogonalish direction)
    outlier_direction = rng.standard_normal(EMBEDDING_DIM).astype(np.float64)
    # Make it orthogonal to base
    outlier_direction -= np.dot(outlier_direction, base) * base
    outlier_direction /= np.linalg.norm(outlier_direction)
    r_outlier = lib.admit("Kim", outlier_direction * 0.7, _meta(session="outlier"))
    assert r_outlier.ok
    outlier_id = r_outlier.sample_id

    # Trigger eviction after filling capacity.
    extra_noise = rng.standard_normal(EMBEDDING_DIM).astype(np.float64) * 0.01
    v_new = base + extra_noise
    r_trigger = lib.admit("Kim", v_new, _meta(session="trigger"))
    assert r_trigger.ok
    assert r_trigger.evicted_sample_id is not None

    evicted_id = r_trigger.evicted_sample_id
    remaining_ids = {s["sample_id"] for s in lib._speakers["Kim"]}

    # The outlier must survive (least redundant)
    assert outlier_id in remaining_ids, "Outlier (least redundant) must not be evicted"
    # One of the clones was evicted
    assert evicted_id in clone_ids, "A clone (most redundant) must have been evicted"


def test_eviction_tiebreaker_smaller_sample_id(tmp_path: Path) -> None:
    """Tiebreaker: when mean-similarity ties, evict the lex-smallest sample_id.

    Fill capacity with identical clone vectors. Every candidate has the same
    mean-to-others score. Admitting another different vector triggers
    eviction among the clones; tiebreaker must pick the clone with the
    lexicographically smallest sample_id.
    """
    lib = SpeakerLibrary.load(tmp_path / "ks.json")

    # Admit MAX_SAMPLES_PER_PERSON identical clone vectors — fills to capacity.
    # Different session names → different sample_ids despite identical embeddings.
    base_v = _vec(300)
    sessions = [f"clone-{i}" for i in range(MAX_SAMPLES_PER_PERSON)]
    clone_ids: list[str] = []
    for sess in sessions:
        r = lib.admit("Leo", base_v.copy(), _meta(session=sess))
        assert r.ok, f"Expected ok for clone {sess}"
        assert r.evicted_sample_id is None, (
            "No eviction expected while filling to capacity"
        )
        clone_ids.append(r.sample_id)

    assert lib.stats()["samples_per_speaker"]["Leo"] == MAX_SAMPLES_PER_PERSON

    # Admit another distinct vector, triggering eviction among the clones.
    r6 = lib.admit("Leo", _vec(301), _meta(session="sf"))
    assert r6.ok
    evicted = r6.evicted_sample_id

    # The just-admitted (r6.sample_id) must not be evicted
    assert evicted != r6.sample_id

    # All clones have identical mean-to-others scores; tiebreaker must evict the
    # lexicographically smallest sample_id among them.
    smallest_clone_id = sorted(clone_ids)[0]
    assert evicted == smallest_clone_id, (
        f"Expected lexicographically smallest clone id to be evicted; "
        f"got {evicted!r}, smallest was {smallest_clone_id!r}"
    )


def test_eviction_result_sample_id_reported(tmp_path: Path) -> None:
    """AdmitResult.evicted_sample_id is set on the triggering admit."""
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    results: list[AdmitResult] = []
    for i in range(MAX_SAMPLES_PER_PERSON + 1):
        r = lib.admit("Mia", _vec(400 + i), _meta(session=f"s{i}"))
        assert r.ok
        results.append(r)

    # All but the last should have no eviction
    for r in results[:-1]:
        assert r.evicted_sample_id is None

    # The last triggers eviction
    assert results[-1].evicted_sample_id is not None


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

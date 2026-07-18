"""Tests for scarecrow.speaker_library — pure-logic speaker fingerprint store.

All synthetic embeddings use np.random.default_rng(seed=N) for determinism.
No pyannote or torch imports.
"""

from __future__ import annotations

import json
import logging
import math
import stat
from pathlib import Path

import numpy as np
import pytest

from scarecrow.speaker_library import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL_ID,
    MAX_SAMPLES_PER_PERSON,
    MIN_DURATION_S,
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


# ---------------------------------------------------------------------------
# 1. Round-trip persistence
# ---------------------------------------------------------------------------


def test_round_trip_persistence(tmp_path: Path) -> None:
    """Load empty library, admit, save, reload — sample survives; schema correct."""
    lib_path = tmp_path / "known_speakers.json"

    lib = SpeakerLibrary.load(lib_path)
    assert lib.embedding_model == EMBEDDING_MODEL_ID
    assert lib.thresholds == (0.70, 0.55)

    v = _vec(1)
    result = lib.admit("Alice", v, _meta())
    assert result.ok
    assert result.sample_id is not None

    lib.save()

    # Check schema on disk
    raw = json.loads(lib_path.read_text())
    assert raw["version"] == 1
    assert raw["embedding_model"] == EMBEDDING_MODEL_ID
    assert "thresholds" in raw
    assert raw["thresholds"]["T_high"] == 0.70
    assert raw["thresholds"]["T_low"] == 0.55
    assert "Alice" in raw["speakers"]

    # Reload and confirm match
    lib2 = SpeakerLibrary.load(lib_path)
    assert lib2.embedding_model == EMBEDDING_MODEL_ID
    assert lib2.thresholds == (0.70, 0.55)
    assert lib2.model_matches()

    matches = lib2.match(v)
    assert any(m.name == "Alice" for m in matches)
    alice_match = next(m for m in matches if m.name == "Alice")
    assert alice_match.score > 0.99  # same vector → cosine ≈ 1.0


# ---------------------------------------------------------------------------
# 2. Atomic-write crash safety
# ---------------------------------------------------------------------------


def test_stray_tmp_file_ignored_on_load(tmp_path: Path) -> None:
    """Stray .tmp file next to the library does not corrupt load."""
    lib_path = tmp_path / "known_speakers.json"
    tmp_sibling = lib_path.with_suffix(".tmp")

    # Write a library first
    lib = SpeakerLibrary.load(lib_path)
    _admit_ok(lib, "Bob", 2)
    lib.save()

    # Leave a stray .tmp file with garbage content
    tmp_sibling.write_text('{"broken": true}')

    # Load should read the real file, not the .tmp
    lib2 = SpeakerLibrary.load(lib_path)
    assert lib2.match(_vec(2))  # Bob's sample still there

    # The .tmp sibling is still on disk (we don't remove it on load — that's fine)
    # but load did not confuse it with the library
    assert lib_path.exists()


def test_save_replaces_tmp(tmp_path: Path) -> None:
    """save() performs temp+rename; no .tmp file left after successful save."""
    lib_path = tmp_path / "known_speakers.json"
    lib = SpeakerLibrary.load(lib_path)
    _admit_ok(lib, "Carol", 3)
    lib.save()

    tmp_path_file = lib_path.with_suffix(".tmp")
    assert not tmp_path_file.exists(), ".tmp should be gone after save()"
    assert lib_path.exists()


def test_save_sets_library_file_permissions_0o600(tmp_path: Path) -> None:
    """save() must leave the library file readable/writable by owner only.

    Voice-fingerprint data is sensitive; the .tmp file is chmod'd 0o600
    before the atomic rename so the final file never has a wider mode.
    """
    lib_path = tmp_path / "known_speakers.json"
    lib = SpeakerLibrary.load(lib_path)
    _admit_ok(lib, "Erin", 4)
    lib.save()

    mode = stat.S_IMODE(lib_path.stat().st_mode)
    assert mode == 0o600


# ---------------------------------------------------------------------------
# 3. Admission gates
# ---------------------------------------------------------------------------


def test_admit_gate_duration_below_minimum(tmp_path: Path) -> None:
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    v = _vec(10)
    result = lib.admit("Dan", v, _meta(duration_s=MIN_DURATION_S - 0.01))
    assert not result.ok
    assert result.reason == "duration_below_5s"
    assert result.sample_id is None


def test_admit_gate_duration_exactly_minimum_accepted(tmp_path: Path) -> None:
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    v = _vec(11)
    result = lib.admit("Dan", v, _meta(duration_s=MIN_DURATION_S))
    assert result.ok


def test_admit_gate_zero_norm(tmp_path: Path) -> None:
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    zero = np.zeros(EMBEDDING_DIM, dtype=np.float64)
    result = lib.admit("Eve", zero, _meta())
    assert not result.ok
    assert result.reason == "zero_norm"


def test_admit_gate_wrong_dim(tmp_path: Path) -> None:
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    v = _rng(12).standard_normal(128).astype(np.float64)
    result = lib.admit("Frank", v, _meta())
    assert not result.ok
    assert result.reason == "wrong_dim"


def test_admit_rejects_2d_array(tmp_path: Path) -> None:
    """2-D array of shape (256, 256) must be rejected even though len() == 256."""
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    v2d = np.ones((EMBEDDING_DIM, EMBEDDING_DIM), dtype=np.float64)
    result = lib.admit("Frank", v2d, _meta())
    assert result.ok is False
    assert result.reason == "wrong_dim"


def test_admit_gate_model_mismatch_in_meta(tmp_path: Path) -> None:
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    v = _vec(13)
    result = lib.admit("Grace", v, _meta(model="other-model/v1"))
    assert not result.ok
    assert result.reason == "model_mismatch"


def test_admit_happy_path(tmp_path: Path) -> None:
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    v = _vec(14)
    result = lib.admit("Henry", v, _meta())
    assert result.ok
    assert result.reason == "ok"
    assert result.sample_id is not None
    assert result.evicted_sample_id is None
    # Verify sample stored
    s = lib.stats()
    assert s["samples_per_speaker"]["Henry"] == 1


# ---------------------------------------------------------------------------
# 4. Best-of-N eviction (D8)
# ---------------------------------------------------------------------------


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

    Setup: 4 near-identical clones (high mutual similarity) + 1 unique outlier.
    Admit clone #5 to trigger eviction.  One of the first 4 clones must be
    evicted (the outlier is least redundant and must survive).
    """
    rng = _rng(42)
    base = rng.standard_normal(EMBEDDING_DIM).astype(np.float64)
    base /= np.linalg.norm(base)

    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    clone_ids: list[str] = []

    # 4 near-identical vectors (tiny perturbation)
    for i in range(4):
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

    # Trigger eviction: admit clone #5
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

    Setup: admit 5 identical clone vectors (fills to MAX_SAMPLES_PER_PERSON=5).
    All 5 have identical pairwise cosine similarity, so every candidate has the
    same mean-to-others score.  Admitting a 6th (different) vector triggers
    eviction among the 5 clones; tiebreaker must pick the clone with the
    lexicographically smallest sample_id.
    """
    lib = SpeakerLibrary.load(tmp_path / "ks.json")

    # Admit MAX_SAMPLES_PER_PERSON identical clone vectors — fills to capacity.
    # Different session names → different sample_ids despite identical embeddings.
    base_v = _vec(300)
    sessions = ["sa", "sb", "sc", "sd", "se"]
    clone_ids: list[str] = []
    for sess in sessions:
        r = lib.admit("Leo", base_v.copy(), _meta(session=sess))
        assert r.ok, f"Expected ok for clone {sess}"
        assert r.evicted_sample_id is None, (
            "No eviction expected while filling to capacity"
        )
        clone_ids.append(r.sample_id)

    assert lib.stats()["samples_per_speaker"]["Leo"] == MAX_SAMPLES_PER_PERSON

    # Admit a 6th distinct vector → triggers eviction among the 5 clones.
    r6 = lib.admit("Leo", _vec(301), _meta(session="sf"))
    assert r6.ok
    evicted = r6.evicted_sample_id

    # The just-admitted (r6.sample_id) must not be evicted
    assert evicted != r6.sample_id

    # All 5 clones have identical mean-to-others scores; tiebreaker must evict the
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


# ---------------------------------------------------------------------------
# 7. Model mismatch
# ---------------------------------------------------------------------------


def test_model_mismatch_flag(tmp_path: Path) -> None:
    """load() with different current_model sets model_matches() = False."""
    lib_path = tmp_path / "ks.json"
    lib = SpeakerLibrary.load(lib_path)
    _admit_ok(lib, "Vera", 1100)
    lib.save()

    lib2 = SpeakerLibrary.load(lib_path, current_model="other-model/v99")
    assert not lib2.model_matches()


def test_model_mismatch_match_returns_empty(tmp_path: Path) -> None:
    """model_matches=False → match() returns []."""
    lib_path = tmp_path / "ks.json"
    lib = SpeakerLibrary.load(lib_path)
    v = _vec(1101)
    _admit_ok(lib, "Will", 1101)
    lib.save()

    lib2 = SpeakerLibrary.load(lib_path, current_model="other-model/v99")
    matches = lib2.match(v)
    assert matches == []


def test_model_mismatch_admit_rejected(tmp_path: Path) -> None:
    """admit() rejects when meta.embedding_model != library's stored model."""
    lib_path = tmp_path / "ks.json"
    lib = SpeakerLibrary.load(lib_path)
    lib.save()

    # Library stored model = EMBEDDING_MODEL_ID.  Loading with a different
    # current_model does not change the stored model field; the admit gate
    # compares meta.embedding_model to self._embedding_model (stored value).
    lib2 = SpeakerLibrary.load(lib_path, current_model="other-model/v99")
    v = _vec(1102)
    # Passing "other-model/v99" in meta -> mismatch against stored EMBEDDING_MODEL_ID
    result = lib2.admit("Xena", v, _meta(model="other-model/v99"))
    assert not result.ok
    assert result.reason == "model_mismatch"


# ---------------------------------------------------------------------------
# 8. prune(name)
# ---------------------------------------------------------------------------


def test_prune_removes_all_samples(tmp_path: Path) -> None:
    """prune() deletes all samples for a name and returns the count."""
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    _admit_ok(lib, "Yara", 1200, session="s1")
    _admit_ok(lib, "Yara", 1201, session="s2")
    _admit_ok(lib, "Zoe", 1202)

    count = lib.prune("Yara")
    assert count == 2
    s = lib.stats()
    assert "Yara" not in s["samples_per_speaker"]
    assert "Zoe" in s["samples_per_speaker"]


def test_prune_missing_name_returns_zero(tmp_path: Path) -> None:
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    count = lib.prune("Nobody")
    assert count == 0


# ---------------------------------------------------------------------------
# 9. evict(name, sample_id)
# ---------------------------------------------------------------------------


def test_evict_specific_sample(tmp_path: Path) -> None:
    """evict() removes exactly the specified sample; returns True."""
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    r1 = _admit_ok(lib, "Alice", 1300, session="s1")
    r2 = _admit_ok(lib, "Alice", 1301, session="s2")

    removed = lib.evict("Alice", r1.sample_id)
    assert removed is True
    remaining = {s["sample_id"] for s in lib._speakers["Alice"]}
    assert r1.sample_id not in remaining
    assert r2.sample_id in remaining


def test_evict_missing_sample_returns_false(tmp_path: Path) -> None:
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    _admit_ok(lib, "Bob", 1400)
    assert lib.evict("Bob", "nonexistent") is False


def test_evict_missing_name_returns_false(tmp_path: Path) -> None:
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    assert lib.evict("Nobody", "abc") is False


# ---------------------------------------------------------------------------
# 10. stats()
# ---------------------------------------------------------------------------


def test_stats_structure(tmp_path: Path) -> None:
    """stats() returns expected keys and values."""
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    _admit_ok(lib, "Carol", 1500, session="s1")
    _admit_ok(lib, "Carol", 1501, session="s2")
    _admit_ok(lib, "Dave", 1502)

    s = lib.stats()
    assert s["total_speakers"] == 2
    assert s["total_samples"] == 3
    assert s["samples_per_speaker"] == {"Carol": 2, "Dave": 1}
    assert s["embedding_model"] == EMBEDDING_MODEL_ID
    assert s["thresholds"] == {"T_high": 0.70, "T_low": 0.55}


def test_stats_empty_library(tmp_path: Path) -> None:
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    s = lib.stats()
    assert s["total_speakers"] == 0
    assert s["total_samples"] == 0


def test_set_thresholds_reflected_in_stats(tmp_path: Path) -> None:
    """set_thresholds() updates thresholds; save+reload preserves them."""
    lib_path = tmp_path / "ks.json"
    lib = SpeakerLibrary.load(lib_path)
    lib.set_thresholds(0.80, 0.60)
    assert lib.thresholds == (0.80, 0.60)

    lib.save()
    lib2 = SpeakerLibrary.load(lib_path)
    assert lib2.thresholds == (0.80, 0.60)
    assert lib2.stats()["thresholds"] == {"T_high": 0.80, "T_low": 0.60}


# ---------------------------------------------------------------------------
# 11. default_path()
# ---------------------------------------------------------------------------


def test_default_path_uses_recordings_dir(tmp_path: Path) -> None:
    """default_path() returns <recordings_dir>/known_speakers.json."""
    p = SpeakerLibrary.default_path(tmp_path)
    assert p == tmp_path / "known_speakers.json"


def test_default_path_without_arg() -> None:
    """default_path() without argument uses config.DEFAULT_RECORDINGS_DIR."""
    from scarecrow.config import config as cfg

    p = SpeakerLibrary.default_path()
    assert p == cfg.DEFAULT_RECORDINGS_DIR / "known_speakers.json"


# ---------------------------------------------------------------------------
# 12. INV-8 — numeric-store integrity (Bug 2 regression: T7 write-boundary
#     gate + T10 oracles 3 & 4)
# ---------------------------------------------------------------------------


def test_save_rejects_non_finite(tmp_path: Path) -> None:
    """save() raises ValueError if a non-finite threshold reaches the JSON
    write boundary.

    This is the INV-8 last-resort guard (``allow_nan=False``): even if a
    non-finite value somehow bypassed ``set_thresholds``/``admit``, the
    library must refuse to persist it rather than writing a NaN/Infinity
    into known_speakers.json.
    """
    lib_path = tmp_path / "ks.json"
    # Cover BOTH threshold components and BOTH non-finite kinds -- INV-8 names
    # NaN *and* Infinity -- each must be refused at the JSON write boundary.
    for attr in ("_t_high", "_t_low"):
        for bad in (float("nan"), float("inf"), float("-inf")):
            lib = SpeakerLibrary.load(lib_path)
            # Force a non-finite threshold directly onto the instance --
            # bypassing set_thresholds() -- to exercise save()'s own guard.
            setattr(lib, attr, bad)
            with pytest.raises(ValueError):
                lib.save()
            # Nothing was written -- no partial/poisoned file left behind.
            assert not lib_path.exists()

    # Atomic-write safety: a failed save() must NOT truncate an EXISTING valid
    # file -- the write goes to a .tmp and only renames into place on success.
    good = SpeakerLibrary.load(lib_path)
    good.set_thresholds(0.72, 0.58)
    good.save()
    assert lib_path.exists()
    before = lib_path.read_text()
    good._t_high = float("nan")
    with pytest.raises(ValueError):
        good.save()
    assert lib_path.read_text() == before, (
        "an existing valid library must survive a failed save()"
    )


def test_set_thresholds_rejects_non_finite_t_high(tmp_path: Path) -> None:
    """set_thresholds() raises ValueError for a NaN T_high (INV-8)."""
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    with pytest.raises(ValueError):
        lib.set_thresholds(float("nan"), 0.55)
    # Rejected input must not have been applied.
    assert lib.thresholds == (0.70, 0.55)


def test_set_thresholds_rejects_non_finite_t_low(tmp_path: Path) -> None:
    """set_thresholds() raises ValueError for a non-finite T_low (INV-8)."""
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    with pytest.raises(ValueError):
        lib.set_thresholds(0.70, float("inf"))
    assert lib.thresholds == (0.70, 0.55)


def test_admit_rejects_non_finite_embedding(tmp_path: Path) -> None:
    """admit() rejects a non-finite embedding with reason="non_finite".

    The finiteness gate must run FIRST -- before duration/dim/zero-norm --
    since a NaN embedding's norm is itself NaN and ``NaN <= 0.0`` is False,
    so it would otherwise slip past the zero-norm gate undetected. It rejects
    gracefully (``ok=False``) rather than raising, so a poisoned sidecar
    cannot abort a batch admission run; the never-persist guarantee is
    enforced separately by ``save(allow_nan=False)``. Covers NaN and both
    infinities. Uses otherwise-valid meta so the call reaches the gate.
    """
    lib = SpeakerLibrary.load(tmp_path / "ks.json")

    for bad in (float("nan"), float("inf"), float("-inf")):
        v = _vec(2000)
        v[0] = bad
        result = lib.admit("Uma", v, _meta())
        assert result.ok is False
        assert result.reason == "non_finite"

    # Rejected -- no sample stored.
    assert lib.stats()["total_samples"] == 0


def test_load_heals_non_finite_thresholds_to_defaults(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """load() heals NaN thresholds on disk to (0.70, 0.55) and logs a warning.

    Regression for Bug 2 (INV-8): a prior write that somehow persisted NaN
    thresholds must not permanently disable auto-suggest -- ``score >=
    NaN`` is always False, so an un-healed NaN threshold would silently
    make every match() tier "none" forever.
    """
    lib_path = tmp_path / "ks.json"
    poisoned = {
        "version": 1,
        "embedding_model": EMBEDDING_MODEL_ID,
        "thresholds": {"T_high": float("nan"), "T_low": float("nan")},
        "speakers": {},
    }
    with open(lib_path, "w", encoding="utf-8") as fh:
        json.dump(poisoned, fh)  # default allow_nan=True -> literal NaN tokens

    raw_text = lib_path.read_text()
    assert "NaN" in raw_text, (
        "fixture must contain a bare NaN token to be a real regression oracle"
    )

    with caplog.at_level(logging.WARNING, logger="scarecrow.speaker_library"):
        lib = SpeakerLibrary.load(lib_path)

    assert lib.thresholds == (0.70, 0.55)
    assert all(math.isfinite(t) for t in lib.thresholds)
    assert any("non-finite" in r.message.lower() for r in caplog.records)


def test_match_tier_high_with_valid_thresholds(tmp_path: Path) -> None:
    """Sanity oracle: with valid (default) thresholds and a stored sample,
    a query scoring >= T_high (0.70) still yields tier 'high'.

    Guards against the INV-8 finiteness gates regressing the ordinary
    well-formed-data match() path.
    """
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    assert lib.thresholds == (0.70, 0.55)
    v = _vec(2100)
    _admit_ok(lib, "Vic", 2100)

    matches = lib.match(v)
    assert matches, "Expected at least one match"
    top = matches[0]
    assert top.name == "Vic"
    assert top.score >= 0.70
    assert top.tier == "high"

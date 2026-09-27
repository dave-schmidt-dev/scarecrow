"""Non-finite value rejection and healing: save, set_thresholds, admit, and load."""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path

import pytest

from scarecrow.speaker_library import (
    EMBEDDING_MODEL_ID,
    SpeakerLibrary,
)
from tests._speaker_library_support import _admit_ok, _meta, _vec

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

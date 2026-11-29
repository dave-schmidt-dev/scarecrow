"""
Round-trip save/load persistence, tmp-file replace, file permissions, and the admit
gates (duration/norm/dim/model).
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import numpy as np
import pytest

from scarecrow.speaker_library import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL_ID,
    MIN_DURATION_S,
    SpeakerLibrary,
)
from tests._speaker_library_support import _admit_ok, _meta, _rng, _vec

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

    assert not list(tmp_path.glob("*.tmp")), ".tmp should be gone after save()"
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
    assert result.reason == "duration_below_10s"
    assert result.sample_id is None


def test_admit_gate_duration_exactly_minimum_accepted(tmp_path: Path) -> None:
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    v = _vec(11)
    result = lib.admit("Dan", v, _meta(duration_s=MIN_DURATION_S))
    assert result.ok


@pytest.mark.parametrize("duration", [float("nan"), float("inf"), -float("inf")])
def test_admit_gate_rejects_non_finite_duration(
    tmp_path: Path, duration: float
) -> None:
    lib = SpeakerLibrary.load(tmp_path / "ks.json")
    result = lib.admit("Dan", _vec(12), _meta(duration_s=duration))
    assert not result.ok
    assert result.reason == "invalid_duration"
    assert not lib._speakers.get("Dan")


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

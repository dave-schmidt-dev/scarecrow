"""Model-mismatch flag/gating, prune/evict-by-name, stats, and default library path."""

from __future__ import annotations

from pathlib import Path

from scarecrow.speaker_library import (
    EMBEDDING_MODEL_ID,
    SpeakerLibrary,
)
from tests._speaker_library_support import _admit_ok, _meta, _vec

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

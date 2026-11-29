"""
SpeakerLibrary-driven prefill suggestions during review: confidence tiers, model
mismatch, missing library, and the resulting single save.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import numpy as np

from scarecrow.diarizer import load_speaker_overrides
from scarecrow.speaker_library import SpeakerLibrary
from scarecrow.speaker_review import (
    prompt_for_speaker_review,
)
from tests._speaker_review_support import (
    _admit_sample,
    _CapturedOutput,
    _make_library,
    _make_session_with_emb,
    _make_two_cluster_session,
    _make_unit_vec,
    _ScriptedInput,
)


def test_library_prefill_high_confidence(tmp_path: Path) -> None:
    """High-confidence library match shows 'looks like <name> (0.NN)'."""
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    session_dir = tmp_path / "2026-05-01_10-00-00"
    session_dir.mkdir()

    # Build a speaker-00 embedding
    mike_vec = _make_unit_vec(seed=42)

    # Create library with one Mike sample at high similarity
    lib = _make_library(lib_dir)
    _admit_sample(lib, "Mike", mike_vec, session="2026-01-01_00-00-00", duration_s=10.0)
    lib.save()

    # Session: SPEAKER_00 embedding very close to mike_vec (same vector → sim=1.0)
    close_vec = mike_vec.copy()
    events = _make_session_with_emb(
        session_dir,
        labels=["SPEAKER_00"],
        embeddings=[close_vec],
        seg1_segments=[{"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"}],
    )

    inp = _ScriptedInput([""])  # Enter → accept suggestion
    out = _CapturedOutput()

    # Re-load library so we have a fresh instance backed by lib_dir
    fresh_lib = SpeakerLibrary.load(lib_dir / "known_speakers.json")

    ok = prompt_for_speaker_review(
        session_dir,
        1,
        events,
        input_fn=inp,
        output_fn=out,
        library=fresh_lib,
    )

    assert ok is True
    assert load_speaker_overrides(session_dir) == {"SPEAKER_00": "Mike"}
    # Prompt should show "looks like Mike"
    assert any("looks like Mike" in p for p in inp.prompts)
    # After accept, library should have 2 Mike samples
    fresh_lib.save()
    reloaded = SpeakerLibrary.load(lib_dir / "known_speakers.json")
    assert reloaded.stats()["samples_per_speaker"].get("Mike", 0) == 2


def test_library_prefill_low_confidence(tmp_path: Path) -> None:
    """Low-confidence match shows 'possibly <name> (0.NN)'."""
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    session_dir = tmp_path / "2026-05-01_11-00-00"
    session_dir.mkdir()

    # Build a reference vector
    ref_vec = _make_unit_vec(seed=10)
    lib = _make_library(lib_dir)
    _admit_sample(
        lib, "Justin", ref_vec, session="2026-01-01_00-00-00", duration_s=10.0
    )
    lib.save()

    # Session embedding: deliberately at ~0.6 cosine by adding orthogonal noise
    rng = np.random.default_rng(99)
    orthogonal = rng.standard_normal(256)
    orthogonal -= orthogonal.dot(ref_vec) * ref_vec  # project out ref_vec component
    orthogonal /= np.linalg.norm(orthogonal)
    # Mix: cos ≈ 0.6 → weight = 0.6 ref + sqrt(1-0.36)*orthogonal
    noisy_vec = 0.6 * ref_vec + (0.8) * orthogonal
    noisy_vec = noisy_vec / np.linalg.norm(noisy_vec)

    events = _make_session_with_emb(
        session_dir,
        labels=["SPEAKER_00"],
        embeddings=[noisy_vec],
        seg1_segments=[{"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"}],
    )

    fresh_lib = SpeakerLibrary.load(lib_dir / "known_speakers.json")

    # Override thresholds so this score lands in the "low" tier
    actual_score = float(
        np.dot(
            noisy_vec / np.linalg.norm(noisy_vec),
            ref_vec / np.linalg.norm(ref_vec),
        )
    )
    # Ensure the score falls between T_low (0.55) and T_high (0.70)
    t_low, t_high = 0.40, actual_score + 0.05
    fresh_lib.set_thresholds(t_high, t_low)

    inp = _ScriptedInput(["Justin"])  # type manually to avoid accepting a "possibly"
    out = _CapturedOutput()

    prompt_for_speaker_review(
        session_dir,
        1,
        events,
        input_fn=inp,
        output_fn=out,
        library=fresh_lib,
    )

    output_text = " ".join(inp.prompts)
    assert "possibly Justin" in output_text


def test_no_library_match_falls_back_to_position_order(tmp_path: Path) -> None:
    """Empty library → position-order prefill from /sp note applies."""
    session_dir = tmp_path / "2026-05-01_12-00-00"
    session_dir.mkdir()

    events = _make_two_cluster_session(session_dir)
    events.append({"type": "note", "tag": "SPEAKERS", "text": "sys:Justin,Mike"})

    # Empty library (no matches possible)
    lib = _make_library(tmp_path)

    inp = _ScriptedInput(["", ""])  # accept both suggestions
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(
        session_dir, 1, events, input_fn=inp, output_fn=out, library=lib
    )

    assert ok is True
    saved = load_speaker_overrides(session_dir)
    assert saved == {"SPEAKER_00": "Justin", "SPEAKER_01": "Mike"}
    assert any("[Justin]" in p for p in inp.prompts)
    assert any("[Mike]" in p for p in inp.prompts)


def test_library_absent_file_no_crash(tmp_path: Path) -> None:
    """When library=None and file missing, falls back to position-order; no crash."""
    session_dir = tmp_path / "2026-05-01_13-00-00"
    session_dir.mkdir()

    events = _make_two_cluster_session(session_dir)
    events.append({"type": "note", "tag": "SPEAKERS", "text": "sys:Justin,Mike"})

    inp = _ScriptedInput(["", ""])
    out = _CapturedOutput()

    # Patch default_path to return a non-existent file in tmp_path (empty library)
    nonexistent = tmp_path / "no_library.json"
    with patch.object(SpeakerLibrary, "default_path", return_value=nonexistent):
        ok = prompt_for_speaker_review(
            session_dir, 1, events, input_fn=inp, output_fn=out, library=None
        )

    assert ok is True
    saved = load_speaker_overrides(session_dir)
    assert saved == {"SPEAKER_00": "Justin", "SPEAKER_01": "Mike"}


def test_library_model_mismatch_warns_and_skips_admit(tmp_path: Path) -> None:
    """Model-mismatched library prints warning, no suggestions, no admit."""
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    session_dir = tmp_path / "2026-05-01_14-00-00"
    session_dir.mkdir()

    # Create library with a sample, then force a mismatch by loading with wrong model
    real_vec = _make_unit_vec(seed=5)
    lib = _make_library(lib_dir)
    _admit_sample(lib, "Dave", real_vec, session="2026-01-01_00-00-00", duration_s=10.0)
    lib.save()

    # Load with a different model → model_matches() == False
    mismatched_lib = SpeakerLibrary.load(
        lib_dir / "known_speakers.json",
        current_model="some-other-model/v2",
    )
    assert not mismatched_lib.model_matches()

    before_stats = mismatched_lib.stats()

    events = _make_session_with_emb(
        session_dir,
        labels=["SPEAKER_00"],
        embeddings=[real_vec],
        seg1_segments=[{"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"}],
    )

    inp = _ScriptedInput(["Dave"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(
        session_dir,
        1,
        events,
        input_fn=inp,
        output_fn=out,
        library=mismatched_lib,
    )

    assert ok is True  # mapping still written
    saved = load_speaker_overrides(session_dir)
    assert saved == {"SPEAKER_00": "Dave"}

    # Warning line should appear in output
    output_text = "\n".join(out.lines)
    assert "different embedding model" in output_text

    # Admit must NOT have been called — sample count unchanged
    after_stats = mismatched_lib.stats()
    assert after_stats["total_samples"] == before_stats["total_samples"]

    # No library save was attempted (save is a no-op when library_usable=False)
    # Verify by checking the library file wasn't updated with extra samples
    reloaded = SpeakerLibrary.load(lib_dir / "known_speakers.json")
    assert reloaded.stats()["total_samples"] == 1


def test_library_save_called_once(tmp_path: Path) -> None:
    """library.save() is called exactly once after the review loop completes.

    ``commit()`` reloads the on-disk state into a fresh instance before
    saving (Task 3.1), so the patch must be class-level -- an instance-level
    ``lib.save = ...`` reassignment would miss the ``fresh.save()`` call made
    on that internally-constructed instance.
    """
    session_dir = tmp_path / "2026-05-01_19-00-00"
    session_dir.mkdir()

    lib = _make_library(tmp_path)

    events = _make_session_with_emb(
        session_dir,
        labels=["SPEAKER_00"],
        embeddings=[_make_unit_vec(seed=80)],
        seg1_segments=[{"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"}],
    )

    save_calls: list[int] = []
    original_save = SpeakerLibrary.save

    def counting_save(self: SpeakerLibrary) -> None:
        save_calls.append(1)
        original_save(self)

    inp = _ScriptedInput(["Dave"])
    out = _CapturedOutput()

    with patch.object(SpeakerLibrary, "save", counting_save):
        prompt_for_speaker_review(
            session_dir, 1, events, input_fn=inp, output_fn=out, library=lib
        )

    assert len(save_calls) == 1, f"Expected save() once, got {len(save_calls)}"


def test_prefill_high_confidence_suggestion_format(tmp_path: Path) -> None:
    """Suggestion text format: 'looks like <name> (0.NN)' for high-tier match."""
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    session_dir = tmp_path / "2026-05-01_20-00-00"
    session_dir.mkdir()

    mike_vec = _make_unit_vec(seed=90)

    lib = _make_library(lib_dir)
    _admit_sample(lib, "Mike", mike_vec, session="2026-01-01_00-00-00", duration_s=10.0)
    lib.save()

    # Very similar embedding for high confidence
    similar_vec = mike_vec + 0.01 * _make_unit_vec(seed=91)
    similar_vec /= np.linalg.norm(similar_vec)

    events = _make_session_with_emb(
        session_dir,
        labels=["SPEAKER_00"],
        embeddings=[similar_vec],
        seg1_segments=[{"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"}],
    )

    fresh_lib = SpeakerLibrary.load(lib_dir / "known_speakers.json")

    inp = _ScriptedInput(["Mike"])  # type manually (not pressing Enter)
    out = _CapturedOutput()

    prompt_for_speaker_review(
        session_dir,
        1,
        events,
        input_fn=inp,
        output_fn=out,
        library=fresh_lib,
    )

    import re

    prompt_text = " ".join(inp.prompts)
    # Should have format: "looks like Mike (N.NN)" with two decimal places
    assert "looks like Mike" in prompt_text
    assert re.search(r"looks like Mike \(\d+\.\d{2}\)", prompt_text), (
        f"Format mismatch: {prompt_text!r}"
    )

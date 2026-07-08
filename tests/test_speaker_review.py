"""Tests for the post-diarization speaker review prompt."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import numpy as np

from scarecrow.diarizer import _diarization_path, load_speaker_overrides
from scarecrow.speaker_library import EMBEDDING_MODEL_ID, SampleMeta, SpeakerLibrary
from scarecrow.speaker_review import prompt_for_speaker_review

# ---------------------------------------------------------------------------
# Helpers shared by original + new tests
# ---------------------------------------------------------------------------


def _write_sidecar(
    session_dir: Path,
    *,
    segments: list[dict],
    segment: int = 1,
    offset: int = 0,
) -> None:
    sidecar = {
        "version": 1,
        "channel": "sys",
        "segment": segment,
        "model": "test",
        "device": "cpu",
        "num_speakers_hint": None,
        "speaker_names": [],
        "mic_speaker": "Dave",
        "segment_elapsed_offset": offset,
        "wall_time_seconds": 0.0,
        "segments": segments,
    }
    path = _diarization_path(session_dir, "sys", segment)
    path.write_text(json.dumps(sidecar), encoding="utf-8")


def _write_emb_sidecar(
    session_dir: Path,
    *,
    labels: list[str],
    embeddings: list[list[float]],
    segment: int = 1,
    channel: str = "sys",
) -> None:
    sidecar = {
        "version": 1,
        "channel": channel,
        "segment": segment,
        "model": "test",
        "embedding_model": EMBEDDING_MODEL_ID,
        "device": "cpu",
        "labels": labels,
        "embeddings": embeddings,
    }
    if segment == 1:
        path = session_dir / f"embeddings_{channel}.json"
    else:
        path = session_dir / f"embeddings_{channel}_seg{segment}.json"
    path.write_text(json.dumps(sidecar), encoding="utf-8")


def _make_two_cluster_session(session_dir: Path) -> list[dict]:
    """Set up a synthetic 2-cluster session and return matching events."""
    _write_sidecar(
        session_dir,
        segments=[
            {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
            {"start": 5.0, "end": 12.0, "speaker": "SPEAKER_01"},
        ],
    )
    return [
        {"type": "transcript", "elapsed": 2, "text": "hello there", "source": "sys"},
        {
            "type": "transcript",
            "elapsed": 7,
            "text": "right back at you my friend",
            "source": "sys",
        },
    ]


def _make_unit_vec(dim: int = 256, seed: int = 0) -> np.ndarray:
    """Create a reproducible unit vector."""
    rng = np.random.default_rng(seed)
    v = rng.standard_normal(dim)
    return (v / np.linalg.norm(v)).astype(np.float64)


def _make_library(tmp_path: Path, model: str = EMBEDDING_MODEL_ID) -> SpeakerLibrary:
    """Create an empty library backed by tmp_path."""
    lib_path = tmp_path / "known_speakers.json"
    lib = SpeakerLibrary.load(lib_path, current_model=model)
    return lib


def _admit_sample(
    lib: SpeakerLibrary,
    name: str,
    embedding: np.ndarray,
    *,
    session: str = "2026-01-01_00-00-00",
    duration_s: float = 10.0,
) -> None:
    meta = SampleMeta(
        session=session,
        date=session[:10],
        duration_s=duration_s,
        similarity_at_admission=None,
        embedding_model=lib.embedding_model,
    )
    result = lib.admit(name, embedding, meta)
    assert result.ok, f"Unexpected gate failure: {result.reason}"


class _ScriptedInput:
    """Replays a list of canned answers in place of input()."""

    def __init__(self, answers: list[str]) -> None:
        self._answers = list(answers)
        self.prompts: list[str] = []

    def __call__(self, prompt: str = "") -> str:
        self.prompts.append(prompt)
        if not self._answers:
            raise EOFError
        return self._answers.pop(0)


class _CapturedOutput:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, msg: str = "") -> None:
        self.lines.append(msg)


# ---------------------------------------------------------------------------
# Existing tests (must pass unchanged)
# ---------------------------------------------------------------------------


def test_prompt_writes_mappings_for_user_typed_names(tmp_path: Path) -> None:
    events = _make_two_cluster_session(tmp_path)
    inp = _ScriptedInput(["Mike", "Justin"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(tmp_path, 1, events, input_fn=inp, output_fn=out)

    assert ok is True
    assert load_speaker_overrides(tmp_path) == {
        "SPEAKER_00": "Mike",
        "SPEAKER_01": "Justin",
    }


def test_prompt_returns_false_when_no_diarization(tmp_path: Path) -> None:
    out = _CapturedOutput()
    ok = prompt_for_speaker_review(
        tmp_path, 1, [], input_fn=_ScriptedInput([]), output_fn=out
    )
    assert ok is False
    assert not (tmp_path / "speakers.json").exists()


def test_prompt_skips_all_returns_false(tmp_path: Path) -> None:
    events = _make_two_cluster_session(tmp_path)
    inp = _ScriptedInput(["", ""])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(tmp_path, 1, events, input_fn=inp, output_fn=out)

    assert ok is False
    assert not (tmp_path / "speakers.json").exists()


def test_prompt_prefills_from_sp_note(tmp_path: Path) -> None:
    events = _make_two_cluster_session(tmp_path)
    events.append(
        {"type": "note", "tag": "SPEAKERS", "text": "mic:Dave sys:Mike,Justin"}
    )
    inp = _ScriptedInput(["", ""])  # Enter twice → accept suggestions
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(tmp_path, 1, events, input_fn=inp, output_fn=out)

    assert ok is True
    assert load_speaker_overrides(tmp_path) == {
        "SPEAKER_00": "Mike",
        "SPEAKER_01": "Justin",
    }
    # Suggestions should appear in the prompt brackets
    assert any("[Mike]" in p for p in inp.prompts)
    assert any("[Justin]" in p for p in inp.prompts)


def test_prompt_user_can_override_prefill(tmp_path: Path) -> None:
    events = _make_two_cluster_session(tmp_path)
    events.append({"type": "note", "tag": "SPEAKERS", "text": "sys:Mike,Justin"})
    inp = _ScriptedInput(["Renamed", ""])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(tmp_path, 1, events, input_fn=inp, output_fn=out)

    assert ok is True
    saved = load_speaker_overrides(tmp_path)
    assert saved == {"SPEAKER_00": "Renamed", "SPEAKER_01": "Justin"}


def test_prompt_eof_mid_review_persists_partial(tmp_path: Path) -> None:
    events = _make_two_cluster_session(tmp_path)
    # First cluster gets a name; second raises EOFError (Ctrl+D)
    inp = _ScriptedInput(["Mike"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(tmp_path, 1, events, input_fn=inp, output_fn=out)

    assert ok is True
    assert load_speaker_overrides(tmp_path) == {"SPEAKER_00": "Mike"}


def test_prompt_lists_sample_utterances(tmp_path: Path) -> None:
    events = _make_two_cluster_session(tmp_path)
    inp = _ScriptedInput(["A", "B"])
    out = _CapturedOutput()

    prompt_for_speaker_review(tmp_path, 1, events, input_fn=inp, output_fn=out)

    output_text = "\n".join(out.lines)
    assert "hello there" in output_text
    assert "right back at you my friend" in output_text


def test_prompt_cluster_with_no_text_still_named(tmp_path: Path) -> None:
    _write_sidecar(
        tmp_path,
        segments=[
            {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
            {"start": 5.0, "end": 12.0, "speaker": "SPEAKER_01"},
        ],
    )
    # Only one event matching SPEAKER_00
    events = [
        {"type": "transcript", "elapsed": 2, "text": "hi", "source": "sys"},
    ]
    inp = _ScriptedInput(["Mike", "Unknown"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(tmp_path, 1, events, input_fn=inp, output_fn=out)
    assert ok is True
    saved = load_speaker_overrides(tmp_path)
    assert saved == {"SPEAKER_00": "Mike", "SPEAKER_01": "Unknown"}
    output_text = "\n".join(out.lines)
    assert "(no transcript text matched this cluster)" in output_text


# ---------------------------------------------------------------------------
# New tests — library integration
# ---------------------------------------------------------------------------


def _make_session_with_emb(
    session_dir: Path,
    *,
    labels: list[str] | None = None,
    embeddings: list[np.ndarray] | None = None,
    seg1_segments: list[dict] | None = None,
) -> list[dict]:
    """Create a one-segment session with a diarization + embeddings sidecar."""
    if labels is None:
        labels = ["SPEAKER_00", "SPEAKER_01"]
    if embeddings is None:
        embeddings = [_make_unit_vec(seed=0), _make_unit_vec(seed=1)]
    if seg1_segments is None:
        seg1_segments = [
            {"start": 0.0, "end": 8.0, "speaker": "SPEAKER_00"},
            {"start": 8.0, "end": 15.0, "speaker": "SPEAKER_01"},
        ]
    _write_sidecar(session_dir, segments=seg1_segments)
    _write_emb_sidecar(
        session_dir,
        labels=labels,
        embeddings=[e.tolist() for e in embeddings],
    )
    return [
        {"type": "transcript", "elapsed": 3, "text": "hello there", "source": "sys"},
        {"type": "transcript", "elapsed": 10, "text": "sure thing", "source": "sys"},
    ]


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
    _admit_sample(lib, "Mike", mike_vec, session="2026-01-01_00-00-00", duration_s=8.0)
    lib.save()

    # Session: SPEAKER_00 embedding very close to mike_vec (same vector → sim=1.0)
    close_vec = mike_vec.copy()
    events = _make_session_with_emb(
        session_dir,
        labels=["SPEAKER_00"],
        embeddings=[close_vec],
        seg1_segments=[{"start": 0.0, "end": 8.0, "speaker": "SPEAKER_00"}],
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
    _admit_sample(lib, "Justin", ref_vec, session="2026-01-01_00-00-00", duration_s=8.0)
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
        seg1_segments=[{"start": 0.0, "end": 8.0, "speaker": "SPEAKER_00"}],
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
    _admit_sample(lib, "Dave", real_vec, session="2026-01-01_00-00-00", duration_s=8.0)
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
        seg1_segments=[{"start": 0.0, "end": 8.0, "speaker": "SPEAKER_00"}],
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


def test_admit_longest_occurrence_selection(tmp_path: Path) -> None:
    """CR-1: admit picks the segment with the longest single span for the cluster."""
    session_dir = tmp_path / "2026-05-01_15-00-00"
    session_dir.mkdir()

    lib = _make_library(tmp_path)

    # SPEAKER_00 in seg1: span 4s (below gate for individual span, but total=4s)
    # SPEAKER_00 in seg2: span 10s (total=10s) → longest
    seg1_segs = [
        {"start": 0.0, "end": 4.0, "speaker": "SPEAKER_00"},
        {"start": 4.0, "end": 10.0, "speaker": "SPEAKER_01"},
    ]
    seg2_segs = [
        {"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"},
        {"start": 10.0, "end": 14.0, "speaker": "SPEAKER_01"},
    ]
    _write_sidecar(session_dir, segments=seg1_segs, segment=1)
    _write_sidecar(session_dir, segments=seg2_segs, segment=2)

    # Embeddings sidecars for both segments
    vec_00_seg1 = _make_unit_vec(seed=20)
    vec_00_seg2 = _make_unit_vec(seed=21)  # different so we can verify which was used
    vec_01 = _make_unit_vec(seed=30)

    _write_emb_sidecar(
        session_dir,
        labels=["SPEAKER_00", "SPEAKER_01"],
        embeddings=[vec_00_seg1.tolist(), vec_01.tolist()],
        segment=1,
    )
    _write_emb_sidecar(
        session_dir,
        labels=["SPEAKER_00", "SPEAKER_01"],
        embeddings=[vec_00_seg2.tolist(), vec_01.tolist()],
        segment=2,
    )

    events = [
        {"type": "transcript", "elapsed": 2, "text": "hi from seg1", "source": "sys"},
        {"type": "transcript", "elapsed": 5, "text": "talk seg2", "source": "sys"},
    ]

    inp = _ScriptedInput(["Mike", "Other"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(
        session_dir, 2, events, input_fn=inp, output_fn=out, library=lib
    )
    assert ok is True

    # Save and inspect: Mike should have been admitted once (from seg2 embedding)
    lib.save()
    reloaded = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    mike_samples = reloaded.stats()["samples_per_speaker"].get("Mike", 0)
    assert mike_samples == 1

    # The admitted embedding should be from seg2 (vec_00_seg2)
    raw_sample = reloaded._speakers["Mike"][0]["embedding"]
    admitted_vec = np.array(raw_sample)
    # Cosine with seg2 vec should be ~1.0, with seg1 vec should be lower
    cos_seg2 = float(
        np.dot(
            admitted_vec / np.linalg.norm(admitted_vec),
            vec_00_seg2 / np.linalg.norm(vec_00_seg2),
        )
    )
    cos_seg1 = float(
        np.dot(
            admitted_vec / np.linalg.norm(admitted_vec),
            vec_00_seg1 / np.linalg.norm(vec_00_seg1),
        )
    )
    assert cos_seg2 > 0.99, f"Expected seg2 embedding, got cos_seg2={cos_seg2:.4f}"
    assert cos_seg1 < 0.99, f"Unexpectedly close to seg1, cos_seg1={cos_seg1:.4f}"


def test_admit_gated_by_duration_mapping_still_written(tmp_path: Path) -> None:
    """Admit gate failure doesn't block speakers.json write."""
    session_dir = tmp_path / "2026-05-01_16-00-00"
    session_dir.mkdir()

    lib = _make_library(tmp_path)

    # Both occurrences < 5s → duration gate rejects
    _write_sidecar(
        session_dir,
        segments=[
            {"start": 0.0, "end": 3.0, "speaker": "SPEAKER_00"},
            {"start": 3.0, "end": 6.0, "speaker": "SPEAKER_01"},
        ],
    )
    vec = _make_unit_vec(seed=50)
    _write_emb_sidecar(
        session_dir,
        labels=["SPEAKER_00", "SPEAKER_01"],
        embeddings=[vec.tolist(), _make_unit_vec(seed=51).tolist()],
    )

    events = [
        {"type": "transcript", "elapsed": 1, "text": "hello", "source": "sys"},
        {"type": "transcript", "elapsed": 4, "text": "bye", "source": "sys"},
    ]

    inp = _ScriptedInput(["Mike", "Justin"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(
        session_dir, 1, events, input_fn=inp, output_fn=out, library=lib
    )

    assert ok is True
    # Mapping written despite gate rejection
    saved = load_speaker_overrides(session_dir)
    assert saved == {"SPEAKER_00": "Mike", "SPEAKER_01": "Justin"}
    # Library still empty (duration gate blocked admission)
    lib.save()
    reloaded = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    assert reloaded.stats()["total_samples"] == 0


def test_admit_typed_name_no_library_suggestion(tmp_path: Path) -> None:
    """User types a name with no library suggestion → admit with sim=None."""
    session_dir = tmp_path / "2026-05-01_17-00-00"
    session_dir.mkdir()

    lib = _make_library(tmp_path)  # empty library

    events = _make_session_with_emb(
        session_dir,
        labels=["SPEAKER_00"],
        embeddings=[_make_unit_vec(seed=60)],
        seg1_segments=[{"start": 0.0, "end": 8.0, "speaker": "SPEAKER_00"}],
    )

    inp = _ScriptedInput(["Alice"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(
        session_dir, 1, events, input_fn=inp, output_fn=out, library=lib
    )
    assert ok is True

    lib.save()
    reloaded = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    assert reloaded.stats()["samples_per_speaker"].get("Alice", 0) == 1

    # Verify sim_at_admission is None (user typed)
    sample_meta = reloaded._speakers["Alice"][0]["meta"]
    assert sample_meta["similarity_at_admission"] is None


def test_embeddings_sidecar_absent_no_crash_position_order(tmp_path: Path) -> None:
    """No embeddings sidecar → no library prefill, no crash, position-order applies."""
    session_dir = tmp_path / "2026-05-01_18-00-00"
    session_dir.mkdir()

    events = _make_two_cluster_session(session_dir)  # diarization only, no emb sidecar
    events.append({"type": "note", "tag": "SPEAKERS", "text": "sys:Justin,Mike"})

    lib = _make_library(tmp_path)
    _admit_sample(lib, "Justin", _make_unit_vec(seed=70))

    inp = _ScriptedInput(["", ""])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(
        session_dir, 1, events, input_fn=inp, output_fn=out, library=lib
    )

    assert ok is True
    saved = load_speaker_overrides(session_dir)
    assert saved == {"SPEAKER_00": "Justin", "SPEAKER_01": "Mike"}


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
        seg1_segments=[{"start": 0.0, "end": 8.0, "speaker": "SPEAKER_00"}],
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
    _admit_sample(lib, "Mike", mike_vec, session="2026-01-01_00-00-00", duration_s=8.0)
    lib.save()

    # Very similar embedding for high confidence
    similar_vec = mike_vec + 0.01 * _make_unit_vec(seed=91)
    similar_vec /= np.linalg.norm(similar_vec)

    events = _make_session_with_emb(
        session_dir,
        labels=["SPEAKER_00"],
        embeddings=[similar_vec],
        seg1_segments=[{"start": 0.0, "end": 8.0, "speaker": "SPEAKER_00"}],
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

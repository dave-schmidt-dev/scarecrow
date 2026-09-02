"""Tests for the post-diarization speaker review prompt."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import numpy as np

from scarecrow.diarizer import _diarization_path, label_events, load_speaker_overrides
from scarecrow.native_runtime import DecisionKind, DecisionResult
from scarecrow.speaker_bootstrap import _discover_pending_label_sessions
from scarecrow.speaker_library import EMBEDDING_MODEL_ID, SampleMeta, SpeakerLibrary
from scarecrow.speaker_review import (
    prompt_for_speaker_review,
    review_speakers_with_decisions,
)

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


def test_admit_uses_segment_specific_embedding_no_cross_segment_selection(
    tmp_path: Path,
) -> None:
    """INV-7: admission keys off THAT (segment, label)'s own embedding.

    Replaces the old CR-1 "longest occurrence across segments" test, which
    exercised exactly the cross-segment conflation this task removes: the
    same bare label (SPEAKER_00) appears in both segments here but is a
    DIFFERENT person in each, so each occurrence must be named and admitted
    independently -- never merged via a cross-segment span search.
    """
    session_dir = tmp_path / "2026-05-01_15-00-00"
    session_dir.mkdir()

    lib = _make_library(tmp_path)

    # SPEAKER_00 and SPEAKER_01 both recur in seg2, each a different person
    # from their seg1 namesake. All spans clear the 5s admission gate.
    seg1_segs = [
        {"start": 0.0, "end": 6.0, "speaker": "SPEAKER_00"},
        {"start": 6.0, "end": 12.0, "speaker": "SPEAKER_01"},
    ]
    seg2_segs = [
        {"start": 0.0, "end": 8.0, "speaker": "SPEAKER_00"},
        {"start": 8.0, "end": 15.0, "speaker": "SPEAKER_01"},
    ]
    _write_sidecar(session_dir, segments=seg1_segs, segment=1)
    _write_sidecar(session_dir, segments=seg2_segs, segment=2)

    # Distinct, unrelated embeddings per (segment, label) -- if admission ever
    # picked the "wrong" segment's embedding for a name, the cosine checks
    # below would catch it.
    vec_00_seg1 = _make_unit_vec(seed=20)
    vec_01_seg1 = _make_unit_vec(seed=30)
    vec_00_seg2 = _make_unit_vec(seed=21)
    vec_01_seg2 = _make_unit_vec(seed=31)

    _write_emb_sidecar(
        session_dir,
        labels=["SPEAKER_00", "SPEAKER_01"],
        embeddings=[vec_00_seg1.tolist(), vec_01_seg1.tolist()],
        segment=1,
    )
    _write_emb_sidecar(
        session_dir,
        labels=["SPEAKER_00", "SPEAKER_01"],
        embeddings=[vec_00_seg2.tolist(), vec_01_seg2.tolist()],
        segment=2,
    )

    events = [
        {"type": "transcript", "elapsed": 2, "text": "hi from seg1", "source": "sys"},
        {
            "type": "transcript",
            "elapsed": 8,
            "text": "seg1 second speaker",
            "source": "sys",
        },
    ]

    # Empty library -> no suggestions -> one manual name per (seg, label),
    # in sorted (seg, label) order: (1,00) (1,01) (2,00) (2,01).
    inp = _ScriptedInput(["Mike", "Alice", "Priya", "Bob"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(
        session_dir, 2, events, input_fn=inp, output_fn=out, library=lib
    )
    assert ok is True

    lib.save()
    reloaded = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    stats = reloaded.stats()["samples_per_speaker"]
    assert stats.get("Mike", 0) == 1
    assert stats.get("Alice", 0) == 1
    assert stats.get("Priya", 0) == 1
    assert stats.get("Bob", 0) == 1

    def _cos(a: np.ndarray, b: np.ndarray) -> float:
        return float(np.dot(a / np.linalg.norm(a), b / np.linalg.norm(b)))

    mike_vec = np.array(reloaded._speakers["Mike"][0]["embedding"])
    priya_vec = np.array(reloaded._speakers["Priya"][0]["embedding"])

    # Mike (seg1 SPEAKER_00) admitted with the seg1 embedding, not seg2's.
    assert _cos(mike_vec, vec_00_seg1) > 0.99
    assert _cos(mike_vec, vec_00_seg2) < 0.99
    # Priya (seg2 SPEAKER_00) admitted with the seg2 embedding, not seg1's.
    assert _cos(priya_vec, vec_00_seg2) > 0.99
    assert _cos(priya_vec, vec_00_seg1) < 0.99

    # Per-segment provenance keeps the two SPEAKER_00 occurrences distinct.
    seg_prov = json.loads((session_dir / "speakers_segments.json").read_text())
    assert seg_prov["segments"]["1"]["SPEAKER_00"] == "Mike"
    assert seg_prov["segments"]["2"]["SPEAKER_00"] == "Priya"

    # SPEAKER_00 was named differently in each segment -> conflict -> dropped
    # from the legacy flat map rather than aggregated into one identity.
    flat = load_speaker_overrides(session_dir)
    assert flat is None


def test_two_segment_review_writes_correct_per_segment_provenance(
    tmp_path: Path,
) -> None:
    """A COMPLETED 2-segment review where SPEAKER_00 is a different person in
    segment 1 vs segment 2 must write speakers_segments.json with the correct
    per-segment names, and must NOT aggregate the label across segments into
    a single flat speakers.json entry (INV-7)."""
    session_dir = tmp_path / "2026-05-01_22-00-00"
    session_dir.mkdir()

    _write_sidecar(
        session_dir,
        segments=[
            {"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"},
            {"start": 5.0, "end": 10.0, "speaker": "SPEAKER_01"},
        ],
        segment=1,
    )
    _write_sidecar(
        session_dir,
        segments=[
            {"start": 0.0, "end": 6.0, "speaker": "SPEAKER_00"},
            {"start": 6.0, "end": 11.0, "speaker": "SPEAKER_01"},
        ],
        segment=2,
    )

    events = [
        {
            "type": "transcript",
            "elapsed": 1,
            "text": "seg1 first speaker",
            "source": "sys",
        },
        {
            "type": "transcript",
            "elapsed": 7,
            "text": "seg1 second speaker",
            "source": "sys",
        },
    ]

    # Sorted (seg, label): (1,SPEAKER_00) (1,SPEAKER_01) (2,SPEAKER_00) (2,SPEAKER_01)
    inp = _ScriptedInput(["Alice", "Bob", "Carol", "Dave"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(
        session_dir, 2, events, input_fn=inp, output_fn=out, library=None
    )
    assert ok is True

    seg_prov = json.loads((session_dir / "speakers_segments.json").read_text())
    assert seg_prov["segments"]["1"]["SPEAKER_00"] == "Alice"
    assert seg_prov["segments"]["1"]["SPEAKER_01"] == "Bob"
    assert seg_prov["segments"]["2"]["SPEAKER_00"] == "Carol"
    assert seg_prov["segments"]["2"]["SPEAKER_01"] == "Dave"

    # No cross-segment aggregation: SPEAKER_00 (Alice vs Carol) and
    # SPEAKER_01 (Bob vs Dave) both conflict across segments, so the flat
    # backward-compat map ends up empty (file not even written).
    assert load_speaker_overrides(session_dir) is None
    output_text = "\n".join(out.lines)
    assert "SPEAKER_00 split across segments" in output_text
    assert "SPEAKER_01 split across segments" in output_text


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


# ---------------------------------------------------------------------------
# INV-7 gate test + pending-discovery safeguard (Task 2.3)
# ---------------------------------------------------------------------------


def test_live_multi_segment_review_no_name_swap(tmp_path: Path) -> None:
    """INV-7 gate test: writer (2.2) -> reader (2.1) must never let a
    same-numbered SPEAKER_xx swap identities across segments.

    Runs a COMPLETED live review across 2 segments where SPEAKER_00 is Alice
    in segment 1 but Bob in segment 2 -- pyannote's independent per-segment
    numbering means the same bare label is a different physical person in
    each segment. After the review persists ``speakers_segments.json``,
    calling ``diarizer.label_events`` for each segment independently must
    resolve the name for THAT segment and must never carry the other
    segment's name.

    This is a negative control tying the two halves of the seam together:
    - If the 2.2 writer aggregated by bare label instead of per (segment,
      cluster) -- e.g. wrote a single flat SPEAKER_00 -> Alice used for both
      segments -- segment 2's event would incorrectly read "Alice".
    - If the 2.1 reader-guard regressed to the old bug (once
      speakers_segments.json exists, a segment lacking its OWN entry falls
      through to the flat speakers.json map instead of degrading to
      generic), a missing/malformed per-segment entry would let one
      segment's identity leak into another.
    Either regression makes this test fail.
    """
    session_dir = tmp_path / "2026-05-01_23-00-00"
    session_dir.mkdir()

    _write_sidecar(
        session_dir,
        segments=[{"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"}],
        segment=1,
        offset=0,
    )
    _write_sidecar(
        session_dir,
        segments=[{"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"}],
        segment=2,
        offset=3600,
    )

    events = [
        {"type": "transcript", "elapsed": 2, "text": "seg1 speaker", "source": "sys"},
        {
            "type": "transcript",
            "elapsed": 3602,
            "text": "seg2 speaker",
            "source": "sys",
        },
    ]

    # Sorted (seg, label) review order: (1, SPEAKER_00), (2, SPEAKER_00).
    inp = _ScriptedInput(["Alice", "Bob"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(
        session_dir, 2, events, input_fn=inp, output_fn=out, library=None
    )
    assert ok is True
    assert (session_dir / "speakers_segments.json").exists()

    # Reader side: resolve each segment's events independently, as the real
    # transcript-labeling pipeline does per segment.
    labeled_seg1 = label_events(
        [
            {
                "type": "transcript",
                "elapsed": 2,
                "text": "seg1 speaker",
                "source": "sys",
            }
        ],
        session_dir,
        segment=1,
        segment_elapsed_offset=0,
    )
    labeled_seg2 = label_events(
        [
            {
                "type": "transcript",
                "elapsed": 3602,
                "text": "seg2 speaker",
                "source": "sys",
            }
        ],
        session_dir,
        segment=2,
        segment_elapsed_offset=3600,
    )

    assert labeled_seg1[0]["speaker"] == "Alice"
    assert labeled_seg2[0]["speaker"] == "Bob"
    # No cross-segment swap: neither segment's event carries the other name.
    assert labeled_seg1[0]["speaker"] != "Bob"
    assert labeled_seg2[0]["speaker"] != "Alice"


def test_persist_flat_drops_label_unnamed_in_a_segment_it_occurs_in(
    tmp_path: Path,
) -> None:
    """INV-7: a label reaches the flat speakers.json only if it was named in
    EVERY segment it physically occurs in. Here SPEAKER_00 appears in both
    seg1 and seg2, is SKIPPED in seg1's review, and named "Bob" in seg2's --
    a COMPLETED (non-aborted) review. The flat map must drop SPEAKER_00
    rather than write SPEAKER_00 -> Bob, which would leak "Bob" onto seg1's
    occurrence for any reader that falls back to speakers.json (e.g. after
    an aborted review elsewhere leaves speakers_segments.json absent, PM-2)."""
    session_dir = tmp_path / "2026-05-01_23-45-00"
    session_dir.mkdir()

    _write_sidecar(
        session_dir,
        segments=[{"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"}],
        segment=1,
        offset=0,
    )
    _write_sidecar(
        session_dir,
        segments=[{"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"}],
        segment=2,
        offset=3600,
    )

    events = [
        {"type": "transcript", "elapsed": 2, "text": "seg1 speaker", "source": "sys"},
        {
            "type": "transcript",
            "elapsed": 3602,
            "text": "seg2 speaker",
            "source": "sys",
        },
    ]

    # Sorted (seg, label) review order: (1, SPEAKER_00), (2, SPEAKER_00).
    # seg1's SPEAKER_00 is skipped (empty, no suggestion); seg2's is named.
    inp = _ScriptedInput(["", "Bob"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(
        session_dir, 2, events, input_fn=inp, output_fn=out, library=None
    )

    assert ok is True
    saved = load_speaker_overrides(session_dir)
    assert saved is None, (
        "SPEAKER_00 was unnamed in seg1 but named 'Bob' in seg2; it must be "
        "dropped from speakers.json, not leaked as SPEAKER_00->Bob"
    )
    output_text = "\n".join(out.lines)
    assert "unnamed in seg" in output_text


def test_partial_live_review_still_pending(tmp_path: Path) -> None:
    """PM-2/SR-2: an interrupted live review is recoverable, not silently lost.

    Names one cluster then hits EOF (Ctrl+D) on the second -- the same
    partial-abort shape as ``test_prompt_eof_mid_review_persists_partial``
    above -- but this time on a full "eligible + coherent" session on disk
    (transcript with ``session_end``, audio file, matching diarization +
    embeddings sidecars) so the REAL pending-discovery function used by
    ``scarecrow speakers label --all-pending`` can evaluate it.

    Even though the partial pass writes a flat ``speakers.json`` for the one
    named cluster, the abort branch in ``prompt_for_speaker_review``
    deliberately never calls ``save_segment_overrides`` (PM-2), so
    ``speakers_segments.json`` stays absent. The session must therefore
    still be reported pending by ``_discover_pending_label_sessions`` --
    an interrupted review must be resumable offline, never dropped.
    """
    session_dir = tmp_path / "2026-05-01_23-30-00"
    session_dir.mkdir()

    (session_dir / "transcript.jsonl").write_text(
        json.dumps({"type": "session_end", "elapsed": 30}) + "\n", encoding="utf-8"
    )
    (session_dir / "audio.wav").touch()

    events = _make_two_cluster_session(session_dir)
    _write_emb_sidecar(
        session_dir,
        labels=["SPEAKER_00", "SPEAKER_01"],
        embeddings=[
            _make_unit_vec(seed=100).tolist(),
            _make_unit_vec(seed=101).tolist(),
        ],
    )

    # First cluster named, second raises EOFError (Ctrl+D) -- partial abort.
    inp = _ScriptedInput(["Mike"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(session_dir, 1, events, input_fn=inp, output_fn=out)

    assert ok is True  # partial data (flat map) was still persisted
    assert not (session_dir / "speakers_segments.json").exists()

    pending = _discover_pending_label_sessions(tmp_path)
    assert session_dir in pending


# ---------------------------------------------------------------------------
# Typed decision API (native parity with the terminal prompt)
# ---------------------------------------------------------------------------


class _ScriptedDecisions:
    """Replays canned answers in place of the runtime's ``request_decision``."""

    def __init__(self, answers: list[str]) -> None:
        self._answers = list(answers)
        self.contexts: list[dict] = []

    def __call__(
        self,
        kind: str,
        prompt: str,
        *,
        request_id: str,
        options: tuple[str, ...],
        context: dict,
    ) -> DecisionResult:
        self.contexts.append(dict(context))
        return DecisionResult(
            request_id=request_id,
            kind=DecisionKind(kind),
            value=self._answers.pop(0),
        )


def _library_with_mike(tmp_path: Path) -> tuple[Path, np.ndarray]:
    """A saved one-sample library for "Mike" plus that sample's vector."""
    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    mike_vec = _make_unit_vec(seed=42)
    lib = _make_library(lib_dir)
    _admit_sample(lib, "Mike", mike_vec, duration_s=8.0)
    lib.save()
    return lib_dir / "known_speakers.json", mike_vec


def _one_cluster_session(session_dir: Path, embedding: np.ndarray) -> list[dict]:
    session_dir.mkdir()
    return _make_session_with_emb(
        session_dir,
        labels=["SPEAKER_00"],
        embeddings=[embedding],
        seg1_segments=[{"start": 0.0, "end": 8.0, "speaker": "SPEAKER_00"}],
    )


def test_decision_context_carries_suggestion_and_prefill(tmp_path: Path) -> None:
    """The decision request carries what the prompt would have rendered."""
    lib_path, mike_vec = _library_with_mike(tmp_path)
    session_dir = tmp_path / "2026-06-01_10-00-00"
    events = _one_cluster_session(session_dir, mike_vec.copy())
    events.append({"type": "note", "tag": "SPEAKERS", "text": "sys:Justin"})

    decisions = _ScriptedDecisions(["skip"])
    ok = review_speakers_with_decisions(
        session_dir,
        1,
        events,
        request_decision=decisions,
        library=SpeakerLibrary.load(lib_path),
    )

    assert ok is False  # a skipped-only pass names nothing
    context = decisions.contexts[0]
    assert context["segment"] == 1 and context["cluster"] == "SPEAKER_00"
    suggestion = context["suggestion"]
    assert suggestion["name"] == "Mike"
    assert suggestion["confidence"] == "looks like"
    assert abs(suggestion["score"] - 1.0) < 1e-6
    # The /sp position-order prefill is carried independently of the library.
    assert context["prefill"] == "Justin"

    # Same helpers, same numbers: the terminal prompt on this very session
    # renders exactly the suggestion the decision context described.
    rendered = (
        f"{suggestion['confidence']} {suggestion['name']} ({suggestion['score']:.2f})"
    )
    inp = _ScriptedInput([""])
    prompt_for_speaker_review(
        session_dir,
        1,
        events,
        input_fn=inp,
        output_fn=_CapturedOutput(),
        library=SpeakerLibrary.load(lib_path),
    )
    assert any(f"[{rendered}]" in p for p in inp.prompts)


def test_decision_context_is_null_without_library_or_note(tmp_path: Path) -> None:
    """No library match and no /sp note yields explicit null context fields."""
    session_dir = tmp_path / "2026-06-01_12-00-00"
    events = _one_cluster_session(session_dir, _make_unit_vec(seed=7))

    decisions = _ScriptedDecisions(["skip"])
    review_speakers_with_decisions(
        session_dir,
        1,
        events,
        request_decision=decisions,
        library=_make_library(tmp_path),
    )

    assert decisions.contexts[0]["suggestion"] is None
    assert decisions.contexts[0]["prefill"] is None


def test_decision_accept_admits_sample_to_injected_library(tmp_path: Path) -> None:
    """Accepting a non-skip name admits that cluster's own embedding."""
    lib_path, mike_vec = _library_with_mike(tmp_path)
    session_dir = tmp_path / "2026-06-01_11-00-00"
    events = _one_cluster_session(session_dir, mike_vec.copy())

    fresh_lib = SpeakerLibrary.load(lib_path)
    decisions = _ScriptedDecisions(["Mike"])
    ok = review_speakers_with_decisions(
        session_dir,
        1,
        events,
        request_decision=decisions,
        library=fresh_lib,
    )

    assert ok is True
    assert load_speaker_overrides(session_dir) == {"SPEAKER_00": "Mike"}
    assert json.loads(
        (session_dir / "speakers_segments.json").read_text(encoding="utf-8")
    )["segments"]["1"] == {"SPEAKER_00": "Mike"}
    fresh_lib.save()
    reloaded = SpeakerLibrary.load(lib_path)
    assert reloaded.stats()["samples_per_speaker"]["Mike"] == 2


def test_decision_skip_admits_nothing(tmp_path: Path) -> None:
    """A skipped cluster writes no override and admits no library sample."""
    lib_path, mike_vec = _library_with_mike(tmp_path)
    session_dir = tmp_path / "2026-06-01_13-00-00"
    events = _one_cluster_session(session_dir, mike_vec.copy())

    fresh_lib = SpeakerLibrary.load(lib_path)
    ok = review_speakers_with_decisions(
        session_dir,
        1,
        events,
        request_decision=_ScriptedDecisions(["skip"]),
        library=fresh_lib,
    )

    assert ok is False
    assert load_speaker_overrides(session_dir) is None
    assert not (session_dir / "speakers_segments.json").exists()
    fresh_lib.save()
    reloaded = SpeakerLibrary.load(lib_path)
    assert reloaded.stats()["samples_per_speaker"]["Mike"] == 1


def test_decision_typed_name_overrides_suggestion_admits_once(tmp_path: Path) -> None:
    """A high-confidence library suggestion, rejected in favor of a typed name,
    admits exactly once under the typed name -- not the suggestion, and not
    twice.

    ``_admit_all`` is one call over one ``mappings`` dict built from a single
    ``request_decision`` reply per (segment, cluster) pair, so a double-admit
    here would only happen if that invariant regressed.
    """
    lib_path, mike_vec = _library_with_mike(tmp_path)
    session_dir = tmp_path / "2026-06-01_14-00-00"
    events = _one_cluster_session(session_dir, mike_vec.copy())

    fresh_lib = SpeakerLibrary.load(lib_path)
    decisions = _ScriptedDecisions(["Bob"])
    ok = review_speakers_with_decisions(
        session_dir,
        1,
        events,
        request_decision=decisions,
        library=fresh_lib,
    )

    # The suggestion was genuinely offered (and rejected) -- otherwise this
    # collapses into test_admit_typed_name_no_library_suggestion's case.
    suggestion = decisions.contexts[0]["suggestion"]
    assert suggestion is not None and suggestion["name"] == "Mike"

    assert ok is True
    assert load_speaker_overrides(session_dir) == {"SPEAKER_00": "Bob"}
    fresh_lib.save()
    reloaded = SpeakerLibrary.load(lib_path)
    stats = reloaded.stats()["samples_per_speaker"]
    # Mike is untouched (1, from the fixture) and Bob was admitted exactly
    # once (1, not 2) under the typed name.
    assert stats["Mike"] == 1
    assert stats["Bob"] == 1
    bob_meta = reloaded._speakers["Bob"][0]["meta"]
    assert bob_meta["similarity_at_admission"] is None

"""Per-segment embedding selection and provenance written by admit during review."""

from __future__ import annotations

import json
from pathlib import Path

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
    _write_emb_sidecar,
    _write_sidecar,
)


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
    # from their seg1 namesake. All spans clear the 10s admission gate.
    seg1_segs = [
        {"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"},
        {"start": 10.0, "end": 20.0, "speaker": "SPEAKER_01"},
    ]
    seg2_segs = [
        {"start": 0.0, "end": 12.0, "speaker": "SPEAKER_00"},
        {"start": 12.0, "end": 23.0, "speaker": "SPEAKER_01"},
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
            "elapsed": 13,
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
        seg1_segments=[{"start": 0.0, "end": 10.0, "speaker": "SPEAKER_00"}],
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

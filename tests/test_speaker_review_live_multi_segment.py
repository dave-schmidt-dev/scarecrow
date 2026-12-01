"""
Live multi-segment review: name-swap safety, partial persistence, and pending-session
detection.
"""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow.diarizer import label_events, load_speaker_overrides
from scarecrow.speaker_bootstrap import _discover_pending_label_sessions
from scarecrow.speaker_review import (
    prompt_for_speaker_review,
)
from tests._speaker_review_support import (
    _CapturedOutput,
    _make_two_cluster_session,
    _make_unit_vec,
    _ScriptedInput,
    _write_emb_sidecar,
    _write_sidecar,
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
    inp = _ScriptedInput(["Mira"])
    out = _CapturedOutput()

    ok = prompt_for_speaker_review(session_dir, 1, events, input_fn=inp, output_fn=out)

    assert ok is True  # partial data (flat map) was still persisted
    assert not (session_dir / "speakers_segments.json").exists()

    pending = _discover_pending_label_sessions(tmp_path)
    assert session_dir in pending

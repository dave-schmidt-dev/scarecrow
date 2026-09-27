"""Segment counting, coherent-artifact checks, and channel audio-path lookup."""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow.speaker_bootstrap import (
    _CURRENT_MODEL,
    _audio_path_for_channel,
    _count_segments,
    has_coherent_artifacts,
)
from tests._speaker_bootstrap_support import _write_diar_sidecar, _write_emb_sidecar

# ---------------------------------------------------------------------------
# _count_segments: a mid-session input-device switch or other eventless bump
# advances `app.py`'s live `_current_segment`
# counter without ever writing a `segment_boundary` transcript event.
# Tallying only `segment_boundary` under-counts and orphans the post-bump
# `audio_seg{N}.wav` from the speaker-precompute pipeline. See the identical
# regression class in tests/test_session_pipeline.py for
# `scarecrow.__main__._count_segments`, which this mirrors.
# ---------------------------------------------------------------------------


class TestCountSegments:
    def test_plain_segment_boundary_counted(self, tmp_path: Path) -> None:
        """Baseline: a normal time-based rotation writes segment_boundary and
        is counted correctly with no on-disk audio files required."""
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(
            json.dumps({"type": "transcript", "elapsed": 1, "text": "hello"})
            + "\n"
            + json.dumps({"type": "segment_boundary", "elapsed": 900})
            + "\n",
            encoding="utf-8",
        )
        assert _count_segments(transcript) == 2

    def test_reconciles_sys_source_switch(self, tmp_path: Path) -> None:
        """A mid-session sys-source switch bumps the segment and writes
        `sys_source_changed`, never `segment_boundary` — tallying boundaries
        alone would report 1 segment, undercounting the true 2. The on-disk
        audio_seg2.wav must be picked up instead."""
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(
            json.dumps({"type": "transcript", "elapsed": 1, "text": "hello"})
            + "\n"
            + json.dumps(
                {
                    "type": "sys_source_changed",
                    "elapsed": 900,
                    "source": "user",
                    "pid": None,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (tmp_path / "audio_seg2.wav").write_bytes(b"RIFF....")

        assert _count_segments(transcript) == 2

    def test_reconciles_eventless_bump(self, tmp_path: Path) -> None:
        """An eventless segment transition is recovered from disk.

        The transcript alone cannot distinguish this from a single-segment
        session; only the on-disk audio file reveals the true count.
        """
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(
            json.dumps({"type": "transcript", "elapsed": 1, "text": "hello"}) + "\n",
            encoding="utf-8",
        )
        (tmp_path / "audio_seg2.wav").write_bytes(b"RIFF....")

        assert _count_segments(transcript) == 2

    def test_checks_sys_channel_and_flac(self, tmp_path: Path) -> None:
        """The on-disk reconciliation checks both mic and sys channels, and
        both extensions (a compressed .flac-only segment must still be
        counted)."""
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(
            json.dumps({"type": "transcript", "elapsed": 1, "text": "hello"}) + "\n",
            encoding="utf-8",
        )
        (tmp_path / "audio_sys_seg3.flac").write_bytes(b"fLaC....")

        assert _count_segments(transcript) == 3


# ---------------------------------------------------------------------------
# 13-18. has_coherent_artifacts
# ---------------------------------------------------------------------------


class TestHasCoherentArtifacts:
    def test_no_diar_sidecars_returns_false(self, tmp_path: Path) -> None:
        """No diarization sidecars → False."""
        assert has_coherent_artifacts(tmp_path, _CURRENT_MODEL) is False

    def test_matching_diar_and_emb_returns_true(self, tmp_path: Path) -> None:
        """Diarization + matching embeddings with current model → True."""
        _write_diar_sidecar(tmp_path)
        _write_emb_sidecar(tmp_path, embedding_model=_CURRENT_MODEL)
        assert has_coherent_artifacts(tmp_path, _CURRENT_MODEL) is True

    def test_diar_without_emb_returns_false(self, tmp_path: Path) -> None:
        """Diarization sidecar exists but no embeddings sidecar → False."""
        _write_diar_sidecar(tmp_path)
        assert has_coherent_artifacts(tmp_path, _CURRENT_MODEL) is False

    def test_wrong_embedding_model_returns_false(self, tmp_path: Path) -> None:
        """Embeddings sidecar exists but embedding_model is wrong → False."""
        _write_diar_sidecar(tmp_path)
        _write_emb_sidecar(tmp_path, embedding_model="some/old-model")
        assert has_coherent_artifacts(tmp_path, _CURRENT_MODEL) is False

    def test_two_segment_both_present_returns_true(self, tmp_path: Path) -> None:
        """Two-segment session with both pairs present → True."""
        for seg in (1, 2):
            _write_diar_sidecar(tmp_path, segment=seg)
            _write_emb_sidecar(tmp_path, segment=seg, embedding_model=_CURRENT_MODEL)
        assert has_coherent_artifacts(tmp_path, _CURRENT_MODEL) is True

    def test_two_segment_one_missing_emb_returns_false(self, tmp_path: Path) -> None:
        """Two-segment session with one missing embeddings sidecar → False."""
        _write_diar_sidecar(tmp_path, segment=1)
        _write_emb_sidecar(tmp_path, segment=1, embedding_model=_CURRENT_MODEL)
        _write_diar_sidecar(tmp_path, segment=2)
        # Segment 2 embeddings intentionally omitted
        assert has_coherent_artifacts(tmp_path, _CURRENT_MODEL) is False

    def test_malformed_emb_json_returns_false(self, tmp_path: Path) -> None:
        """Malformed embeddings sidecar JSON → False."""
        _write_diar_sidecar(tmp_path)
        (tmp_path / "embeddings_sys.json").write_text("{{broken", encoding="utf-8")
        assert has_coherent_artifacts(tmp_path, _CURRENT_MODEL) is False


# ---------------------------------------------------------------------------
# _audio_path_for_channel (routes through session.resolve_audio_path — INV-6)
# ---------------------------------------------------------------------------


class TestAudioPathForChannel:
    def test_ignores_stray_tmp_and_returns_wav(self, tmp_path: Path) -> None:
        """When only a .wav plus a stray .flac.tmp exist, the resolved path
        must be the .wav — never the in-progress .tmp.
        """
        (tmp_path / "audio.wav").write_bytes(b"wav-data")
        (tmp_path / "audio.flac.tmp").write_bytes(b"partial-flac-data")
        assert _audio_path_for_channel(tmp_path, "mic", 1) == tmp_path / "audio.wav"

    def test_none_when_neither_exists(self, tmp_path: Path) -> None:
        """Returns None when neither .flac nor .wav exists."""
        assert _audio_path_for_channel(tmp_path, "mic", 1) is None

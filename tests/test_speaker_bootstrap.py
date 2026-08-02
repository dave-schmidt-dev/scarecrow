"""Tests for scarecrow.speaker_bootstrap — session discovery, coherence checks,
safety renames, the precompute engine, and the label_session interactive loop.
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import ClassVar

import numpy as np
import pytest

import scarecrow.diarizer
from scarecrow.diarizer import _SEG_OVERRIDES_FILENAME
from scarecrow.speaker_bootstrap import (
    _CURRENT_MODEL,
    CalibrationReport,
    PrecomputeOutcome,
    _audio_path_for_channel,
    _count_segments,
    _inject_speakers_note_if_absent,
    _rename_to_bak,
    _restore_baks,
    collect_labeled_embeddings,
    compute_calibration,
    discover_sessions,
    has_coherent_artifacts,
    is_live_session,
    label_session,
    precompute_session,
)
from scarecrow.speaker_library import SpeakerLibrary

# ---------------------------------------------------------------------------
# Transcript / fixture helpers
# ---------------------------------------------------------------------------


def _write_transcript(session_dir: Path, events: list[dict]) -> Path:
    """Write *events* as JSONL to ``transcript.jsonl``."""
    path = session_dir / "transcript.jsonl"
    path.write_text(
        "\n".join(json.dumps(e) for e in events) + "\n",
        encoding="utf-8",
    )
    return path


def _complete_transcript(extra_events: list[dict] | None = None) -> list[dict]:
    """Return a minimal complete transcript (has ``session_end``)."""
    events: list[dict] = []
    if extra_events:
        events.extend(extra_events)
    events.append({"type": "session_end", "elapsed": 30})
    return events


def _touch_audio(session_dir: Path, filename: str = "audio.wav") -> Path:
    """Create an empty audio stub so ``_has_audio`` returns True."""
    p = session_dir / filename
    p.touch()
    return p


def _write_diar_sidecar(
    session_dir: Path,
    channel: str = "sys",
    segment: int = 1,
) -> Path:
    """Write a minimal diarization sidecar."""
    name = (
        f"diarization_{channel}.json"
        if segment == 1
        else f"diarization_{channel}_seg{segment}.json"
    )
    path = session_dir / name
    sidecar = {
        "version": 1,
        "channel": channel,
        "segment": segment,
        "model": "pyannote/speaker-diarization-3.1",
        "device": "cpu",
        "num_speakers_hint": None,
        "speaker_names": [],
        "mic_speaker": None,
        "segment_elapsed_offset": 0,
        "wall_time_seconds": 1.0,
        "segments": [{"start": 0.0, "end": 5.0, "speaker": "SPEAKER_00"}],
    }
    path.write_text(json.dumps(sidecar), encoding="utf-8")
    return path


def _write_emb_sidecar(
    session_dir: Path,
    channel: str = "sys",
    segment: int = 1,
    embedding_model: str = _CURRENT_MODEL,
) -> Path:
    """Write a minimal embeddings sidecar."""
    name = (
        f"embeddings_{channel}.json"
        if segment == 1
        else f"embeddings_{channel}_seg{segment}.json"
    )
    path = session_dir / name
    sidecar = {
        "version": 1,
        "channel": channel,
        "segment": segment,
        "model": "pyannote/speaker-diarization-3.1",
        "embedding_model": embedding_model,
        "device": "cpu",
        "labels": ["SPEAKER_00"],
        "embeddings": [[0.1] * 256],
    }
    path.write_text(json.dumps(sidecar), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Fake pipeline helpers (copied from test_diarizer.py pattern)
# ---------------------------------------------------------------------------


class _FakeSegment:
    def __init__(self, start: float, end: float) -> None:
        self.start = start
        self.end = end


class _FakeAnnotation:
    def __init__(self, tracks: list[tuple], labels: list[str]) -> None:
        self._tracks = tracks
        self._labels = labels

    def itertracks(self, yield_label: bool = True):
        return iter(self._tracks)

    def labels(self) -> list[str]:
        return list(self._labels)


class _FakeDiarizeOutput:
    def __init__(self, annotation: _FakeAnnotation, embeddings) -> None:
        self.speaker_diarization = annotation
        self.speaker_embeddings = embeddings


class _FakePipeline:
    def __init__(self, output: _FakeDiarizeOutput) -> None:
        self._output = output

    def __call__(self, path: str, **kwargs):
        return self._output

    def to(self, device):
        return self


def _make_fake_output(
    labels: list[str],
    embeddings,
    segments: list[tuple] | None = None,
) -> _FakeDiarizeOutput:
    if segments is None:
        segments = [
            (_FakeSegment(i * 10.0, i * 10.0 + 9.0), f"track{i}", lbl)
            for i, lbl in enumerate(labels)
        ]
    annotation = _FakeAnnotation(segments, labels)
    return _FakeDiarizeOutput(annotation, embeddings)


def _patch_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    session_dir: Path,
    *,
    n_segments: int = 1,
    channel: str = "sys",
    labels: list[str] | None = None,
    embeddings=None,
) -> None:
    """Wire up fake pipeline + mono-audio for diarize_session."""
    if labels is None:
        labels = ["SPEAKER_00", "SPEAKER_01"]
    if embeddings is None:
        embeddings = np.random.default_rng(42).standard_normal((len(labels), 256))

    output = _make_fake_output(labels, embeddings)
    fake_pipeline = _FakePipeline(output)

    monkeypatch.setattr(
        scarecrow.diarizer,
        "_load_pipeline",
        lambda *a, **k: (fake_pipeline, "cpu"),
    )
    monkeypatch.setattr(
        scarecrow.diarizer,
        "_prepare_mono_audio",
        lambda audio, tmp: audio,
    )

    # Create stub audio files
    for seg in range(1, n_segments + 1):
        if channel == "sys":
            if seg == 1:
                (session_dir / "audio_sys.wav").touch()
            else:
                (session_dir / f"audio_sys_seg{seg}.wav").touch()
        else:
            if seg == 1:
                (session_dir / "audio.wav").touch()
            else:
                (session_dir / f"audio_seg{seg}.wav").touch()


# ---------------------------------------------------------------------------
# 1. Empty recordings dir → []
# ---------------------------------------------------------------------------


class TestDiscoverSessionsEmpty:
    def test_empty_recordings_dir_returns_empty(self, tmp_path: Path) -> None:
        assert discover_sessions(tmp_path) == []

    def test_nonexistent_recordings_dir_returns_empty(self, tmp_path: Path) -> None:
        assert discover_sessions(tmp_path / "does_not_exist") == []


# ---------------------------------------------------------------------------
# 2. Eligible session included
# ---------------------------------------------------------------------------


class TestDiscoverSessionsEligible:
    def test_eligible_session_included(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-01_10-00-00"
        sess.mkdir()
        _write_transcript(sess, _complete_transcript())
        _touch_audio(sess)

        result = discover_sessions(tmp_path)
        assert result == [sess]

    def test_audio_sys_flac_qualifies(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-01_10-00-00"
        sess.mkdir()
        _write_transcript(sess, _complete_transcript())
        (sess / "audio_sys.flac").touch()

        result = discover_sessions(tmp_path)
        assert result == [sess]

    def test_segment_audio_qualifies(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-01_10-00-00"
        sess.mkdir()
        _write_transcript(sess, _complete_transcript())
        (sess / "audio_seg2.flac").touch()

        result = discover_sessions(tmp_path)
        assert result == [sess]


# ---------------------------------------------------------------------------
# 3. Live session excluded (no session_end)
# ---------------------------------------------------------------------------


class TestDiscoverSessionsLiveExcluded:
    def test_live_session_excluded(self, tmp_path: Path) -> None:
        """Live session (transcript present but no session_end) must be excluded."""
        sess = tmp_path / "2026-01-02_10-00-00"
        sess.mkdir()
        # No session_end event
        _write_transcript(sess, [{"type": "transcript", "text": "hello"}])
        _touch_audio(sess)

        result = discover_sessions(tmp_path)
        assert result == [], "Live sessions must never be returned by discover_sessions"

    def test_eligible_session_not_excluded(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-02_10-00-00"
        sess.mkdir()
        _write_transcript(sess, _complete_transcript())
        _touch_audio(sess)

        result = discover_sessions(tmp_path)
        assert len(result) == 1


# ---------------------------------------------------------------------------
# 4. Session missing audio → excluded
# ---------------------------------------------------------------------------


class TestDiscoverSessionsMissingAudio:
    def test_missing_audio_excluded(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-03_10-00-00"
        sess.mkdir()
        _write_transcript(sess, _complete_transcript())
        # No audio file created

        assert discover_sessions(tmp_path) == []


# ---------------------------------------------------------------------------
# 5. Session missing transcript → excluded
# ---------------------------------------------------------------------------


class TestDiscoverSessionsMissingTranscript:
    def test_missing_transcript_excluded(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-04_10-00-00"
        sess.mkdir()
        _touch_audio(sess)
        # No transcript.jsonl

        assert discover_sessions(tmp_path) == []


# ---------------------------------------------------------------------------
# 6. --since filters by date
# ---------------------------------------------------------------------------


class TestDiscoverSessionsSince:
    def _make_session(self, parent: Path, name: str) -> Path:
        d = parent / name
        d.mkdir()
        _write_transcript(d, _complete_transcript())
        _touch_audio(d)
        return d

    def test_since_excludes_older(self, tmp_path: Path) -> None:
        from datetime import date

        old = self._make_session(tmp_path, "2025-12-31_10-00-00")  # noqa: F841
        new = self._make_session(tmp_path, "2026-01-15_10-00-00")

        result = discover_sessions(tmp_path, since=date(2026, 1, 1))
        assert result == [new]

    def test_since_includes_exact_date(self, tmp_path: Path) -> None:
        from datetime import date

        exact = self._make_session(tmp_path, "2026-01-01_10-00-00")

        result = discover_sessions(tmp_path, since=date(2026, 1, 1))
        assert result == [exact]

    def test_since_none_includes_all(self, tmp_path: Path) -> None:
        old = self._make_session(tmp_path, "2025-06-01_09-00-00")
        new = self._make_session(tmp_path, "2026-01-01_10-00-00")

        result = discover_sessions(tmp_path)
        assert set(result) == {old, new}


# ---------------------------------------------------------------------------
# 7. Explicit dirs: valid included, invalid warn-and-skipped
# ---------------------------------------------------------------------------


class TestDiscoverSessionsExplicitDirs:
    def test_valid_explicit_dir_included(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-01_10-00-00"
        sess.mkdir()
        _write_transcript(sess, _complete_transcript())
        _touch_audio(sess)

        result = discover_sessions(tmp_path, explicit_dirs=[sess])
        assert result == [sess]

    def test_invalid_explicit_dir_skipped_with_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        bad = tmp_path / "not-a-session"
        bad.mkdir()
        # No transcript, no audio

        with caplog.at_level(logging.WARNING, logger="scarecrow.speaker_bootstrap"):
            result = discover_sessions(tmp_path, explicit_dirs=[bad])

        assert result == []
        assert any("skipping" in r.message.lower() for r in caplog.records)

    def test_live_explicit_dir_skipped(self, tmp_path: Path) -> None:
        sess = tmp_path / "2026-01-01_10-00-00"
        sess.mkdir()
        _write_transcript(sess, [{"type": "transcript", "text": "hi"}])
        _touch_audio(sess)

        result = discover_sessions(tmp_path, explicit_dirs=[sess])
        assert result == []


# ---------------------------------------------------------------------------
# 8. Multiple sessions sorted ascending by name
# ---------------------------------------------------------------------------


class TestDiscoverSessionsSorted:
    def test_sorted_ascending(self, tmp_path: Path) -> None:
        names = [
            "2026-03-10_10-00-00",
            "2026-01-01_09-00-00",
            "2026-06-15_14-30-00",
        ]
        for name in names:
            d = tmp_path / name
            d.mkdir()
            _write_transcript(d, _complete_transcript())
            _touch_audio(d)

        result = discover_sessions(tmp_path)
        assert [p.name for p in result] == sorted(names)


# ---------------------------------------------------------------------------
# 9-12. is_live_session
# ---------------------------------------------------------------------------


class TestIsLiveSession:
    def test_no_session_end_returns_true(self, tmp_path: Path) -> None:
        """Transcript with no session_end → True (live)."""
        _write_transcript(tmp_path, [{"type": "transcript", "text": "hello"}])
        assert is_live_session(tmp_path) is True

    def test_session_end_present_returns_false(self, tmp_path: Path) -> None:
        """Transcript with session_end → False (complete)."""
        _write_transcript(tmp_path, _complete_transcript())
        assert is_live_session(tmp_path) is False

    def test_empty_transcript_returns_true(self, tmp_path: Path) -> None:
        """Empty transcript → True (defensive: no session_end yet)."""
        (tmp_path / "transcript.jsonl").write_text("", encoding="utf-8")
        assert is_live_session(tmp_path) is True

    def test_malformed_lines_tolerated_no_session_end(self, tmp_path: Path) -> None:
        """Malformed JSON lines are skipped; valid lines still checked."""
        lines = [
            "not valid json\n",
            '{"type": "transcript", "text": "hi"}\n',
            "{{broken}}\n",
        ]
        (tmp_path / "transcript.jsonl").write_text("".join(lines), encoding="utf-8")
        assert is_live_session(tmp_path) is True

    def test_malformed_lines_tolerated_with_session_end(self, tmp_path: Path) -> None:
        """Malformed lines before session_end don't prevent detection."""
        lines = [
            "not valid json\n",
            '{"type": "session_end", "elapsed": 30}\n',
        ]
        (tmp_path / "transcript.jsonl").write_text("".join(lines), encoding="utf-8")
        assert is_live_session(tmp_path) is False

    def test_no_transcript_file_returns_true(self, tmp_path: Path) -> None:
        """Missing transcript.jsonl treated as live."""
        assert is_live_session(tmp_path) is True


# ---------------------------------------------------------------------------
# _count_segments: a mid-session sys-source switch, input-device switch, or
# silent sys-focus-failure bump advances `app.py`'s live `_current_segment`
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
        """A failed sys-focus tap rebuild recovers onto a fresh segment
        without writing any transcript event at all. The transcript alone
        cannot distinguish this from a single-segment session; only the
        on-disk audio file reveals the true count."""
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
# 19. Successful precompute — new sidecars written, old ones backed up
# ---------------------------------------------------------------------------


class TestPrecomputeSuccessful:
    _SPEAKERS_EVENTS: ClassVar[list[dict]] = [
        {"type": "note", "tag": "SPEAKERS", "text": "sys:Mike,Justin"}
    ]

    def test_produces_sidecars_and_bak_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Successful precompute writes new sidecars; old ones renamed to .bak."""
        # Pre-existing (stale) sidecars
        old_diar = _write_diar_sidecar(tmp_path)
        old_emb = _write_emb_sidecar(tmp_path, embedding_model="old/model")

        _write_transcript(tmp_path, _complete_transcript(self._SPEAKERS_EVENTS))
        _patch_pipeline(monkeypatch, tmp_path)

        result = precompute_session(tmp_path)

        assert result.outcome == PrecomputeOutcome.DONE

        # New sidecars exist
        assert (tmp_path / "diarization_sys.json").exists()
        assert (tmp_path / "embeddings_sys.json").exists()

        # Old sidecars renamed to .bak (left in place)
        assert (tmp_path / (old_diar.name + ".pre-voiceprint.bak")).exists()
        assert (tmp_path / (old_emb.name + ".pre-voiceprint.bak")).exists()

        # Old names (without .bak) now point to the new files
        assert (tmp_path / "diarization_sys.json").exists()


# ---------------------------------------------------------------------------
# 20. Skip-if-done: coherent pair → skipped, pipeline never called
# ---------------------------------------------------------------------------


class TestPrecomputeSkipIfDone:
    def test_coherent_session_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Coherent existing sidecars → skipped; pipeline must not be called."""
        _write_diar_sidecar(tmp_path)
        _write_emb_sidecar(tmp_path, embedding_model=_CURRENT_MODEL)
        _write_transcript(tmp_path, _complete_transcript())
        _touch_audio(tmp_path)

        # Patching _load_pipeline to raise proves it was never invoked
        monkeypatch.setattr(
            scarecrow.diarizer,
            "_load_pipeline",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("pipeline called")),
        )

        result = precompute_session(tmp_path)
        assert result.outcome == PrecomputeOutcome.SKIPPED


# ---------------------------------------------------------------------------
# 21. --force bypasses skip
# ---------------------------------------------------------------------------


class TestPrecomputeForce:
    def test_force_runs_despite_coherent_artifacts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """force=True must bypass the skip-if-done check."""
        _write_diar_sidecar(tmp_path)
        _write_emb_sidecar(tmp_path, embedding_model=_CURRENT_MODEL)
        _write_transcript(
            tmp_path,
            _complete_transcript(
                [{"type": "note", "tag": "SPEAKERS", "text": "sys:Mike"}]
            ),
        )
        _patch_pipeline(monkeypatch, tmp_path, labels=["SPEAKER_00"])

        result = precompute_session(tmp_path, force=True)
        assert result.outcome == PrecomputeOutcome.DONE


# ---------------------------------------------------------------------------
# 22. Fail-and-restore
# ---------------------------------------------------------------------------


class TestPrecomputeFailAndRestore:
    def test_diarize_raises_restores_baks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When diarize_session raises, .bak files are restored."""
        old_diar = _write_diar_sidecar(tmp_path)
        old_emb = _write_emb_sidecar(tmp_path, embedding_model="old/model")

        _write_transcript(tmp_path, _complete_transcript())
        _touch_audio(tmp_path)

        def _raise(*a, **k):
            raise RuntimeError("boom")

        monkeypatch.setattr(scarecrow.diarizer, "_load_pipeline", _raise)

        result = precompute_session(tmp_path)

        assert result.outcome == PrecomputeOutcome.FAILED

        # Original files restored
        assert old_diar.exists(), "diarization sidecar should be restored"
        assert old_emb.exists(), "embeddings sidecar should be restored"

        # Bak files must be gone (consumed by restore)
        bak_diar = tmp_path / (old_diar.name + ".pre-voiceprint.bak")
        bak_emb = tmp_path / (old_emb.name + ".pre-voiceprint.bak")
        assert not bak_diar.exists()
        assert not bak_emb.exists()

    def test_diarize_returns_false_restores_baks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When diarize_session returns False, .bak files are also restored.

        B1 proof: patch target is scarecrow.speaker_bootstrap.diarize_session
        (module-top import), NOT scarecrow.diarizer.diarize_session.  If the
        restore logic were removed from precompute_session, old_diar.exists()
        would fail because the .bak would not be moved back.
        """
        import scarecrow.speaker_bootstrap

        old_diar = _write_diar_sidecar(tmp_path)

        _write_transcript(tmp_path, _complete_transcript())
        _touch_audio(tmp_path)

        monkeypatch.setattr(
            scarecrow.speaker_bootstrap,
            "diarize_session",
            lambda *a, **k: False,
        )

        result = precompute_session(tmp_path)
        assert result.outcome == PrecomputeOutcome.FAILED

        # Bak consumed (restored back to orig): proves the restore branch ran.
        assert old_diar.exists(), "diarize_session=False must trigger bak restore"
        bak = tmp_path / (old_diar.name + ".pre-voiceprint.bak")
        assert not bak.exists(), ".bak must be consumed (renamed back) on restore"


# ---------------------------------------------------------------------------
# 23. Note-less session: synthetic note injected
# ---------------------------------------------------------------------------


class TestPrecomputeNotelessSession:
    def test_noteless_session_precomputes_via_injection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No SPEAKERS event in transcript → synthetic empty note injected, succeeds."""
        # No SPEAKERS note anywhere in transcript
        _write_transcript(
            tmp_path,
            [
                {"type": "transcript", "text": "hello"},
                {"type": "session_end", "elapsed": 30},
            ],
        )
        # sys audio present → channel auto-picked as sys
        _patch_pipeline(monkeypatch, tmp_path)

        result = precompute_session(tmp_path)

        assert result.outcome == PrecomputeOutcome.DONE

        # Verify diarization sidecar was written and used empty speaker_names
        diar_path = tmp_path / "diarization_sys.json"
        assert diar_path.exists()
        data = json.loads(diar_path.read_text(encoding="utf-8"))
        assert data["speaker_names"] == []

    def test_injection_does_not_persist_to_transcript(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """transcript.jsonl must not be modified by the synthetic note injection."""
        original_events = [
            {"type": "transcript", "text": "hi"},
            {"type": "session_end", "elapsed": 30},
        ]
        _write_transcript(tmp_path, original_events)
        _patch_pipeline(monkeypatch, tmp_path)

        precompute_session(tmp_path)

        transcript = tmp_path / "transcript.jsonl"
        raw_lines = [
            ln
            for ln in transcript.read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        parsed = [json.loads(ln) for ln in raw_lines]
        # Original events unchanged — no synthetic note persisted
        assert all(
            not (e.get("type") == "note" and e.get("tag") == "SPEAKERS") for e in parsed
        ), "Synthetic SPEAKERS note must NOT be written back to transcript.jsonl"

    def test_existing_speakers_note_used_as_is(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Sessions with a real SPEAKERS note preserve the original intent."""
        events = _complete_transcript(
            [{"type": "note", "tag": "SPEAKERS", "text": "sys:Alice"}]
        )
        result = _inject_speakers_note_if_absent(events)
        # Should return same list (identity or equal content, still with original note)
        speakers_notes = [
            e for e in result if e.get("type") == "note" and e.get("tag") == "SPEAKERS"
        ]
        assert len(speakers_notes) == 1
        assert speakers_notes[0]["text"] == "sys:Alice"


# ---------------------------------------------------------------------------
# 24. Per-session error isolation in batch
# ---------------------------------------------------------------------------


class TestPrecomputeBatchIsolation:
    def test_middle_failure_does_not_stop_batch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """3 sessions: session 2 fails → sessions 1 and 3 still complete."""
        sessions = []
        for i in range(1, 4):
            d = tmp_path / f"2026-0{i}-01_10-00-00"
            d.mkdir()
            _write_transcript(
                d,
                _complete_transcript(
                    [{"type": "note", "tag": "SPEAKERS", "text": "sys:Dave"}]
                ),
            )
            sessions.append(d)

        # Patch pipeline to work for sessions 1 and 3, raise for session 2
        call_count = {"n": 0}

        def _selective_pipeline(*a, **k):
            call_count["n"] += 1
            if call_count["n"] == 2:
                raise RuntimeError("simulated failure on session 2")
            labels = ["SPEAKER_00"]
            emb = np.random.default_rng(0).standard_normal((1, 256))
            output = _make_fake_output(labels, emb)
            return _FakePipeline(output), "cpu"

        monkeypatch.setattr(scarecrow.diarizer, "_load_pipeline", _selective_pipeline)
        monkeypatch.setattr(
            scarecrow.diarizer,
            "_prepare_mono_audio",
            lambda audio, tmp: audio,
        )

        # Create audio stubs for all 3 sessions
        for d in sessions:
            (d / "audio_sys.wav").touch()

        outcomes: list[PrecomputeOutcome] = []
        for d in sessions:
            try:
                r = precompute_session(d)
                outcomes.append(r.outcome)
            except Exception:
                outcomes.append(PrecomputeOutcome.FAILED)

        assert outcomes[0] == PrecomputeOutcome.DONE, "Session 1 should succeed"
        assert outcomes[1] == PrecomputeOutcome.FAILED, "Session 2 should fail"
        assert outcomes[2] == PrecomputeOutcome.DONE, "Session 3 should succeed"

        done_count = outcomes.count(PrecomputeOutcome.DONE)
        fail_count = outcomes.count(PrecomputeOutcome.FAILED)
        assert done_count == 2
        assert fail_count == 1


# ---------------------------------------------------------------------------
# _inject_speakers_note_if_absent unit tests
# ---------------------------------------------------------------------------


class TestInjectSpeakersNoteIfAbsent:
    def test_injects_when_absent(self) -> None:
        events = [{"type": "transcript", "text": "hi"}]
        result = _inject_speakers_note_if_absent(events)
        assert result[0] == {"type": "note", "tag": "SPEAKERS", "text": ""}
        assert result[1:] == events

    def test_no_injection_when_note_present(self) -> None:
        events = [
            {"type": "note", "tag": "SPEAKERS", "text": "sys:Dave"},
            {"type": "transcript", "text": "hi"},
        ]
        result = _inject_speakers_note_if_absent(events)
        assert result is events  # same object — no copy made

    def test_empty_events_injects(self) -> None:
        result = _inject_speakers_note_if_absent([])
        assert len(result) == 1
        assert result[0]["tag"] == "SPEAKERS"

    def test_does_not_mutate_original_list(self) -> None:
        events = [{"type": "transcript", "text": "hi"}]
        _inject_speakers_note_if_absent(events)
        assert len(events) == 1  # original unmodified


# ---------------------------------------------------------------------------
# Safety-rename / restore helpers
# ---------------------------------------------------------------------------


class TestSafetyRenames:
    def test_rename_to_bak_leaves_bak_files(self, tmp_path: Path) -> None:
        diar = _write_diar_sidecar(tmp_path)
        emb = _write_emb_sidecar(tmp_path)

        renames, skipped = _rename_to_bak(tmp_path)

        assert not diar.exists()
        assert not emb.exists()
        assert (tmp_path / (diar.name + ".pre-voiceprint.bak")).exists()
        assert (tmp_path / (emb.name + ".pre-voiceprint.bak")).exists()
        assert len(renames) == 2
        assert skipped == []

    def test_rename_skips_when_bak_already_exists(self, tmp_path: Path) -> None:
        diar = _write_diar_sidecar(tmp_path)
        # Pre-existing stale .bak from a previous failed run
        bak = tmp_path / (diar.name + ".pre-voiceprint.bak")
        bak.write_text("{}", encoding="utf-8")

        renames, skipped = _rename_to_bak(tmp_path)

        # Live file is archived to a fresh .bak.2 name — not skipped
        bak2 = tmp_path / (diar.name + ".pre-voiceprint.bak.2")
        assert not diar.exists(), "live file must be moved out of glob namespace"
        assert bak2.exists(), "live file must be archived to .bak.2"
        assert bak.exists(), "stale .bak must be preserved untouched"
        assert bak.read_text(encoding="utf-8") == "{}", "stale .bak content unchanged"
        assert len(renames) == 1
        assert renames[0] == (diar, bak2)
        assert skipped == []

    def test_restore_baks_brings_back_originals(self, tmp_path: Path) -> None:
        diar = _write_diar_sidecar(tmp_path)
        renames, _ = _rename_to_bak(tmp_path)

        assert not diar.exists()
        _restore_baks(renames)
        assert diar.exists()

    def test_restore_unlinks_new_sidecar_before_restore(self, tmp_path: Path) -> None:
        """If a new sidecar was written by the failed run, it must be removed first."""
        diar = _write_diar_sidecar(tmp_path)
        renames, _ = _rename_to_bak(tmp_path)

        # Simulate a partially-written new sidecar with different content
        diar.write_text('{"version": 99}', encoding="utf-8")

        _restore_baks(renames)

        # The original (pre-rename) content is restored
        data = json.loads(diar.read_text(encoding="utf-8"))
        assert data["version"] == 1  # from _write_diar_sidecar, not the fake above

    def test_bak_collision_no_data_loss(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """B2 proof: when a stale .bak exists, the live sidecar is archived to a
        fresh .bak.N name so no data is lost, and precompute still proceeds.
        """

        # Pre-existing sidecar AND its .bak (simulates a previous failed run)
        diar = _write_diar_sidecar(tmp_path)
        bak = tmp_path / (diar.name + ".pre-voiceprint.bak")
        bak.write_text("{}", encoding="utf-8")

        _write_transcript(
            tmp_path,
            _complete_transcript(
                [{"type": "note", "tag": "SPEAKERS", "text": "sys:Dave"}]
            ),
        )
        _patch_pipeline(monkeypatch, tmp_path, labels=["SPEAKER_00"])

        result = precompute_session(tmp_path)

        # (1) Stale .bak unchanged on disk
        assert bak.exists(), "pre-existing .bak must not be clobbered"
        assert bak.read_text(encoding="utf-8") == "{}", ".bak content must be preserved"

        # (2) Live sidecar was archived to .bak.2 (not lost)
        bak2 = tmp_path / (diar.name + ".pre-voiceprint.bak.2")
        assert bak2.exists(), "live sidecar must be archived to .bak.2, not discarded"

        # (3) precompute still proceeds (does not abort because of the collision)
        assert result.outcome == PrecomputeOutcome.DONE, (
            "Bak collision must not abort precompute"
        )


# ---------------------------------------------------------------------------
# Force-retry with stale .bak — prior good diarization must survive
# ---------------------------------------------------------------------------


class TestForceRetryPreservesGoodDiarization:
    """Bug fix: force-retry failure must not destroy the prior good sidecars.

    Two wipe layers exist:
      Layer 1 — precompute_session's _cleanup_new_sidecars (returns-False path)
      Layer 2 — diarize_session's internal _cleanup_diarization_files (raises path)

    The fix moves the live sidecar to a .bak.N name before diarization so it
    falls outside both glob patterns and survives regardless of which layer fires.
    """

    def _make_session(self, tmp_path: Path) -> tuple[Path, Path, Path, str, str]:
        """Write good sidecars + stale .bak + minimal transcript/audio."""
        diar = _write_diar_sidecar(tmp_path)
        emb = _write_emb_sidecar(tmp_path, embedding_model=_CURRENT_MODEL)
        stale_bak = tmp_path / (diar.name + ".pre-voiceprint.bak")
        stale_bak.write_text("{}", encoding="utf-8")
        diar_content = diar.read_text(encoding="utf-8")
        emb_content = emb.read_text(encoding="utf-8")
        _write_transcript(
            tmp_path,
            _complete_transcript(
                [{"type": "note", "tag": "SPEAKERS", "text": "sys:Dave"}]
            ),
        )
        (tmp_path / "audio_sys.wav").touch()
        return diar, emb, stale_bak, diar_content, emb_content

    def test_case_a_diarize_returns_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Layer 1: good sidecars survive when diarize_session returns False."""
        import scarecrow.speaker_bootstrap

        diar, emb, stale_bak, diar_content, emb_content = self._make_session(tmp_path)

        monkeypatch.setattr(
            scarecrow.speaker_bootstrap,
            "diarize_session",
            lambda *a, **k: False,
        )

        result = precompute_session(tmp_path, force=True)

        assert result.outcome == PrecomputeOutcome.FAILED
        assert diar.exists(), "good diarization sidecar must be restored"
        assert emb.exists(), "good embeddings sidecar must be restored"
        assert diar.read_text(encoding="utf-8") == diar_content, (
            "diarization content unchanged"
        )
        assert emb.read_text(encoding="utf-8") == emb_content, (
            "embeddings content unchanged"
        )
        assert has_coherent_artifacts(tmp_path, _CURRENT_MODEL), (
            "session must not be re-queued"
        )
        assert stale_bak.read_text(encoding="utf-8") == "{}", (
            "stale .bak must be untouched"
        )

    def test_case_b_diarize_cleans_up_then_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Layer 2: good sidecars survive when diarize_session wipes then raises."""
        import scarecrow.speaker_bootstrap

        diar, emb, stale_bak, diar_content, emb_content = self._make_session(tmp_path)

        def _wipe_and_raise(session_dir, *a, **k):
            scarecrow.diarizer._cleanup_diarization_files(session_dir)
            raise RuntimeError("diarizer internal failure")

        monkeypatch.setattr(
            scarecrow.speaker_bootstrap,
            "diarize_session",
            _wipe_and_raise,
        )

        result = precompute_session(tmp_path, force=True)

        assert result.outcome == PrecomputeOutcome.FAILED
        assert diar.exists(), "good diarization sidecar must be restored"
        assert emb.exists(), "good embeddings sidecar must be restored"
        assert diar.read_text(encoding="utf-8") == diar_content, (
            "diarization content unchanged"
        )
        assert emb.read_text(encoding="utf-8") == emb_content, (
            "embeddings content unchanged"
        )
        assert has_coherent_artifacts(tmp_path, _CURRENT_MODEL), (
            "session must not be re-queued"
        )
        assert stale_bak.read_text(encoding="utf-8") == "{}", (
            "stale .bak must be untouched"
        )


# ---------------------------------------------------------------------------
# label_session test helpers
# ---------------------------------------------------------------------------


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


def _make_library(tmp_path: Path) -> SpeakerLibrary:
    """Return a fresh empty SpeakerLibrary backed by *tmp_path*."""
    lib_path = tmp_path / "known_speakers.json"
    return SpeakerLibrary.load(lib_path)


def _write_label_fixture(
    session_dir: Path,
    *,
    channel: str = "sys",
    n_segments: int = 1,
    labels_per_seg: list[list[str]] | None = None,
    mic_speaker: str | None = None,
    speaker_names: list[str] | None = None,
    emb_duration_s: float = 10.0,
) -> None:
    """Write diarization + embeddings sidecars for a label_session fixture.

    Each cluster gets a non-zero random embedding (seeded by label+seg for
    reproducibility) and ``emb_duration_s`` speaking duration.

    Args:
        session_dir: Target session directory.
        channel: Audio channel (``"sys"`` or ``"mic"``).
        n_segments: Number of segments.
        labels_per_seg: Per-segment cluster label lists.  Defaults to
            ``[["SPEAKER_00", "SPEAKER_01"]]`` per segment.
        mic_speaker: Value for ``mic_speaker`` in the sidecar.
        speaker_names: Legacy ``speaker_names`` hint list.
        emb_duration_s: Duration (seconds) to assign each cluster.
    """
    if labels_per_seg is None:
        labels_per_seg = [["SPEAKER_00", "SPEAKER_01"]] * n_segments

    for seg_idx, labels in enumerate(labels_per_seg, 1):
        # Diarization sidecar
        diar_segs = []
        t = 0.0
        for lbl in labels:
            diar_segs.append({"start": t, "end": t + emb_duration_s, "speaker": lbl})
            t += emb_duration_s + 1.0

        if seg_idx == 1:
            diar_name = f"diarization_{channel}.json"
            emb_name = f"embeddings_{channel}.json"
        else:
            diar_name = f"diarization_{channel}_seg{seg_idx}.json"
            emb_name = f"embeddings_{channel}_seg{seg_idx}.json"

        sidecar: dict = {
            "version": 1,
            "channel": channel,
            "segment": seg_idx,
            "model": "pyannote/speaker-diarization-3.1",
            "device": "cpu",
            "num_speakers_hint": None,
            "speaker_names": speaker_names or [],
            "mic_speaker": mic_speaker,
            "segment_elapsed_offset": (seg_idx - 1) * 120,
            "wall_time_seconds": 1.0,
            "segments": diar_segs,
        }
        (session_dir / diar_name).write_text(json.dumps(sidecar), encoding="utf-8")

        # Embeddings sidecar — one non-zero row per label
        rng = np.random.default_rng(seg_idx * 100)
        embeddings = rng.standard_normal((len(labels), 256)).tolist()
        emb_sidecar: dict = {
            "version": 1,
            "channel": channel,
            "segment": seg_idx,
            "model": "pyannote/speaker-diarization-3.1",
            "embedding_model": _CURRENT_MODEL,
            "device": "cpu",
            "labels": labels,
            "embeddings": embeddings,
        }
        (session_dir / emb_name).write_text(json.dumps(emb_sidecar), encoding="utf-8")

    # Minimal complete transcript — include segment_boundary events so
    # _count_segments returns the correct n_segments value.
    events: list[dict] = []
    for seg_idx in range(1, n_segments + 1):
        offset = (seg_idx - 1) * 120
        if seg_idx > 1:
            events.append(
                {
                    "type": "segment_boundary",
                    "segment": seg_idx,
                    "elapsed": offset,
                }
            )
        events.append(
            {
                "type": "transcript",
                "elapsed": offset + 2,
                "text": f"hello from segment {seg_idx}",
                "source": channel,
            }
        )
    events.append({"type": "session_end", "elapsed": n_segments * 120})
    (session_dir / "transcript.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\n",
        encoding="utf-8",
    )


def _provenance(session_dir: Path) -> dict:
    """Load and return the speakers_segments.json content."""
    p = session_dir / _SEG_OVERRIDES_FILENAME
    return json.loads(p.read_text(encoding="utf-8"))


def _flat_overrides(session_dir: Path) -> dict | None:
    """Load speakers.json mappings or return None if absent."""
    p = session_dir / "speakers.json"
    if not p.exists():
        return None
    data = json.loads(p.read_text(encoding="utf-8"))
    return data.get("mappings")


# ---------------------------------------------------------------------------
# TestLabelLoop — 11 required cases
# ---------------------------------------------------------------------------


class TestLabelLoop:
    """Unit tests for label_session interactive loop (Task 4.1)."""

    # ------------------------------------------------------------------ #
    # 1. Accept suggestion — mic_speaker prefilled → Enter → admission    #
    # ------------------------------------------------------------------ #

    def test_accept_suggestion_mic_prefill(self, tmp_path: Path) -> None:
        """mic_speaker prefilled → user hits Enter → admission succeeds;
        both speakers.json and speakers_segments.json written."""
        session_dir = tmp_path / "2026-01-01_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="mic",
            labels_per_seg=[["SPEAKER_00"]],
            mic_speaker="Dave",
        )
        lib = _make_library(tmp_path)
        inp = _ScriptedInput(["y", ""])  # batch-accept Y, then no manual pairs
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        assert result.flat_speakers_json == {"SPEAKER_00": "Dave"}
        assert result.segments_provenance == {"1": {"SPEAKER_00": "Dave"}}
        assert len(result.admitted_samples) == 1
        assert result.conflict_warnings == []
        prov = _provenance(session_dir)
        assert prov["version"] == 1
        assert prov["segments"]["1"]["SPEAKER_00"] == "Dave"
        assert _flat_overrides(session_dir) == {"SPEAKER_00": "Dave"}

    # ------------------------------------------------------------------ #
    # 2. Correct via typed name                                            #
    # ------------------------------------------------------------------ #

    def test_correct_via_typed_name(self, tmp_path: Path) -> None:
        """Suggestion present but user types a different name → typed wins."""
        session_dir = tmp_path / "2026-01-02_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="mic",
            labels_per_seg=[["SPEAKER_00"]],
            mic_speaker="Dave",
        )
        lib = _make_library(tmp_path)
        # Decline batch-accept, then type a different name
        inp = _ScriptedInput(["n", "Alice"])
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        assert result.flat_speakers_json == {"SPEAKER_00": "Alice"}
        assert result.segments_provenance["1"]["SPEAKER_00"] == "Alice"
        assert len(result.admitted_samples) == 1

    # ------------------------------------------------------------------ #
    # 3. Skip cluster                                                      #
    # ------------------------------------------------------------------ #

    def test_skip_cluster(self, tmp_path: Path) -> None:
        """'s' → no label, no admit, cluster recorded in skipped_clusters."""
        session_dir = tmp_path / "2026-01-03_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00"]],
        )
        lib = _make_library(tmp_path)
        # No batch-eligible suggestions; skip manually
        inp = _ScriptedInput(["s"])
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        assert result.skipped_clusters == [(1, "SPEAKER_00")]
        assert result.admitted_samples == []
        assert result.flat_speakers_json == {}
        # Provenance sidecar still written (empty decisions)
        prov = _provenance(session_dir)
        assert prov["version"] == 1
        assert prov["segments"] == {}

    # ------------------------------------------------------------------ #
    # 4. Play invoked → play_fn called with correct args                  #
    # ------------------------------------------------------------------ #

    def test_auto_play_on_cluster_entry(self, tmp_path: Path) -> None:
        """Snippet auto-plays once per cluster without the user typing 'p'."""
        session_dir = tmp_path / "2026-01-04_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00"]],
            emb_duration_s=12.0,
        )
        (session_dir / "audio_sys.wav").touch()

        play_calls: list[tuple] = []

        def _stub_play(path: Path, start: float, duration: float) -> None:
            play_calls.append((path, start, duration))

        lib = _make_library(tmp_path)
        # User just types the name — no 'p' — auto-play must still fire.
        inp = _ScriptedInput(["Mike"])
        out = _CapturedOutput()

        result = label_session(
            session_dir, lib, input_fn=inp, output_fn=out, play_fn=_stub_play
        )

        assert len(play_calls) == 1, "auto-play did not fire"
        _, start, dur = play_calls[0]
        assert start == pytest.approx(0.0)
        assert dur == pytest.approx(12.0)
        assert result.flat_speakers_json == {"SPEAKER_00": "Mike"}

    def test_explicit_p_replays_snippet(self, tmp_path: Path) -> None:
        """'p' at the prompt replays the snippet after the auto-play already ran."""
        session_dir = tmp_path / "2026-01-04b_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00"]],
            emb_duration_s=12.0,
        )
        (session_dir / "audio_sys.wav").touch()

        play_calls: list[tuple] = []

        def _stub_play(path: Path, start: float, duration: float) -> None:
            play_calls.append((path, start, duration))

        lib = _make_library(tmp_path)
        # Auto-play fires once; user presses 'p' to replay; then types name.
        inp = _ScriptedInput(["p", "Mike"])
        out = _CapturedOutput()

        label_session(session_dir, lib, input_fn=inp, output_fn=out, play_fn=_stub_play)

        assert len(play_calls) == 2, "expected auto-play + explicit replay"

    # ------------------------------------------------------------------ #
    # 5. EOF mid-loop → partial results saved gracefully                  #
    # ------------------------------------------------------------------ #

    def test_eof_mid_loop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """EOFError mid-loop → partial results saved; function returns."""
        session_dir = tmp_path / "2026-01-05_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00", "SPEAKER_01"]],
        )
        lib = _make_library(tmp_path)
        # Answer first cluster (SPEAKER_00), then EOF before SPEAKER_01
        # No batch-eligible → goes straight to per-cluster loop
        inp = _ScriptedInput(["Mike"])  # Only one answer; second raises EOFError
        out = _CapturedOutput()

        # commit() (Task 3.1) reloads a fresh instance before saving, so the
        # patch must be class-level to observe the save that actually runs.
        save_called: list[bool] = []
        monkeypatch.setattr(
            SpeakerLibrary, "save", lambda self: save_called.append(True)
        )

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        # First cluster labeled, second never reached
        assert result.segments_provenance.get("1", {}).get("SPEAKER_00") == "Mike"
        assert "SPEAKER_01" not in result.segments_provenance.get("1", {})
        # Provenance sidecar was written despite incomplete labeling
        assert (session_dir / _SEG_OVERRIDES_FILENAME).exists()
        # library.save() must be called even on partial/EOF exit
        assert save_called, "library.save() was not called on EOF exit"

    # ------------------------------------------------------------------ #
    # 5b. Quit records current cluster as skipped                         #
    # ------------------------------------------------------------------ #

    def test_quit_records_current_cluster_as_skipped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """User types 'q' on first cluster → that cluster in skipped_clusters;
        speakers_segments.json written; library.save() called."""
        session_dir = tmp_path / "2026-01-05b_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00", "SPEAKER_01"]],
        )
        lib = _make_library(tmp_path)
        # Quit immediately on first cluster (SPEAKER_00)
        inp = _ScriptedInput(["q"])
        out = _CapturedOutput()

        # commit() (Task 3.1) reloads a fresh instance before saving, so the
        # patch must be class-level to observe the save that actually runs.
        save_called: list[bool] = []
        monkeypatch.setattr(
            SpeakerLibrary, "save", lambda self: save_called.append(True)
        )

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        # The cluster the user quit ON must appear in skipped_clusters
        assert (1, "SPEAKER_00") in result.skipped_clusters, (
            "quit cluster not recorded in skipped_clusters"
        )
        # The second cluster was never reached — not silently added to skipped
        assert (1, "SPEAKER_01") not in result.skipped_clusters
        # Provenance sidecar written despite quit
        assert (session_dir / _SEG_OVERRIDES_FILENAME).exists()
        # library.save() must be called even on quit
        assert save_called, "library.save() was not called on quit"
        # quit_requested must propagate so --all-pending breaks the outer loop
        assert result.quit_requested, (
            "quit_requested flag not set — batch driver won't stop"
        )

    # ------------------------------------------------------------------ #
    # 5c. Ctrl-C (KeyboardInterrupt) at per-cluster prompt → graceful     #
    # ------------------------------------------------------------------ #

    def test_keyboard_interrupt_graceful_exit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """KeyboardInterrupt mid-loop → partial results saved, no traceback
        propagated; the cluster Ctrl-C was raised on is recorded as skipped.
        """
        session_dir = tmp_path / "2026-01-05c_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00", "SPEAKER_01"]],
        )
        lib = _make_library(tmp_path)

        class _CtrlCInput:
            """Answer first cluster, raise KeyboardInterrupt on second."""

            def __init__(self) -> None:
                self.calls = 0

            def __call__(self, prompt: str = "") -> str:
                self.calls += 1
                if self.calls == 1:
                    return "Mike"
                raise KeyboardInterrupt

        inp = _CtrlCInput()
        out = _CapturedOutput()

        # commit() (Task 3.1) reloads a fresh instance before saving, so the
        # patch must be class-level to observe the save that actually runs.
        save_called: list[bool] = []
        monkeypatch.setattr(
            SpeakerLibrary, "save", lambda self: save_called.append(True)
        )

        # Must not raise — KeyboardInterrupt should be caught and converted to
        # the same graceful-quit path as 'q' / EOFError.
        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        # First cluster labeled, second never decided
        assert result.segments_provenance.get("1", {}).get("SPEAKER_00") == "Mike"
        assert "SPEAKER_01" not in result.segments_provenance.get("1", {})
        # Cluster Ctrl-C was raised on appears in skipped_clusters
        assert (1, "SPEAKER_01") in result.skipped_clusters, (
            "Ctrl-C cluster not recorded in skipped_clusters"
        )
        # Provenance sidecar written, library saved
        assert (session_dir / _SEG_OVERRIDES_FILENAME).exists()
        assert save_called, "library.save() was not called on KeyboardInterrupt"
        # quit_requested propagates so --all-pending breaks the outer loop
        assert result.quit_requested, (
            "quit_requested flag not set on Ctrl-C — batch driver won't stop"
        )

    # ------------------------------------------------------------------ #
    # 6. Multi-segment conflict warning                                    #
    # ------------------------------------------------------------------ #

    def test_multi_segment_conflict_warning(self, tmp_path: Path) -> None:
        """SPEAKER_00 labeled differently in seg1 vs seg2 → conflict_warnings
        non-empty; flat speakers.json contains neither; speakers_segments.json
        contains both per-segment decisions."""
        session_dir = tmp_path / "2026-01-06_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            n_segments=2,
            labels_per_seg=[["SPEAKER_00"], ["SPEAKER_00"]],
        )
        lib = _make_library(tmp_path)
        # No batch suggestions (library empty + sys channel, no mic_speaker)
        # Per-cluster: seg1/SPEAKER_00 → "Mike", seg2/SPEAKER_00 → "Justin"
        inp = _ScriptedInput(["Mike", "Justin"])
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        assert len(result.conflict_warnings) == 1
        assert "SPEAKER_00" in result.conflict_warnings[0]
        assert result.flat_speakers_json == {}
        assert _flat_overrides(session_dir) is None
        prov = _provenance(session_dir)
        assert prov["segments"]["1"]["SPEAKER_00"] == "Mike"
        assert prov["segments"]["2"]["SPEAKER_00"] == "Justin"

    # ------------------------------------------------------------------ #
    # 7. Multi-segment consistent → flat speakers.json written            #
    # ------------------------------------------------------------------ #

    def test_multi_segment_consistent(self, tmp_path: Path) -> None:
        """Same cluster, same name in seg1 and seg2 → flat speakers.json."""
        session_dir = tmp_path / "2026-01-07_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            n_segments=2,
            labels_per_seg=[["SPEAKER_00"], ["SPEAKER_00"]],
        )
        lib = _make_library(tmp_path)
        inp = _ScriptedInput(["Mike", "Mike"])
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        assert result.conflict_warnings == []
        assert result.flat_speakers_json == {"SPEAKER_00": "Mike"}
        assert _flat_overrides(session_dir) == {"SPEAKER_00": "Mike"}

    # ------------------------------------------------------------------ #
    # 8. Provenance sidecar written — shape check                         #
    # ------------------------------------------------------------------ #

    def test_provenance_sidecar_shape(self, tmp_path: Path) -> None:
        """Every test scenario: speakers_segments.json exists with correct shape."""
        session_dir = tmp_path / "2026-01-08_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00", "SPEAKER_01"]],
        )
        lib = _make_library(tmp_path)
        inp = _ScriptedInput(["Alice", "Bob"])
        out = _CapturedOutput()

        label_session(session_dir, lib, input_fn=inp, output_fn=out)

        prov = _provenance(session_dir)
        assert prov["version"] == 1
        assert "segments" in prov
        seg1 = prov["segments"]["1"]
        assert seg1["SPEAKER_00"] == "Alice"
        assert seg1["SPEAKER_01"] == "Bob"

    # ------------------------------------------------------------------ #
    # 9. Library admission gated on duration                               #
    # ------------------------------------------------------------------ #

    def test_library_admission_gated_duration(self, tmp_path: Path) -> None:
        """duration < 5s → library.admit returns ok=False; provenance still
        records the label decision (decision is durable)."""
        session_dir = tmp_path / "2026-01-09_10-00-00"
        session_dir.mkdir()
        # 3-second cluster — below the 5s gate
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00"]],
            emb_duration_s=3.0,
        )
        lib = _make_library(tmp_path)
        inp = _ScriptedInput(["Mike"])
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        # Decision is recorded in provenance
        assert result.segments_provenance["1"]["SPEAKER_00"] == "Mike"
        # But no sample admitted (gate rejected)
        assert result.admitted_samples == []
        # Flat speakers.json still written (consistency rule applies)
        assert result.flat_speakers_json == {"SPEAKER_00": "Mike"}

    # ------------------------------------------------------------------ #
    # 10. Batch-accept happy path                                          #
    # ------------------------------------------------------------------ #

    def test_batch_accept_happy_path(self, tmp_path: Path) -> None:
        """3 high-confidence library matches → Y at prompt → all admitted."""
        session_dir = tmp_path / "2026-01-10_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00", "SPEAKER_01", "SPEAKER_02"]],
            emb_duration_s=10.0,
        )

        # Pre-seed the library so match returns high-tier for each cluster
        lib = _make_library(tmp_path)
        from scarecrow.speaker_library import SampleMeta

        # Read the embeddings we just wrote so we can seed the library with them
        emb_data = json.loads(
            (session_dir / "embeddings_sys.json").read_text(encoding="utf-8")
        )
        for i, _lbl in enumerate(emb_data["labels"]):
            name = ["Alice", "Bob", "Carol"][i]
            emb = np.array(emb_data["embeddings"][i], dtype=np.float64)
            meta = SampleMeta(
                session="seed",
                date="2025-01-01",
                duration_s=10.0,
                similarity_at_admission=None,
                embedding_model=_CURRENT_MODEL,
            )
            lib.admit(name, emb, meta)
        lib.save()

        inp = _ScriptedInput(["y"])  # batch-accept Y, then loop ends (0 remaining)
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        # All three clusters should be labeled and admitted
        assert len(result.admitted_samples) == 3
        assert len(result.segments_provenance.get("1", {})) == 3
        assert result.conflict_warnings == []

    # ------------------------------------------------------------------ #
    # 11. Batch-accept rejected → per-cluster loop runs                   #
    # ------------------------------------------------------------------ #

    def test_batch_accept_rejected(self, tmp_path: Path) -> None:
        """User types 'n' at batch-accept → falls through to per-cluster loop."""
        session_dir = tmp_path / "2026-01-11_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="mic",
            labels_per_seg=[["SPEAKER_00"]],
            mic_speaker="Dave",
        )
        lib = _make_library(tmp_path)
        # Decline batch, then manually type name
        inp = _ScriptedInput(["n", "NotDave"])
        out = _CapturedOutput()

        result = label_session(session_dir, lib, input_fn=inp, output_fn=out)

        # Manual loop ran → typed name wins
        assert result.flat_speakers_json == {"SPEAKER_00": "NotDave"}
        assert result.segments_provenance["1"]["SPEAKER_00"] == "NotDave"
        assert len(result.admitted_samples) == 1


# ---------------------------------------------------------------------------
# Synthetic vector helpers for calibration tests
# ---------------------------------------------------------------------------


def _make_speaker_vecs(
    centroid: np.ndarray,
    n: int,
    noise_scale: float,
    rng: np.random.Generator,
) -> list[np.ndarray]:
    """Return *n* vectors clustered near *centroid* with Gaussian noise."""
    vecs = []
    for _ in range(n):
        v = centroid + rng.standard_normal(centroid.shape) * noise_scale
        # Keep non-zero norm
        if float(np.linalg.norm(v)) <= 0.0:
            v = centroid.copy()
        vecs.append(v)
    return vecs


def _labeled_from_groups(
    groups: dict[str, list[np.ndarray]],
) -> list[tuple[str, str, int, str, np.ndarray]]:
    """Convert name→vecs dict to the labeled tuple format."""
    result = []
    for name, vecs in groups.items():
        for i, v in enumerate(vecs):
            result.append((f"session_{name}_{i}", "sys", 1, name, v))
    return result


# ---------------------------------------------------------------------------
# TestCalibration — 13 required cases
# ---------------------------------------------------------------------------


class TestCalibration:
    """Calibration math + CLI tests (Task 4.2)."""

    # ------------------------------------------------------------------ #
    # 1. Happy path — clearly-separated distributions → sane thresholds   #
    # ------------------------------------------------------------------ #

    def test_happy_path_sane_thresholds(self) -> None:
        """Two speakers with clearly separated embeddings → t_high and t_low
        within expected bands; used_defaults=False."""
        rng = np.random.default_rng(seed=1)
        dim = 256

        # Same-speaker: cosine ~0.85 (close cluster)
        c_alice = rng.standard_normal(dim)
        c_alice /= np.linalg.norm(c_alice)
        alice_vecs = _make_speaker_vecs(c_alice, n=10, noise_scale=0.05, rng=rng)

        # Diff-speaker: orthogonal centroid
        c_bob = rng.standard_normal(dim)
        c_bob -= c_bob.dot(c_alice) * c_alice  # project out alice component
        c_bob /= np.linalg.norm(c_bob)
        bob_vecs = _make_speaker_vecs(c_bob, n=10, noise_scale=0.05, rng=rng)

        labeled = _labeled_from_groups({"Alice": alice_vecs, "Bob": bob_vecs})
        report = compute_calibration(labeled, rng_seed=42)

        assert not report.used_defaults
        assert report.same_speaker_pairs > 0
        assert report.diff_speaker_pairs > 0
        # t_high should be a meaningful high-end value (above 0.55)
        assert report.t_high >= 0.55
        assert report.t_high <= 0.95
        # t_low must be below t_high
        assert report.t_low < report.t_high
        assert report.t_low >= 0.40
        # Same-speaker mean should be considerably higher than diff-speaker mean
        assert report.same_mean > report.diff_mean

    # ------------------------------------------------------------------ #
    # 2. Single-speaker corpus → diff_speaker_pairs=0 → defaults kept     #
    # ------------------------------------------------------------------ #

    def test_single_speaker_corpus_uses_defaults(self) -> None:
        """Only one speaker name → no diff pairs → used_defaults=True, warning."""
        rng = np.random.default_rng(seed=2)
        dim = 256
        c = rng.standard_normal(dim)
        c /= np.linalg.norm(c)
        vecs = _make_speaker_vecs(c, n=6, noise_scale=0.05, rng=rng)
        labeled = _labeled_from_groups({"Alice": vecs})

        report = compute_calibration(labeled)

        assert report.used_defaults is True
        assert report.diff_speaker_pairs == 0
        assert report.t_high == pytest.approx(0.70)
        assert report.t_low == pytest.approx(0.55)
        assert len(report.warnings) >= 1
        assert any(
            "one speaker" in w.lower() or "diff" in w.lower() for w in report.warnings
        )

    # ------------------------------------------------------------------ #
    # 3. Empty labeled input → defaults kept, warning                     #
    # ------------------------------------------------------------------ #

    def test_empty_labeled_input_uses_defaults(self) -> None:
        """Zero labeled clusters → used_defaults=True, warning, zero pair counts."""
        report = compute_calibration([])

        assert report.used_defaults is True
        assert report.n_labeled_clusters == 0
        assert report.same_speaker_pairs == 0
        assert report.diff_speaker_pairs == 0
        assert report.t_high == pytest.approx(0.70)
        assert report.t_low == pytest.approx(0.55)
        assert len(report.warnings) >= 1

    # ------------------------------------------------------------------ #
    # 4. Deterministic via rng_seed                                        #
    # ------------------------------------------------------------------ #

    def test_deterministic_via_rng_seed(self) -> None:
        """Same input + same seed → identical report on two runs."""
        rng = np.random.default_rng(seed=4)
        dim = 256
        c_a = rng.standard_normal(dim)
        c_a /= np.linalg.norm(c_a)
        c_b = rng.standard_normal(dim)
        c_b /= np.linalg.norm(c_b)
        vecs_a = _make_speaker_vecs(c_a, n=8, noise_scale=0.05, rng=rng)
        vecs_b = _make_speaker_vecs(c_b, n=8, noise_scale=0.05, rng=rng)
        labeled = _labeled_from_groups({"A": vecs_a, "B": vecs_b})

        r1 = compute_calibration(labeled, rng_seed=99)
        r2 = compute_calibration(labeled, rng_seed=99)

        assert r1.t_high == pytest.approx(r2.t_high)
        assert r1.t_low == pytest.approx(r2.t_low)
        assert r1.same_speaker_pairs == r2.same_speaker_pairs
        assert r1.diff_speaker_pairs == r2.diff_speaker_pairs
        assert r1.same_mean == pytest.approx(r2.same_mean)
        assert r1.diff_mean == pytest.approx(r2.diff_mean)

    # ------------------------------------------------------------------ #
    # 5. Clamp lower bound — t_low forced to 0.40                         #
    # ------------------------------------------------------------------ #

    def test_clamp_t_low_lower_bound(self) -> None:
        """When diff distribution is near-zero, raw t_low < 0.40 → clamped."""
        rng = np.random.default_rng(seed=5)
        dim = 256
        # Same-speaker: very tight cluster (high mean same ~0.98)
        c_a = np.zeros(dim)
        c_a[0] = 1.0
        vecs_a = _make_speaker_vecs(c_a, n=8, noise_scale=0.005, rng=rng)

        # Diff-speaker: low mean and very high std so diff_mean + 2*std < 0.40
        c_b = np.zeros(dim)
        c_b[1] = 1.0
        # Use tiny noise so diff cosines stay near 0
        vecs_b = _make_speaker_vecs(c_b, n=8, noise_scale=0.005, rng=rng)

        labeled = _labeled_from_groups({"A": vecs_a, "B": vecs_b})
        report = compute_calibration(labeled)

        # Raw t_low = diff_mean + 2*std_diff would be well below 0.40.
        # After max(x, 0.45) floor then clamp to [0.40, t_high - 0.05].
        assert report.t_low >= 0.40, f"t_low {report.t_low:.4f} below minimum 0.40"
        assert report.t_low <= report.t_high - 0.04  # must be below t_high

    # ------------------------------------------------------------------ #
    # 6. Clamp upper bound — t_high capped to 0.95                        #
    # ------------------------------------------------------------------ #

    def test_clamp_t_high_upper_bound(self) -> None:
        """When same distribution is very tight, raw t_high > 0.95 → clamped."""
        rng = np.random.default_rng(seed=6)
        dim = 256
        # Same-speaker: almost identical vectors (mean cosine ~0.9995, std tiny)
        c_a = np.zeros(dim)
        c_a[0] = 1.0
        # Nearly identical: noise_scale = 1e-6 makes cosine ≈ 1.0, std ≈ 0
        vecs_a = _make_speaker_vecs(c_a, n=6, noise_scale=1e-6, rng=rng)

        # Diff-speaker: orthogonal
        c_b = np.zeros(dim)
        c_b[1] = 1.0
        vecs_b = _make_speaker_vecs(c_b, n=6, noise_scale=1e-6, rng=rng)

        labeled = _labeled_from_groups({"A": vecs_a, "B": vecs_b})
        report = compute_calibration(labeled)

        assert report.t_high <= 0.95, f"t_high {report.t_high:.4f} exceeds maximum 0.95"
        assert not report.used_defaults

    # ------------------------------------------------------------------ #
    # 7. collect_labeled_embeddings — minimal fixture                     #
    # ------------------------------------------------------------------ #

    def test_collect_labeled_embeddings_basic(self, tmp_path: Path) -> None:
        """Fixture with speakers_segments.json + embeddings sidecar → returns tuple."""
        session_dir = tmp_path / "2026-01-01_10-00-00"
        session_dir.mkdir()

        # Write embeddings sidecar
        emb_vec = [0.1] * 256
        emb_sidecar = {
            "version": 1,
            "channel": "sys",
            "segment": 1,
            "embedding_model": _CURRENT_MODEL,
            "labels": ["SPEAKER_00"],
            "embeddings": [emb_vec],
        }
        (session_dir / "embeddings_sys.json").write_text(
            json.dumps(emb_sidecar), encoding="utf-8"
        )

        # Write provenance sidecar
        prov = {
            "version": 1,
            "segments": {"1": {"SPEAKER_00": "Alice"}},
        }
        (session_dir / _SEG_OVERRIDES_FILENAME).write_text(
            json.dumps(prov), encoding="utf-8"
        )

        labeled, n_scanned = collect_labeled_embeddings(tmp_path)

        assert n_scanned == 1
        assert len(labeled) == 1
        session_name, channel, seg, name, emb = labeled[0]
        assert session_name == "2026-01-01_10-00-00"
        assert channel == "sys"
        assert seg == 1
        assert name == "Alice"
        assert emb.shape == (256,)
        assert float(np.linalg.norm(emb)) > 0.0

    # ------------------------------------------------------------------ #
    # 8. collect_labeled_embeddings — skips zero-norm rows                #
    # ------------------------------------------------------------------ #

    def test_collect_labeled_embeddings_skips_zero_norm(self, tmp_path: Path) -> None:
        """Zero-norm embedding row is skipped; non-zero row on same sidecar kept."""
        session_dir = tmp_path / "2026-01-02_10-00-00"
        session_dir.mkdir()

        emb_sidecar = {
            "version": 1,
            "channel": "sys",
            "segment": 1,
            "embedding_model": _CURRENT_MODEL,
            "labels": ["SPEAKER_00", "SPEAKER_01"],
            "embeddings": [[0.0] * 256, [0.2] * 256],  # first is zero-norm
        }
        (session_dir / "embeddings_sys.json").write_text(
            json.dumps(emb_sidecar), encoding="utf-8"
        )

        prov = {
            "version": 1,
            "segments": {"1": {"SPEAKER_00": "Alice", "SPEAKER_01": "Bob"}},
        }
        (session_dir / _SEG_OVERRIDES_FILENAME).write_text(
            json.dumps(prov), encoding="utf-8"
        )

        labeled, _ = collect_labeled_embeddings(tmp_path)

        names = [t[3] for t in labeled]
        assert "Bob" in names
        assert "Alice" not in names  # zero-norm skipped

    # ------------------------------------------------------------------ #
    # 9. collect_labeled_embeddings — fallback to flat speakers.json      #
    # ------------------------------------------------------------------ #

    def test_collect_labeled_embeddings_flat_fallback(self, tmp_path: Path) -> None:
        """No speakers_segments.json → falls back to speakers.json (segment 1)."""
        session_dir = tmp_path / "2026-01-03_10-00-00"
        session_dir.mkdir()

        emb_sidecar = {
            "version": 1,
            "channel": "sys",
            "segment": 1,
            "embedding_model": _CURRENT_MODEL,
            "labels": ["SPEAKER_00"],
            "embeddings": [[0.3] * 256],
        }
        (session_dir / "embeddings_sys.json").write_text(
            json.dumps(emb_sidecar), encoding="utf-8"
        )

        flat = {"version": 1, "mappings": {"SPEAKER_00": "Carol"}}
        (session_dir / "speakers.json").write_text(json.dumps(flat), encoding="utf-8")
        # Intentionally NO speakers_segments.json

        labeled, n_scanned = collect_labeled_embeddings(tmp_path)

        assert n_scanned == 1
        assert len(labeled) == 1
        assert labeled[0][3] == "Carol"

    # ------------------------------------------------------------------ #
    # 9b. collect_labeled_embeddings — malformed non-dict segments value  #
    # ------------------------------------------------------------------ #

    def test_collect_labeled_embeddings_non_dict_segments_tolerated(
        self, tmp_path: Path
    ) -> None:
        """speakers_segments.json with a non-dict ``segments`` value must not
        crash collect_labeled_embeddings — the session is skipped instead."""
        session_dir = tmp_path / "2026-01-05_10-00-00"
        session_dir.mkdir()

        emb_sidecar = {
            "version": 1,
            "channel": "sys",
            "segment": 1,
            "embedding_model": _CURRENT_MODEL,
            "labels": ["SPEAKER_00"],
            "embeddings": [[0.4] * 256],
        }
        (session_dir / "embeddings_sys.json").write_text(
            json.dumps(emb_sidecar), encoding="utf-8"
        )

        # "segments" is a list, not a dict — malformed provenance.
        prov = {"version": 1, "segments": ["Dave"]}
        (session_dir / _SEG_OVERRIDES_FILENAME).write_text(
            json.dumps(prov), encoding="utf-8"
        )

        labeled, n_scanned = collect_labeled_embeddings(tmp_path)

        assert n_scanned == 1
        assert labeled == []

    # ------------------------------------------------------------------ #
    # 9c. collect_labeled_embeddings — malformed non-dict flat mappings   #
    # ------------------------------------------------------------------ #

    def test_collect_labeled_embeddings_non_dict_flat_mappings_tolerated(
        self, tmp_path: Path
    ) -> None:
        """speakers.json with a non-empty non-dict ``mappings`` value must not
        crash collect_labeled_embeddings — the session is skipped instead.

        A non-empty list is required here: an empty-list fixture would pass
        trivially (falsy → seg_decisions stays {}) without ever reaching the
        ``.items()`` call this guards.
        """
        session_dir = tmp_path / "2026-01-06_10-00-00"
        session_dir.mkdir()

        emb_sidecar = {
            "version": 1,
            "channel": "sys",
            "segment": 1,
            "embedding_model": _CURRENT_MODEL,
            "labels": ["SPEAKER_00"],
            "embeddings": [[0.5] * 256],
        }
        (session_dir / "embeddings_sys.json").write_text(
            json.dumps(emb_sidecar), encoding="utf-8"
        )

        # "mappings" is a non-empty list, not a dict — malformed but truthy,
        # so it survives the `if mappings else {}` check and reaches the
        # later unguarded .items() call.
        flat = {"version": 1, "mappings": ["Dave"]}
        (session_dir / "speakers.json").write_text(json.dumps(flat), encoding="utf-8")
        # Intentionally NO speakers_segments.json — forces the flat fallback.

        labeled, n_scanned = collect_labeled_embeddings(tmp_path)

        assert n_scanned == 1
        assert labeled == []

    # ------------------------------------------------------------------ #
    # 10. _cmd_calibrate end-to-end with --dry-run                        #
    # ------------------------------------------------------------------ #

    def test_cmd_calibrate_dry_run(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """--dry-run: report printed, library thresholds NOT modified, exits 0."""
        import scarecrow.speaker_bootstrap as sb

        # Build a minimal labeled fixture in tmp_path
        session_dir = tmp_path / "2026-01-04_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00", "SPEAKER_01"]],
            emb_duration_s=10.0,
        )
        # Write provenance sidecar
        prov = {
            "version": 1,
            "segments": {"1": {"SPEAKER_00": "Alice", "SPEAKER_01": "Bob"}},
        }
        (session_dir / _SEG_OVERRIDES_FILENAME).write_text(
            json.dumps(prov), encoding="utf-8"
        )

        library_path = SpeakerLibrary.default_path(tmp_path)
        lib = SpeakerLibrary.load(library_path)
        lib.save()

        original_t_high, original_t_low = lib.thresholds

        # Monkeypatch config to use tmp_path as recordings dir
        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            exit_code = sb._cmd_calibrate(["--dry-run"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert exit_code == 0

        # Library on disk unchanged
        lib2 = SpeakerLibrary.load(library_path)
        assert lib2.thresholds == (original_t_high, original_t_low)

        captured = capsys.readouterr()
        assert "calibration report" in captured.out.lower()
        assert "dry-run" in captured.out.lower()

    # ------------------------------------------------------------------ #
    # 11. _cmd_calibrate writes thresholds without --dry-run              #
    # ------------------------------------------------------------------ #

    def test_cmd_calibrate_writes_thresholds(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Without --dry-run: thresholds updated in library.json after call."""
        import scarecrow.speaker_bootstrap as sb

        # Build a two-speaker fixture so calibration can compute real thresholds
        rng = np.random.default_rng(seed=11)
        dim = 256
        c_a = rng.standard_normal(dim)
        c_a /= np.linalg.norm(c_a)
        c_b = rng.standard_normal(dim)
        c_b -= c_b.dot(c_a) * c_a
        c_b /= np.linalg.norm(c_b)
        vecs_a = _make_speaker_vecs(c_a, n=5, noise_scale=0.05, rng=rng)
        vecs_b = _make_speaker_vecs(c_b, n=5, noise_scale=0.05, rng=rng)

        session_dir = tmp_path / "2026-01-05_10-00-00"
        session_dir.mkdir()

        # Write embeddings for two speakers
        emb_sidecar = {
            "version": 1,
            "channel": "sys",
            "segment": 1,
            "embedding_model": _CURRENT_MODEL,
            "labels": ["SPEAKER_00", "SPEAKER_01"],
            "embeddings": [vecs_a[0].tolist(), vecs_b[0].tolist()],
        }
        (session_dir / "embeddings_sys.json").write_text(
            json.dumps(emb_sidecar), encoding="utf-8"
        )
        prov = {
            "version": 1,
            "segments": {"1": {"SPEAKER_00": "Alice", "SPEAKER_01": "Bob"}},
        }
        (session_dir / _SEG_OVERRIDES_FILENAME).write_text(
            json.dumps(prov), encoding="utf-8"
        )

        library_path = SpeakerLibrary.default_path(tmp_path)
        lib = SpeakerLibrary.load(library_path)
        lib.save()

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            exit_code = sb._cmd_calibrate([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert exit_code == 0

        lib2 = SpeakerLibrary.load(library_path)
        captured = capsys.readouterr()
        assert "library thresholds updated" in captured.out.lower()
        # Thresholds should be written (non-trivially — check they're in the JSON)
        data = json.loads(library_path.read_text(encoding="utf-8"))
        assert "thresholds" in data
        assert "T_high" in data["thresholds"]
        assert "T_low" in data["thresholds"]
        _ = lib2  # used for type checking

    # ------------------------------------------------------------------ #
    # 12. _cmd_calibrate refuses on model mismatch                        #
    # ------------------------------------------------------------------ #

    def test_cmd_calibrate_refuses_model_mismatch(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Library with mismatched model → exit 1, library unchanged."""
        import scarecrow.speaker_bootstrap as sb

        library_path = SpeakerLibrary.default_path(tmp_path)
        # Write a library with a different model ID
        mismatched_data = {
            "version": 1,
            "embedding_model": "some/old-model-not-current",
            "thresholds": {"T_high": 0.70, "T_low": 0.55},
            "speakers": {},
        }
        library_path.write_text(json.dumps(mismatched_data), encoding="utf-8")

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            exit_code = sb._cmd_calibrate([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert exit_code == 1
        # Library on disk unchanged
        data = json.loads(library_path.read_text(encoding="utf-8"))
        assert data["thresholds"]["T_high"] == pytest.approx(0.70)
        assert data["thresholds"]["T_low"] == pytest.approx(0.55)
        assert data["embedding_model"] == "some/old-model-not-current"

    # ------------------------------------------------------------------ #
    # 13. label --no-calibrate skips calibration call                     #
    # ------------------------------------------------------------------ #

    def test_label_no_calibrate_skips_calibration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--no-calibrate flag: run_calibration is NOT called after labeling."""
        import scarecrow.speaker_bootstrap as sb

        calibration_calls: list[bool] = []

        def _fake_run_calibration(*args, **kwargs) -> CalibrationReport:
            calibration_calls.append(True)
            return compute_calibration([])

        monkeypatch.setattr(sb, "run_calibration", _fake_run_calibration)

        session_dir = tmp_path / "2026-01-06_10-00-00"
        session_dir.mkdir()
        _write_label_fixture(
            session_dir,
            channel="sys",
            labels_per_seg=[["SPEAKER_00"]],
        )

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            sb._cmd_label(["--no-calibrate", str(session_dir)])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        # Proof: calibration helper never invoked
        assert calibration_calls == [], (
            "run_calibration must not be called when --no-calibrate is passed"
        )

    # ------------------------------------------------------------------ #
    # 14. INV-8 (Bug 2, CR-6) — one non-finite embedding is skipped, does #
    #     NOT force defaults; remaining valid pairs still calibrate       #
    # ------------------------------------------------------------------ #

    def test_skips_non_finite_embedding_keeps_valid_thresholds(self) -> None:
        """A single non-finite embedding among otherwise-valid same/diff
        pairs is skipped -- it must not poison the remaining distributions
        or force ``used_defaults`` (CR-6: skipping one bad vector is not
        the same as having no usable data)."""
        rng = np.random.default_rng(seed=42)
        dim = 256

        c_alice = rng.standard_normal(dim)
        c_alice /= np.linalg.norm(c_alice)
        alice_vecs = _make_speaker_vecs(c_alice, n=10, noise_scale=0.05, rng=rng)

        c_bob = rng.standard_normal(dim)
        c_bob -= c_bob.dot(c_alice) * c_alice
        c_bob /= np.linalg.norm(c_bob)
        bob_vecs = _make_speaker_vecs(c_bob, n=10, noise_scale=0.05, rng=rng)

        clean_labeled = _labeled_from_groups({"Alice": alice_vecs, "Bob": bob_vecs})
        baseline = compute_calibration(clean_labeled, rng_seed=42)
        # Sanity precondition on our fixture: it must be well-separated
        # enough to produce non-default thresholds in the first place,
        # otherwise this test can't distinguish "skipped" from "defaulted".
        assert not baseline.used_defaults

        # Poison with BOTH a NaN and an Infinity component -- INV-8 covers
        # NaN *and* Infinity, and both must be skipped before grouping.
        nan_vec = np.array(c_alice, dtype=np.float64, copy=True)
        nan_vec[3] = float("nan")
        inf_vec = np.array(c_alice, dtype=np.float64, copy=True)
        inf_vec[7] = float("inf")
        poisoned_labeled = [
            *clean_labeled,
            ("session_poison_nan", "sys", 1, "Alice", nan_vec),
            ("session_poison_inf", "sys", 1, "Alice", inf_vec),
        ]

        report = compute_calibration(poisoned_labeled, rng_seed=42)

        # The poisoned vector must be dropped before grouping, so it
        # contributes zero pairs -- the report is bit-for-bit identical to
        # the clean baseline, proving it was SKIPPED rather than merely
        # tolerated (a poisoned vector that slipped through would change
        # same_mean/same_std and therefore t_high/t_low).
        assert report.n_labeled_clusters == baseline.n_labeled_clusters
        assert report.same_speaker_pairs == baseline.same_speaker_pairs
        assert report.diff_speaker_pairs == baseline.diff_speaker_pairs
        assert report.used_defaults is False
        assert math.isfinite(report.t_high)
        assert math.isfinite(report.t_low)
        assert report.t_high == pytest.approx(baseline.t_high)
        assert report.t_low == pytest.approx(baseline.t_low)
        assert report.t_high != pytest.approx(0.70) or report.t_low != pytest.approx(
            0.55
        )

    # ------------------------------------------------------------------ #
    # 15. INV-8 (Bug 2) — genuinely degenerate distribution (every        #
    #     embedding for one speaker is non-finite) falls to FINITE        #
    #     defaults rather than propagating NaN thresholds                 #
    # ------------------------------------------------------------------ #

    def test_all_embeddings_for_one_speaker_non_finite_falls_to_finite_defaults(
        self,
    ) -> None:
        """When every embedding for one speaker is non-finite, that speaker's
        group ends up empty (zero diff-speaker pairs) -- calibration must
        correctly fall back to used_defaults=True with FINITE default
        thresholds, not silently return NaN thresholds.

        Complements the sibling "skip" test above: that test proves ONE bad
        vector among many good ones must NOT force defaults; this test
        proves that when there really is no usable diff-speaker data, the
        fallback thresholds are still (0.70, 0.55), not NaN.
        """
        rng = np.random.default_rng(seed=43)
        dim = 256

        c_alice = rng.standard_normal(dim)
        c_alice /= np.linalg.norm(c_alice)
        alice_vecs = _make_speaker_vecs(c_alice, n=6, noise_scale=0.05, rng=rng)

        labeled = _labeled_from_groups({"Alice": alice_vecs})

        # Every "Bob" embedding is poisoned -- the Bob group must end up
        # empty after the finiteness skip, leaving zero diff-speaker pairs.
        for i in range(6):
            bad = np.full(dim, np.nan, dtype=np.float64)
            labeled.append((f"session_bob_{i}", "sys", 1, "Bob", bad))

        report = compute_calibration(labeled, rng_seed=43)

        assert report.n_labeled_clusters == 6  # only Alice's finite vectors counted
        assert report.diff_speaker_pairs == 0
        assert report.used_defaults is True
        assert math.isfinite(report.t_high)
        assert math.isfinite(report.t_low)
        assert report.t_high == pytest.approx(0.70)
        assert report.t_low == pytest.approx(0.55)


# ---------------------------------------------------------------------------
# TestManagementVerbs — 15 required cases (Task 5.2)
# ---------------------------------------------------------------------------


def _seed_library(tmp_path: Path, speakers: dict[str, int]) -> SpeakerLibrary:
    """Return a SpeakerLibrary pre-populated with *speakers* (name → n_samples).

    Each sample gets a distinct non-zero random embedding (seeded for
    reproducibility) and a 10 s duration so it clears the admission gate.

    Args:
        tmp_path: Directory to place ``known_speakers.json``.
        speakers: Mapping of speaker name to desired sample count.

    Returns:
        Saved :class:`SpeakerLibrary` instance.
    """
    from scarecrow.speaker_library import SampleMeta

    lib_path = tmp_path / "known_speakers.json"
    lib = SpeakerLibrary.load(lib_path)
    rng = np.random.default_rng(seed=77)
    for name, n in speakers.items():
        for i in range(n):
            emb = rng.standard_normal(256)
            meta = SampleMeta(
                session=f"2026-01-0{i + 1}_10-00-00",
                date=f"2026-01-0{i + 1}",
                duration_s=10.0,
                similarity_at_admission=None,
                embedding_model=_CURRENT_MODEL,
            )
            lib.admit(name, emb, meta)
    lib.save()
    return lib


def _write_rebuild_fixture(
    session_dir: Path,
    speaker_name: str,
    n_clusters: int = 1,
    duration_s: float = 10.0,
    channel: str = "sys",
) -> None:
    """Write diarization + embeddings sidecars + provenance for rebuild tests.

    Creates one segment with *n_clusters* speaker clusters, all assigned to
    *speaker_name* in speakers_segments.json.

    Args:
        session_dir: Target session directory (must already exist).
        speaker_name: Name to assign to all clusters.
        n_clusters: Number of speaker clusters to create.
        duration_s: Duration per cluster in seconds.
        channel: Audio channel.
    """
    labels = [f"SPEAKER_{i:02d}" for i in range(n_clusters)]

    # Diarization sidecar
    diar_segs = []
    t = 0.0
    for lbl in labels:
        diar_segs.append({"start": t, "end": t + duration_s, "speaker": lbl})
        t += duration_s + 1.0

    diar_sidecar = {
        "version": 1,
        "channel": channel,
        "segment": 1,
        "model": "pyannote/speaker-diarization-3.1",
        "device": "cpu",
        "num_speakers_hint": None,
        "speaker_names": [],
        "mic_speaker": None,
        "segment_elapsed_offset": 0,
        "wall_time_seconds": 1.0,
        "segments": diar_segs,
    }
    (session_dir / f"diarization_{channel}.json").write_text(
        json.dumps(diar_sidecar), encoding="utf-8"
    )

    # Embeddings sidecar
    rng = np.random.default_rng(seed=hash(session_dir.name) % (2**32))
    embeddings = rng.standard_normal((n_clusters, 256)).tolist()
    emb_sidecar = {
        "version": 1,
        "channel": channel,
        "segment": 1,
        "embedding_model": _CURRENT_MODEL,
        "labels": labels,
        "embeddings": embeddings,
    }
    (session_dir / f"embeddings_{channel}.json").write_text(
        json.dumps(emb_sidecar), encoding="utf-8"
    )

    # Provenance sidecar
    seg_decisions = {lbl: speaker_name for lbl in labels}
    prov = {"version": 1, "segments": {"1": seg_decisions}}
    (session_dir / _SEG_OVERRIDES_FILENAME).write_text(
        json.dumps(prov), encoding="utf-8"
    )


class TestManagementVerbs:
    """Tests for ``speakers list``, ``show``, ``prune``, and ``rebuild``."""

    # ------------------------------------------------------------------ #
    # list — 1. Empty library → "no speakers" message; exit 0             #
    # ------------------------------------------------------------------ #

    def test_list_empty_library(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Empty library → print no-speakers message; exit 0."""
        import scarecrow.speaker_bootstrap as sb

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_list([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        captured = capsys.readouterr()
        assert "no speakers" in captured.out.lower()

    # ------------------------------------------------------------------ #
    # list — 2. 2 speakers, 4 samples → table with correct counts         #
    # ------------------------------------------------------------------ #

    def test_list_populated_library(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Library with 2 speakers shows correct counts and threshold values."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 3, "Alice": 1})

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_list([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        out = capsys.readouterr().out
        assert "Mike" in out
        assert "Alice" in out
        assert "3" in out
        assert "1" in out
        # Threshold values present
        assert "T_high" in out
        assert "T_low" in out

    # ------------------------------------------------------------------ #
    # list — 3. --json → valid JSON matching library.stats()              #
    # ------------------------------------------------------------------ #

    def test_list_json_mode(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """--json prints library.stats() as valid JSON."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 2, "Justin": 3})

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_list(["--json"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        out = capsys.readouterr().out
        parsed = json.loads(out)
        assert parsed["total_speakers"] == 2
        assert parsed["samples_per_speaker"]["Mike"] == 2
        assert parsed["samples_per_speaker"]["Justin"] == 3
        assert "T_high" in parsed["thresholds"]

    # ------------------------------------------------------------------ #
    # show — 4. show Mike (2 samples) → table with sample_ids, session    #
    # ------------------------------------------------------------------ #

    def test_show_existing_speaker(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """show Mike with 2 samples → table rows with sample_id, session, date."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 2})

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_show(["Mike"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        out = capsys.readouterr().out
        assert "Mike" in out
        # Both sample rows printed (indexed [1] and [2])
        assert "[1]" in out
        assert "[2]" in out
        assert "session=" in out
        assert "date=" in out
        assert "duration=" in out

    # ------------------------------------------------------------------ #
    # show — 5. show Bob (not in library) → exit 1                        #
    # ------------------------------------------------------------------ #

    def test_show_unknown_speaker(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Unknown name → exit 1 with 'no samples' message."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 1})

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_show(["Bob"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 1
        out = capsys.readouterr().out
        assert "no samples" in out.lower()

    # ------------------------------------------------------------------ #
    # show — 6. show Mike --json → valid JSON list with expected keys      #
    # ------------------------------------------------------------------ #

    def test_show_json_mode(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """show Mike --json → JSON list of 2 samples with required keys."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 2})

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_show(["Mike", "--json"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        out = capsys.readouterr().out
        samples = json.loads(out)
        assert isinstance(samples, list)
        assert len(samples) == 2
        for s in samples:
            assert "sample_id" in s
            assert "embedding" in s
            assert "meta" in s
            meta = s["meta"]
            assert "session" in meta
            assert "date" in meta
            assert "duration_s" in meta

    # ------------------------------------------------------------------ #
    # prune — 7. prune Mike --yes → all samples removed, no Mike key      #
    # ------------------------------------------------------------------ #

    def test_prune_all_yes(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        """prune Mike --yes removes all Mike samples; library file updated."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 2, "Alice": 1})
        library_path = tmp_path / "known_speakers.json"

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_prune(["Mike", "--yes"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        data = json.loads(library_path.read_text(encoding="utf-8"))
        assert "Mike" not in data["speakers"]
        assert "Alice" in data["speakers"]
        out = capsys.readouterr().out
        assert "removed" in out.lower()

    # ------------------------------------------------------------------ #
    # prune — 8. prune Mike then type 'n' → library unchanged             #
    # ------------------------------------------------------------------ #

    def test_prune_cancelled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """User types 'n' at confirmation → library unchanged."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 2})
        library_path = tmp_path / "known_speakers.json"
        before = json.loads(library_path.read_text(encoding="utf-8"))

        monkeypatch.setattr("builtins.input", lambda _prompt: "n")

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_prune(["Mike"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        after = json.loads(library_path.read_text(encoding="utf-8"))
        assert after["speakers"] == before["speakers"]

    # ------------------------------------------------------------------ #
    # prune — 8b. EOFError at confirmation prompt → clean exit, no crash  #
    # ------------------------------------------------------------------ #

    def test_prune_eof_at_confirmation_exits_cleanly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """input() raising EOFError (non-interactive/piped stdin) at the
        confirmation prompt must not propagate — _cmd_prune should treat it
        as a decline and return cleanly instead of crashing."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 2})
        library_path = tmp_path / "known_speakers.json"
        before = json.loads(library_path.read_text(encoding="utf-8"))

        def _raise_eof(_prompt):
            raise EOFError

        monkeypatch.setattr("builtins.input", _raise_eof)

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_prune(["Mike"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        after = json.loads(library_path.read_text(encoding="utf-8"))
        assert after["speakers"] == before["speakers"]

    # ------------------------------------------------------------------ #
    # prune — 9. prune Mike --sample <real_id> --yes → only that removed  #
    # ------------------------------------------------------------------ #

    def test_prune_single_sample(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """prune --sample <id> --yes removes only that sample; others intact."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 2})
        library_path = tmp_path / "known_speakers.json"
        data = json.loads(library_path.read_text(encoding="utf-8"))
        samples_before = data["speakers"]["Mike"]
        assert len(samples_before) == 2
        target_id = samples_before[0]["sample_id"]

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_prune(["Mike", "--sample", target_id, "--yes"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        data_after = json.loads(library_path.read_text(encoding="utf-8"))
        remaining = data_after["speakers"]["Mike"]
        assert len(remaining) == 1
        assert remaining[0]["sample_id"] != target_id

    # ------------------------------------------------------------------ #
    # prune — 10. prune Mike --sample fakeid --yes → exit 1, unchanged    #
    # ------------------------------------------------------------------ #

    def test_prune_unknown_sample_id(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """prune --sample <nonexistent-id> → exit 1 with 'not found'; unchanged."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 1})
        library_path = tmp_path / "known_speakers.json"
        before = json.loads(library_path.read_text(encoding="utf-8"))

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_prune(["Mike", "--sample", "deadbeef" * 5, "--yes"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 1
        out = capsys.readouterr().out
        assert "not found" in out.lower()
        after = json.loads(library_path.read_text(encoding="utf-8"))
        assert after["speakers"] == before["speakers"]

    # ------------------------------------------------------------------ #
    # rebuild — 11. 1 labeled session → speaker present after rebuild     #
    # ------------------------------------------------------------------ #

    def test_rebuild_single_session(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """1 labeled session (1 speaker, 2 clusters) → library rebuilt with speaker."""
        import scarecrow.speaker_bootstrap as sb

        session_dir = tmp_path / "2026-05-01_10-00-00"
        session_dir.mkdir()
        _write_rebuild_fixture(session_dir, "Mike", n_clusters=2, duration_s=10.0)

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_rebuild([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        library_path = tmp_path / "known_speakers.json"
        assert library_path.exists()
        data = json.loads(library_path.read_text(encoding="utf-8"))
        assert "Mike" in data["speakers"]
        # At most 2 samples (may be fewer if gates reject)
        assert len(data["speakers"]["Mike"]) <= 2
        assert len(data["speakers"]["Mike"]) >= 1

        out = capsys.readouterr().out
        assert "rebuilt" in out.lower()
        assert "candidates" in out.lower()

    # ------------------------------------------------------------------ #
    # rebuild — 12. Two labeled sessions → both speaker sets collected    #
    # ------------------------------------------------------------------ #

    def test_rebuild_two_sessions(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Two labeled sessions → speakers from both sessions admitted."""
        import scarecrow.speaker_bootstrap as sb

        for name, sess_name in [
            ("Alice", "2026-05-01_10-00-00"),
            ("Bob", "2026-05-02_10-00-00"),
        ]:
            d = tmp_path / sess_name
            d.mkdir()
            _write_rebuild_fixture(d, name, n_clusters=1, duration_s=10.0)

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_rebuild([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        data = json.loads(
            (tmp_path / "known_speakers.json").read_text(encoding="utf-8")
        )
        assert "Alice" in data["speakers"]
        assert "Bob" in data["speakers"]
        out = capsys.readouterr().out
        assert "2 speakers" in out

    # ------------------------------------------------------------------ #
    # rebuild — 13. --dry-run → library file unchanged; summary printed   #
    # ------------------------------------------------------------------ #

    def test_rebuild_dry_run(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """--dry-run: library file NOT written; summary still printed."""
        import scarecrow.speaker_bootstrap as sb

        session_dir = tmp_path / "2026-05-03_10-00-00"
        session_dir.mkdir()
        _write_rebuild_fixture(session_dir, "Carol", n_clusters=1, duration_s=10.0)

        library_path = tmp_path / "known_speakers.json"
        # Seed a library so there's a file to compare against
        _seed_library(tmp_path, {"ExistingPerson": 1})
        before = library_path.read_bytes()

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_rebuild(["--dry-run"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        # Library file unchanged
        assert library_path.read_bytes() == before
        out = capsys.readouterr().out
        assert "dry-run" in out.lower()
        assert "rebuilt" in out.lower()

    # ------------------------------------------------------------------ #
    # rebuild — 14. Zero labeled sessions → warning; exit 0               #
    # ------------------------------------------------------------------ #

    def test_rebuild_no_labeled_sessions(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """No labeled sessions → print 'No labeled sessions found'; exit 0."""
        import scarecrow.speaker_bootstrap as sb

        # Empty recordings dir — no sessions at all
        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_rebuild([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        out = capsys.readouterr().out
        assert "no labeled sessions" in out.lower()
        # Library file must NOT be created
        assert not (tmp_path / "known_speakers.json").exists()

    # ------------------------------------------------------------------ #
    # rebuild — 15. Model mismatch cleared by rebuild                     #
    # ------------------------------------------------------------------ #

    def test_rebuild_clears_model_mismatch(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Old embedding_model in library file is replaced by rebuild."""
        import scarecrow.speaker_bootstrap as sb

        # Write a mismatched library
        library_path = tmp_path / "known_speakers.json"
        mismatched = {
            "version": 1,
            "embedding_model": "old-model/v0",
            "thresholds": {"T_high": 0.70, "T_low": 0.55},
            "speakers": {},
        }
        library_path.write_text(json.dumps(mismatched), encoding="utf-8")

        # Write one labeled session with the CURRENT model embeddings
        session_dir = tmp_path / "2026-05-04_10-00-00"
        session_dir.mkdir()
        _write_rebuild_fixture(session_dir, "Dave", n_clusters=1, duration_s=10.0)

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_rebuild([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        data = json.loads(library_path.read_text(encoding="utf-8"))
        # Model mismatch cleared — embedding_model is now the current model
        assert data["embedding_model"] == _CURRENT_MODEL, (
            f"Expected {_CURRENT_MODEL!r}, got {data['embedding_model']!r}"
        )
        assert "Dave" in data["speakers"]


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

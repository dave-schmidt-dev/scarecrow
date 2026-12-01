"""precompute_session behavior that mocks the diarization pipeline."""

from __future__ import annotations

import json
from pathlib import Path
from typing import ClassVar

import numpy as np
import pytest

import scarecrow.diarizer
from scarecrow.speaker_bootstrap import (
    _CURRENT_MODEL,
    PrecomputeOutcome,
    _inject_speakers_note_if_absent,
    _rename_to_bak,
    _restore_baks,
    precompute_session,
)
from tests._speaker_bootstrap_support import (
    _complete_transcript,
    _write_diar_sidecar,
    _write_emb_sidecar,
    _write_transcript,
)


@pytest.fixture(autouse=True)
def _skip_audio_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    """These fakes ignore pipeline input, so the audio stubs are never decoded."""
    from scarecrow.diarizer import diar_pipeline

    monkeypatch.setattr(diar_pipeline, "_load_waveform", lambda path: {"path": path})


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
# 19. Successful precompute — new sidecars written, old ones backed up
# ---------------------------------------------------------------------------


class TestPrecomputeSuccessful:
    _SPEAKERS_EVENTS: ClassVar[list[dict]] = [
        {"type": "note", "tag": "SPEAKERS", "text": "sys:Mira,Jordan"}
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
                [{"type": "note", "tag": "SPEAKERS", "text": "sys:Mira"}]
            ),
        )
        _patch_pipeline(monkeypatch, tmp_path, labels=["SPEAKER_00"])

        result = precompute_session(tmp_path, force=True)
        assert result.outcome == PrecomputeOutcome.DONE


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

"""
_run_diarization return shape and diarize_session embeddings-sidecar integration,
including the CPU/mps torch fake.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from typing import ClassVar

import numpy as np
import pytest

import scarecrow.diarizer
from scarecrow.diarizer import (
    _diarization_path,
    _embeddings_path,
    _run_diarization,
    diar_pipeline,
)


@pytest.fixture(autouse=True)
def _skip_audio_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    """These fakes ignore pipeline input, so the audio stubs are never decoded."""
    monkeypatch.setattr(diar_pipeline, "_load_waveform", lambda path: {"path": path})


# ---------------------------------------------------------------------------
# Embeddings sidecar — fake pipeline helpers
# ---------------------------------------------------------------------------


class _FakeSegment:
    """Minimal pyannote Segment-shaped object."""

    def __init__(self, start: float, end: float) -> None:
        self.start = start
        self.end = end


class _FakeAnnotation:
    def __init__(
        self,
        tracks: list[tuple],
        labels: list[str],
    ) -> None:
        self._tracks = tracks  # [(Segment, trackname, label), ...]
        self._labels = labels  # ordered list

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
    """Build a _FakeDiarizeOutput with sensible track defaults."""
    if segments is None:
        segments = [
            (_FakeSegment(i * 10.0, i * 10.0 + 9.0), f"track{i}", lbl)
            for i, lbl in enumerate(labels)
        ]
    annotation = _FakeAnnotation(segments, labels)
    return _FakeDiarizeOutput(annotation, embeddings)


# ---------------------------------------------------------------------------
# _run_diarization unit tests (no pipeline loading, no I/O)
# ---------------------------------------------------------------------------


class TestRunDiarizationReturnShape:
    """_run_diarization returns (segments, labels, embeddings) tuple."""

    def test_two_cluster_output_returns_tuple(self) -> None:
        labels = ["SPEAKER_00", "SPEAKER_01"]
        emb = np.random.default_rng(0).standard_normal((2, 256))
        output = _make_fake_output(labels, emb)
        pipeline = _FakePipeline(output)

        segments, ret_labels, ret_emb = _run_diarization(
            pipeline, Path("/fake/audio.wav"), num_speakers=2
        )
        assert isinstance(segments, list)
        assert ret_labels == labels
        assert ret_emb is not None
        assert ret_emb.shape == (2, 256)

    def test_none_embeddings_passed_through(self) -> None:
        labels = ["SPEAKER_00"]
        output = _make_fake_output(labels, None)
        pipeline = _FakePipeline(output)

        _, _, ret_emb = _run_diarization(
            pipeline, Path("/fake/audio.wav"), num_speakers=1
        )
        assert ret_emb is None

    def test_empty_shape_embeddings_returned_as_none(self) -> None:
        labels = ["SPEAKER_00"]
        emb = np.zeros((0, 256))
        output = _make_fake_output(labels, emb)
        pipeline = _FakePipeline(output)

        _, _, ret_emb = _run_diarization(
            pipeline, Path("/fake/audio.wav"), num_speakers=1
        )
        assert ret_emb is None

    def test_shape_mismatch_returns_none_with_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        labels = ["SPEAKER_00", "SPEAKER_01"]
        # 3 rows but only 2 labels — mismatch
        emb = np.random.default_rng(1).standard_normal((3, 256))
        output = _make_fake_output(labels, emb)
        pipeline = _FakePipeline(output)

        with caplog.at_level(logging.WARNING, logger="scarecrow.diarizer"):
            _, _, ret_emb = _run_diarization(
                pipeline, Path("/fake/audio.wav"), num_speakers=2
            )

        assert ret_emb is None
        assert any("mismatch" in r.message.lower() for r in caplog.records)

    def test_zero_norm_row_preserved(self) -> None:
        """Zero-norm rows passed through as-is (V5: NaN guard is downstream's job)."""
        labels = ["SPEAKER_00", "SPEAKER_01"]
        emb = np.array(
            [np.zeros(256), np.random.default_rng(2).standard_normal(256)],
            dtype=np.float64,
        )
        output = _make_fake_output(labels, emb)
        pipeline = _FakePipeline(output)

        _, _, ret_emb = _run_diarization(
            pipeline, Path("/fake/audio.wav"), num_speakers=2
        )
        assert ret_emb is not None
        assert np.all(ret_emb[0] == 0.0)


# ---------------------------------------------------------------------------
# Embeddings sidecar — diarize_session integration tests
# ---------------------------------------------------------------------------


class TestEmbeddingsSidecar:
    """diarize_session writes/omits embeddings sidecars correctly."""

    _SPEAKERS_EVENTS: ClassVar[list[dict]] = [
        {"type": "note", "tag": "SPEAKERS", "text": "sys:Mira,Jordan"}
    ]

    def _patch_session(
        self,
        monkeypatch: pytest.MonkeyPatch,
        session_dir: Path,
        *,
        n_segments: int = 1,
        labels: list[str] | None = None,
        embeddings=None,
    ) -> None:
        """Wire up fake pipeline + mono-audio helpers for diarize_session."""
        if labels is None:
            labels = ["SPEAKER_00", "SPEAKER_01"]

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

        # Create empty audio stubs so _audio_path().exists() returns True
        for seg in range(1, n_segments + 1):
            if seg == 1:
                (session_dir / "audio_sys.wav").touch()
            else:
                (session_dir / f"audio_sys_seg{seg}.wav").touch()

    def test_embeddings_sidecar_written_with_correct_labels(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """2-cluster output → sidecar written; labels match annotation.labels()."""
        from scarecrow.diarizer import diarize_session

        labels = ["SPEAKER_00", "SPEAKER_01"]
        emb = np.random.default_rng(0).standard_normal((2, 256))

        self._patch_session(monkeypatch, tmp_path, labels=labels, embeddings=emb)

        result = diarize_session(
            tmp_path, n_segments=1, events=self._SPEAKERS_EVENTS, sys_audio_enabled=True
        )
        assert result is True

        emb_file = _embeddings_path(tmp_path, "sys", 1)
        assert emb_file.exists(), "Embeddings sidecar should have been written"

        data = json.loads(emb_file.read_text(encoding="utf-8"))
        assert data["labels"] == labels
        assert len(data["embeddings"]) == 2
        assert len(data["embeddings"][0]) == 256

    def test_cpu_diarization_cleanup_does_not_touch_mps(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CPU diarization must not enter torch.mps cleanup."""
        from scarecrow.diarizer import diarize_session

        class _TorchMps:
            @staticmethod
            def empty_cache() -> None:
                raise AssertionError("CPU diarization touched torch.mps.empty_cache")

        class _Torch:
            mps = _TorchMps()

        self._patch_session(monkeypatch, tmp_path, embeddings=None)
        monkeypatch.setitem(sys.modules, "torch", _Torch())

        result = diarize_session(
            tmp_path, n_segments=1, events=self._SPEAKERS_EVENTS, sys_audio_enabled=True
        )

        assert result is True

    def test_none_embeddings_no_sidecar_diarization_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """embeddings=None → diarization sidecar written, no embeddings sidecar."""
        from scarecrow.diarizer import diarize_session

        self._patch_session(monkeypatch, tmp_path, embeddings=None)

        result = diarize_session(
            tmp_path, n_segments=1, events=self._SPEAKERS_EVENTS, sys_audio_enabled=True
        )
        assert result is True

        diar_file = _diarization_path(tmp_path, "sys", 1)
        assert diar_file.exists(), "Diarization sidecar must still be written"

        emb_file = _embeddings_path(tmp_path, "sys", 1)
        assert not emb_file.exists(), "No embeddings sidecar when embeddings is None"

    def test_empty_embeddings_no_sidecar_diarization_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Empty (0,256) embeddings → no embeddings sidecar; diarization written."""
        from scarecrow.diarizer import diarize_session

        emb = np.zeros((0, 256))
        self._patch_session(monkeypatch, tmp_path, embeddings=emb)

        result = diarize_session(
            tmp_path, n_segments=1, events=self._SPEAKERS_EVENTS, sys_audio_enabled=True
        )
        assert result is True

        assert _diarization_path(tmp_path, "sys", 1).exists()
        assert not _embeddings_path(tmp_path, "sys", 1).exists()

    def test_none_embeddings_debug_log_produced(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Debug log message emitted when embeddings are absent."""
        from scarecrow.diarizer import diarize_session

        self._patch_session(monkeypatch, tmp_path, embeddings=None)

        with caplog.at_level(logging.DEBUG, logger="scarecrow.diarizer"):
            diarize_session(
                tmp_path,
                n_segments=1,
                events=self._SPEAKERS_EVENTS,
                sys_audio_enabled=True,
            )

        assert any(
            "skipping embeddings sidecar" in r.message.lower() for r in caplog.records
        )

    def test_zero_norm_row_written_to_sidecar(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Zero-norm rows written to sidecar as-is (V5: NaN guard is downstream's)."""
        from scarecrow.diarizer import diarize_session

        labels = ["SPEAKER_00", "SPEAKER_01", "SPEAKER_02"]
        real_row = np.random.default_rng(3).standard_normal(256)
        emb = np.stack([np.zeros(256), real_row, real_row * 0.5])

        self._patch_session(monkeypatch, tmp_path, labels=labels, embeddings=emb)

        diarize_session(
            tmp_path, n_segments=1, events=self._SPEAKERS_EVENTS, sys_audio_enabled=True
        )

        data = json.loads(
            _embeddings_path(tmp_path, "sys", 1).read_text(encoding="utf-8")
        )
        assert data["embeddings"][0] == [0.0] * 256

    def test_label_embedding_mismatch_no_embeddings_sidecar(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Labels=2 but embeddings (3,256) → no embeddings sidecar; diar written."""
        from scarecrow.diarizer import diarize_session

        labels = ["SPEAKER_00", "SPEAKER_01"]
        emb = np.random.default_rng(4).standard_normal((3, 256))  # mismatch

        self._patch_session(monkeypatch, tmp_path, labels=labels, embeddings=emb)

        with caplog.at_level(logging.WARNING, logger="scarecrow.diarizer"):
            result = diarize_session(
                tmp_path,
                n_segments=1,
                events=self._SPEAKERS_EVENTS,
                sys_audio_enabled=True,
            )

        assert result is True
        assert _diarization_path(tmp_path, "sys", 1).exists()
        assert not _embeddings_path(tmp_path, "sys", 1).exists()
        assert any("mismatch" in r.message.lower() for r in caplog.records)

    def test_cleanup_removes_embeddings_sidecars(self, tmp_path: Path) -> None:
        """_cleanup_diarization_files also removes embeddings_*.json files."""
        from scarecrow.diarizer import _cleanup_diarization_files

        diar = _diarization_path(tmp_path, "sys", 1)
        emb = _embeddings_path(tmp_path, "sys", 1)
        diar.write_text("{}", encoding="utf-8")
        emb.write_text("{}", encoding="utf-8")

        _cleanup_diarization_files(tmp_path)

        assert not diar.exists(), "Diarization sidecar should be removed"
        assert not emb.exists(), "Embeddings sidecar should be removed"

    def test_multi_segment_embeddings_path_naming(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Multi-segment naming: seg1 → embeddings_sys.json, seg2 → …_seg2.json."""
        from scarecrow.diarizer import diarize_session

        labels = ["SPEAKER_00", "SPEAKER_01"]
        emb = np.random.default_rng(5).standard_normal((2, 256))
        n_segments = 2

        # Need a new output per call since the pipeline is stateless here;
        # same output object works fine (same labels/embeddings for both segs).
        output = _make_fake_output(labels, emb)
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

        # Create audio stubs for both segments
        (tmp_path / "audio_sys.wav").touch()
        (tmp_path / "audio_sys_seg2.wav").touch()

        events = [{"type": "note", "tag": "SPEAKERS", "text": "sys:Mira,Jordan"}]
        result = diarize_session(
            tmp_path,
            n_segments=n_segments,
            events=events,
            sys_audio_enabled=True,
        )
        assert result is True

        assert _embeddings_path(tmp_path, "sys", 1).exists(), (
            "embeddings_sys.json must exist for seg 1"
        )
        assert _embeddings_path(tmp_path, "sys", 2).exists(), (
            "embeddings_sys_seg2.json must exist for seg 2"
        )
        assert _embeddings_path(tmp_path, "sys", 1).name == "embeddings_sys.json"
        assert _embeddings_path(tmp_path, "sys", 2).name == "embeddings_sys_seg2.json"

    def test_embeddings_sidecar_write_failure_does_not_abort_diarization(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """OSError on embeddings sidecar write must not abort diarization."""
        from pathlib import Path as _Path

        from scarecrow.diarizer import diarize_session

        labels = ["SPEAKER_00", "SPEAKER_01"]
        emb = np.random.default_rng(99).standard_normal((2, 256))

        self._patch_session(monkeypatch, tmp_path, labels=labels, embeddings=emb)

        from scarecrow.diarizer import session_run

        original_write_text = session_run.atomic_write_text

        def _selective_write_text(path, data, *args, **kwargs):
            name = _Path(path).name
            if name.startswith("embeddings_") and name.endswith(".json"):
                raise OSError("disk full")
            return original_write_text(path, data, *args, **kwargs)

        monkeypatch.setattr(session_run, "atomic_write_text", _selective_write_text)

        with caplog.at_level(logging.ERROR, logger="scarecrow.diarizer"):
            result = diarize_session(
                tmp_path,
                n_segments=1,
                events=self._SPEAKERS_EVENTS,
                sys_audio_enabled=True,
            )

        assert result is True, (
            "diarize_session must return True despite sidecar write failure"
        )
        assert _diarization_path(tmp_path, "sys", 1).exists(), (
            "Diarization sidecar must still be written"
        )
        assert not _embeddings_path(tmp_path, "sys", 1).exists(), (
            "Embeddings sidecar must not exist after write failure"
        )
        assert any(
            "failed to write embeddings sidecar" in r.message.lower()
            for r in caplog.records
        ), "Expected log message about failed embeddings sidecar write"

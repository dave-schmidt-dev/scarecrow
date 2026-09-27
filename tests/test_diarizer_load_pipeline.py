"""_load_pipeline device-probe and MPS-to-CPU fallback behavior."""

from __future__ import annotations

import logging
import sys
import types

import pytest

import scarecrow.diarizer

# ---------------------------------------------------------------------------
# _load_pipeline — MPS->CPU fallback and the guarded embedder device probe
# ---------------------------------------------------------------------------


class _FakePipelineForLoad:
    """Stand-in for a pyannote Pipeline instance, as seen by _load_pipeline."""

    def __init__(self, *, fail_mps: bool = False, embedding: object = None) -> None:
        self._fail_mps = fail_mps
        self.to_calls: list[str] = []
        if embedding is not None:
            self._embedding = embedding

    def to(self, device) -> None:
        self.to_calls.append(device.type)
        if self._fail_mps and device.type == "mps":
            raise RuntimeError(
                "Placeholder storage has not been allocated on MPS device!"
            )


class _EmbeddingUnknownCheckpointShape:
    """An embedder wrapper matching neither the torch (``model_``) nor the
    ONNX (``session_``) checkpoint shape, and whose attribute access raises
    something other than AttributeError — exercising the probe's broad
    exception guard rather than getattr()'s built-in default handling."""

    device = "unrecognized-device-repr"

    def __getattr__(self, name: str):
        if name in ("model_", "session_"):
            raise RuntimeError(f"no attribute path for {name!r} on this checkpoint")
        raise AttributeError(name)


def _patch_pyannote_pipeline_cls(
    monkeypatch: pytest.MonkeyPatch, fake_pipeline: _FakePipelineForLoad
) -> None:
    """Stub out ``pyannote.audio.Pipeline.from_pretrained`` at import time.

    ``_load_pipeline`` does ``from pyannote.audio import Pipeline`` inside
    the function body, so a module-level fake in ``sys.modules`` is what
    that import statement picks up — same pattern as the ``torch`` fakes
    above. This avoids any real model download / HF network access.
    """
    fake_module = types.SimpleNamespace(
        Pipeline=types.SimpleNamespace(
            from_pretrained=lambda model_id, token=None: fake_pipeline
        )
    )
    monkeypatch.setitem(sys.modules, "pyannote.audio", fake_module)


class TestLoadPipeline:
    """_load_pipeline: untested MPS->CPU fallback branch + device probe."""

    def test_load_pipeline_mps_to_cpu_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """.to('mps') raising RuntimeError falls back to CPU without crashing.

        Covers the currently-untested except-RuntimeError branch.
        """
        fake_pipeline = _FakePipelineForLoad(fail_mps=True)
        _patch_pyannote_pipeline_cls(monkeypatch, fake_pipeline)

        pipeline, device_used = scarecrow.diarizer._load_pipeline("model-id", "mps")

        assert device_used == "cpu"
        assert pipeline is fake_pipeline
        assert fake_pipeline.to_calls == ["mps", "cpu"]

    def test_mps_success_stays_on_mps(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Sanity check: a successful .to('mps') is not redirected to CPU."""
        fake_pipeline = _FakePipelineForLoad(fail_mps=False)
        _patch_pyannote_pipeline_cls(monkeypatch, fake_pipeline)

        pipeline, device_used = scarecrow.diarizer._load_pipeline("model-id", "mps")

        assert device_used == "mps"
        assert pipeline is fake_pipeline
        assert fake_pipeline.to_calls == ["mps"]

    def test_device_probe_never_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Device probe tolerates a missing/unexpected attribute path.

        A checkpoint shape lacking both ``_embedding.model_`` and
        ``_embedding.session_`` (and whose attribute access itself raises)
        must not prevent a successful pipeline load.
        """
        fake_pipeline = _FakePipelineForLoad(
            embedding=_EmbeddingUnknownCheckpointShape()
        )
        _patch_pyannote_pipeline_cls(monkeypatch, fake_pipeline)

        pipeline, device_used = scarecrow.diarizer._load_pipeline("model-id", "mps")

        assert device_used == "mps"
        assert pipeline is fake_pipeline

    def test_device_probe_missing_embedding_attribute(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A pipeline with no ``_embedding`` attribute at all still loads."""
        fake_pipeline = _FakePipelineForLoad()
        _patch_pyannote_pipeline_cls(monkeypatch, fake_pipeline)

        pipeline, device_used = scarecrow.diarizer._load_pipeline("model-id", "mps")

        assert device_used == "mps"
        assert pipeline is fake_pipeline

    def test_device_probe_logs_at_debug(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The probe logs its findings at debug level (not warning/error)."""
        fake_pipeline = _FakePipelineForLoad(
            embedding=_EmbeddingUnknownCheckpointShape()
        )
        _patch_pyannote_pipeline_cls(monkeypatch, fake_pipeline)

        with caplog.at_level(logging.DEBUG, logger="scarecrow.diarizer"):
            scarecrow.diarizer._load_pipeline("model-id", "mps")

        assert any("device probe" in r.message.lower() for r in caplog.records), (
            "Expected a debug-level device probe log record"
        )
        assert not any(r.levelno > logging.DEBUG for r in caplog.records), (
            "Device probe must never log above debug"
        )

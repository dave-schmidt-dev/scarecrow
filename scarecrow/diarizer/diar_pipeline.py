"""Loading and running the pyannote diarization pipeline."""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np

log = logging.getLogger("scarecrow.diarizer")


def _prepare_mono_audio(audio_path: Path, tmp_dir: Path) -> Path:
    """Convert stereo audio to mono WAV in a temp directory.

    Returns the original path if already mono.
    """
    import soundfile as sf

    info = sf.info(str(audio_path))
    if info.channels <= 1:
        return audio_path

    data, sr = sf.read(str(audio_path), dtype="float32", always_2d=True)
    if data.shape[1] > 1:
        data = data.mean(axis=1, keepdims=True)

    tmp_path = tmp_dir / f"{audio_path.stem}_mono.wav"
    sf.write(str(tmp_path), data, sr, subtype="FLOAT")
    return tmp_path


def _load_waveform(audio_path: Path) -> dict:
    """Decode audio into pyannote's in-memory ``{"waveform", "sample_rate"}`` form.

    pyannote 4 decodes file paths with torchcodec, which loads only against a
    matching system FFmpeg; a Homebrew FFmpeg upgrade made every path-based
    call fail with ``NameError: AudioDecoder``. A preloaded waveform skips
    torchcodec entirely, so diarization input depends only on soundfile.
    """
    import soundfile as sf
    import torch

    data, sample_rate = sf.read(str(audio_path), dtype="float32", always_2d=True)
    waveform = torch.from_numpy(np.ascontiguousarray(data.T))
    return {"waveform": waveform, "sample_rate": int(sample_rate)}


def _probe_embedder_device(pipeline: object) -> None:
    """Log the diarization embedder's actual compute device (diagnostic only).

    ``Pipeline.to(device)`` moving the top-level pipeline does not guarantee
    every sub-model landed on that device — notably the ONNX WeSpeaker
    embedder bundled with V3 has no MPS execution provider and silently
    falls back to CPU even while the rest of the pipeline reports "mps".
    This is measure-first diagnostics only: it never changes load behavior.

    The attribute path to the embedder's underlying model is
    checkpoint-specific (``model_`` for torch checkpoints, ``session_`` for
    ONNX checkpoints), so every attribute access is best-effort. Any failure
    here — missing attribute, unexpected shape, whatever — is swallowed and
    logged at debug; a diagnostic must never fail the pipeline load (PM-7).
    """
    try:
        embedding = getattr(pipeline, "_embedding", None)
        if embedding is None:
            log.debug("Device probe: pipeline has no _embedding attribute")
            return

        reported = getattr(embedding, "device", None)
        model = getattr(embedding, "model_", None)
        if model is not None:
            actual = getattr(model, "device", None)
        else:
            session = getattr(embedding, "session_", None)
            actual = session.get_providers() if session is not None else None

        log.debug(
            "Diarization embedder device probe: reported=%s actual=%s",
            reported,
            actual,
        )
    except Exception as exc:
        log.debug("Device probe failed (non-fatal): %s", exc)


def _load_pipeline(model_id: str, device: str):
    """Load pyannote diarization pipeline. Returns (pipeline, device_used)."""
    import os

    import torch
    from pyannote.audio import Pipeline

    # Allow HF Hub network access for model download
    old_offline = os.environ.pop("HF_HUB_OFFLINE", None)
    try:
        hf_token = os.environ.get("HF_TOKEN")
        pipeline = Pipeline.from_pretrained(model_id, token=hf_token)
    finally:
        if old_offline is not None:
            os.environ["HF_HUB_OFFLINE"] = old_offline

    if device == "mps":
        try:
            pipeline.to(torch.device("mps"))
            _probe_embedder_device(pipeline)
            return pipeline, "mps"
        except RuntimeError:
            log.warning("MPS failed, falling back to CPU for diarization")
            pipeline.to(torch.device("cpu"))
            _probe_embedder_device(pipeline)
            return pipeline, "cpu"

    return pipeline, device


def _run_diarization(
    pipeline,
    audio_path: Path,
    num_speakers: int | None,
) -> tuple[list[dict], list[str], np.ndarray | None]:
    """Run diarization on one audio file.

    Returns (segments, labels, embeddings):
      segments: list of {start, end, speaker} dicts (unchanged).
      labels: ordered list of unique speaker labels as returned by
        annotation.labels() — alphabetical (SPEAKER_00, SPEAKER_01, ...).
        Row i of embeddings corresponds to labels[i] (V2).
      embeddings: (N, 256) float numpy array, or None when pyannote
        produces no embeddings (legacy=True, or empty diarization).
        May have zero-norm rows when num_speakers hint exceeds actual
        clusters (V5: NaN guard is downstream's responsibility).
    """
    kwargs: dict = {}
    if num_speakers is not None:
        kwargs["num_speakers"] = num_speakers

    output = pipeline(_load_waveform(audio_path), **kwargs)

    # pyannote 4.x: DiarizeOutput has speaker_diarization + speaker_embeddings
    annotation = getattr(output, "speaker_diarization", output)
    embeddings: np.ndarray | None = getattr(output, "speaker_embeddings", None)
    labels = list(
        annotation.labels()
    )  # alphabetical sort by Annotation.labels() contract

    # Validate row-to-label alignment (defensive: don't crash the live pipeline)
    if embeddings is not None and embeddings.shape[0] != len(labels):
        log.warning(
            "Embeddings shape mismatch: %d rows vs %d labels — discarding embeddings",
            embeddings.shape[0],
            len(labels),
        )
        embeddings = None

    # Treat empty embeddings array (0, 256) same as None
    if embeddings is not None and embeddings.shape[0] == 0:
        embeddings = None

    segments: list[dict] = []
    for turn, _, speaker in annotation.itertracks(yield_label=True):
        segments.append(
            {
                "start": round(turn.start, 3),
                "end": round(turn.end, 3),
                "speaker": speaker,
            }
        )
    return segments, labels, embeddings

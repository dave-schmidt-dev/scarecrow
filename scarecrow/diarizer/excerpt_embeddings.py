"""Exact-excerpt embeddings from the 3.1 canonical PCM artifact.

The embedded buffer is the very buffer (same bytes, same SHA-256) that native
playback receives. Provenance records the exact source span and preprocessing,
so a whole-cluster centroid can never masquerade as an excerpt.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass

from scarecrow.voice_excerpt_audio import PCM_SPEC, CanonicalPCM
from scarecrow.voice_inference_supervisor import VoiceInferenceSupervisor

EXTRACTION_EXCERPT = "excerpt"
PREPROCESSING_REV = "scarecrow.canonical_pcm.v1/no-resample"
SCORING_REV = "cosine.v1"
OVERLAP_POLICY = "no_overlap"


class ExcerptEmbeddingError(ValueError):
    """Embedding refused or the worker result violates provenance."""


@dataclass(frozen=True)
class ExcerptProvenance:
    """Everything a reference must agree on to be comparable and activatable."""

    artifact_sha256: str  # canonical PCM whole-buffer digest (3.1)
    source_digest: str  # producer audio-artifact hash
    source_start_frame: int
    frame_count: int
    sample_rate: int
    channels: int
    overlap_policy: str
    model_id: str
    model_revision: str
    config_digest: str
    extraction_kind: str
    preprocessing_rev: str
    scoring_rev: str
    pcm_spec: str = PCM_SPEC
    calibration_receipt: str = ""

    def as_dict(self) -> dict:
        """JSON-safe mapping."""
        return asdict(self)


@dataclass(frozen=True)
class ExcerptEmbedding:
    """One excerpt vector plus its exact provenance."""

    vector: tuple[float, ...]
    provenance: ExcerptProvenance


def build_provenance(
    pcm: CanonicalPCM,
    supervisor: VoiceInferenceSupervisor,
    *,
    source_digest: str,
    extraction_kind: str = EXTRACTION_EXCERPT,
    overlap_policy: str = OVERLAP_POLICY,
    calibration_receipt: str = "",
) -> ExcerptProvenance:
    """Derive provenance from the artifact metadata and the pinned model."""
    if extraction_kind != EXTRACTION_EXCERPT:
        raise ExcerptEmbeddingError("only exact-excerpt extraction is supported")
    meta, pin = pcm.metadata, supervisor.pin
    return ExcerptProvenance(
        artifact_sha256=meta.sha256,
        source_digest=source_digest,
        source_start_frame=meta.source_start_frame,
        frame_count=meta.frame_count,
        sample_rate=meta.sample_rate,
        channels=meta.channels,
        overlap_policy=overlap_policy,
        model_id=pin.model_id,
        model_revision=pin.revision,
        config_digest=pin.config_digest,
        extraction_kind=extraction_kind,
        preprocessing_rev=PREPROCESSING_REV,
        scoring_rev=SCORING_REV,
        calibration_receipt=calibration_receipt,
    )


def embed_excerpt(
    supervisor: VoiceInferenceSupervisor,
    pcm: CanonicalPCM,
    *,
    source_digest: str,
    timeout_s: float,
    overlap_policy: str = OVERLAP_POLICY,
    calibration_receipt: str = "",
) -> ExcerptEmbedding:
    """Embed one canonical PCM excerpt via the isolated worker (bounded wait)."""
    provenance = build_provenance(
        pcm,
        supervisor,
        source_digest=source_digest,
        overlap_policy=overlap_policy,
        calibration_receipt=calibration_receipt,
    )
    job = supervisor.result(supervisor.submit(pcm), timeout_s)
    if job.state != "done" or job.vector is None:
        raise ExcerptEmbeddingError(job.error or "embedding timed out")
    if not job.vector or not all(math.isfinite(x) for x in job.vector):
        raise ExcerptEmbeddingError("invalid embedding vector")
    return ExcerptEmbedding(tuple(job.vector), provenance)

"""Pure validation, pinning, and score helpers for managed enrollment."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass

import numpy as np

from scarecrow.speaker_library import SpeakerLibrary
from scarecrow.speaker_library.matching import MatchMixin
from scarecrow.speaker_library.primitives import EMBEDDING_DIM, EMBEDDING_MODEL_ID

PREPROCESSING_REV = (
    "scarecrow.canonical_pcm.v1/downmix-mean/pyannote-model-rate-resample"
)
SCORING_REV = "known_speakers.v1/cosine-best-of-n/tier-v1"


class EnrollmentError(ValueError):
    """A selected enrollment cannot be safely qualified or published."""


@dataclass(frozen=True, slots=True)
class EnrollmentModelPin:
    """Exact cache-derived embedder identity and fixed scoring conventions."""

    model_id: str
    revision: str
    config_digest: str
    dimension: int
    normalization: str = "l2_at_score.v1"
    extraction_kind: str = "exact_excerpt"
    preprocessing_revision: str = PREPROCESSING_REV
    scoring_revision: str = SCORING_REV

    def as_dict(self) -> dict:
        """Return a stable JSON-compatible pin."""
        return {
            "model_id": self.model_id,
            "checkpoint_revision": self.revision,
            "dimension": self.dimension,
            "normalization": self.normalization,
            "extraction_kind": self.extraction_kind,
            "preprocessing_revision": self.preprocessing_revision,
            "scoring_revision": self.scoring_revision,
            "config_digest": self.config_digest,
        }


def digest(value: object) -> str:
    """Hash normalized JSON data with strict finite-number handling."""
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def field(value: object, name: str, default=None):
    """Read one trusted internal field from a mapping or typed record."""
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def model_pin(embedder: object) -> EnrollmentModelPin:
    """Require the exact 256-D model identity returned by the loaded child."""
    raw = getattr(embedder, "pin", None)
    if callable(raw):
        raw = raw()
    if hasattr(raw, "as_dict"):
        raw = raw.as_dict()
    if not isinstance(raw, dict):
        raise EnrollmentError("model_pin_unavailable")
    model_id = raw.get("model_id")
    revision = raw.get("checkpoint_revision", raw.get("revision"))
    config_digest = raw.get("config_digest")
    dimension = raw.get("dimension", raw.get("embedding_dim", EMBEDDING_DIM))
    if (
        model_id != EMBEDDING_MODEL_ID
        or not isinstance(revision, str)
        or len(revision) != 40
        or any(ch not in "0123456789abcdef" for ch in revision)
        or not isinstance(config_digest, str)
        or len(config_digest) != 64
        or any(ch not in "0123456789abcdef" for ch in config_digest)
        or type(dimension) is not int
        or dimension != EMBEDDING_DIM
    ):
        raise EnrollmentError("unsupported_model_pin")
    return EnrollmentModelPin(model_id, revision, config_digest, dimension)


def pcm_array(evidence: object) -> tuple[np.ndarray, float]:
    """Verify and downmix exact canonical PCM without resampling."""
    pcm = field(evidence, "canonical_pcm")
    meta = field(pcm, "metadata")
    data = field(pcm, "data")
    if not isinstance(data, bytes):
        raise EnrollmentError("audio_unavailable")
    rate = field(meta, "sample_rate")
    channels = field(meta, "channels")
    frames = field(meta, "frame_count")
    pcm_digest = field(meta, "sha256")
    if (
        type(rate) is not int
        or rate <= 0
        or type(channels) is not int
        or channels not in (1, 2)
        or type(frames) is not int
        or frames <= 0
        or len(data) != frames * channels * 4
        or not isinstance(pcm_digest, str)
        or hashlib.sha256(data).hexdigest() != pcm_digest
    ):
        raise EnrollmentError("audio_binding_invalid")
    samples = np.frombuffer(data, dtype="<f4").reshape(frames, channels)
    if not np.isfinite(samples).all():
        raise EnrollmentError("audio_non_finite")
    mono = samples.mean(axis=1, dtype=np.float64).astype(np.float32)
    return mono, frames / rate


def quality(evidence: object, *, minimum_duration_seconds: float = 5.0) -> str | None:
    """Reject short, silent, clipped, or extremely low-energy speech spans."""
    mono, duration_s = pcm_array(evidence)
    if duration_s < minimum_duration_seconds:
        return f"duration_below_{int(minimum_duration_seconds)}s"
    if duration_s > 30.0:
        return "duration_over_30s"
    if not mono.size:
        return "empty_audio"
    peak = float(np.max(np.abs(mono)))
    if peak < 1e-3:
        return "silence"
    if float(np.mean(np.abs(mono) >= 0.999)) >= 0.001:
        return "clipping"
    rate = field(field(field(evidence, "canonical_pcm"), "metadata"), "sample_rate")
    frame_samples = max(1, round(rate * 0.02))
    complete = mono[: (len(mono) // frame_samples) * frame_samples]
    if complete.size:
        levels = np.sqrt(
            np.mean(
                complete.reshape(-1, frame_samples).astype(np.float64) ** 2,
                axis=1,
            )
        )
        active_seconds = int(np.count_nonzero(levels >= 0.003)) * frame_samples / rate
        if active_seconds < 1.0:
            return "insufficient_speech_energy"
    return None


def evidence_fingerprint(evidence: object) -> dict:
    """Bind the exact correction, source map, audio span, and PCM bytes."""
    names = (
        "recording_id",
        "entry_id",
        "library_person_id",
        "remember",
        "correction_provenance",
        "human_confirmed",
        "speaker_corrected_from",
        "source_kind",
        "source_digest",
        "document_revision",
        "projection_digest",
        "turn_audio_map_digest",
        "evidence_digest",
        "source",
        "channel",
        "segment_id",
        "audio_asset_id",
        "source_start_frame",
        "start_frame",
        "frame_count",
        "end_frame",
        "sample_rate",
        "channels",
        "source_audio_sha256",
        "stored_asset_sha256",
        "source_audio_identity",
        "pcm_sha256",
        "overlap_status",
        "speaker_label",
        "precision",
    )
    result = {key: field(evidence, key) for key in names}
    locator = field(evidence, "locator")
    if isinstance(locator, dict):
        result["locator"] = locator
    pcm_meta = field(field(evidence, "canonical_pcm"), "metadata")
    if pcm_meta is not None:
        result["canonical_pcm_sha256"] = field(pcm_meta, "sha256")
        result["canonical_pcm_frames"] = field(pcm_meta, "frame_count")
        result["canonical_pcm_rate"] = field(pcm_meta, "sample_rate")
        result["canonical_pcm_channels"] = field(pcm_meta, "channels")
    return result


def validate_evidence(
    evidence: object,
    person_id: str,
    *,
    minimum_duration_seconds: float = 5.0,
) -> str | None:
    """Require a confirmed link, complete audio proof and sufficient duration."""
    if (
        field(evidence, "library_person_id") != person_id
        or field(evidence, "human_confirmed") is not True
        or field(evidence, "remember") is not True
    ):
        return "person_binding_unconfirmed"
    if field(evidence, "overlap_status") != "no_overlap":
        return "overlap_unverified"
    if not all(
        isinstance(field(evidence, name), str) and field(evidence, name)
        for name in (
            "source_digest",
            "projection_digest",
            "turn_audio_map_digest",
            "evidence_digest",
        )
    ):
        return "source_binding_incomplete"
    source_hash = field(evidence, "source_audio_sha256")
    if (
        not isinstance(source_hash, str)
        or len(source_hash) != 64
        or any(ch not in "0123456789abcdef" for ch in source_hash)
    ):
        return "source_digest_unavailable"
    return quality(evidence, minimum_duration_seconds=minimum_duration_seconds)


def vector(embedder: object, evidence: object) -> np.ndarray:
    """Embed one verified excerpt and require the library's exact dimension."""
    mono, _duration = pcm_array(evidence)
    rate = field(field(field(evidence, "canonical_pcm"), "metadata"), "sample_rate")
    values = np.asarray(embedder.embed(mono, rate), dtype=np.float64)
    if values.shape != (EMBEDDING_DIM,) or not np.isfinite(values).all():
        raise EnrollmentError("embedding_dimension_or_values_invalid")
    if float(np.linalg.norm(values)) <= 0.0:
        raise EnrollmentError("embedding_zero_norm")
    return values


def validate_library(library: SpeakerLibrary) -> tuple[dict[str, list[dict]], set[str]]:
    """Require V1 model compatibility and traceable historical session IDs."""
    if (
        not library.available
        or library.schema_version != 1
        or library.embedding_model != EMBEDDING_MODEL_ID
        or not library.model_matches()
    ):
        raise EnrollmentError("unsupported_or_unavailable_library")
    speakers = {key: list(values) for key, values in library._speakers.items()}
    sessions: set[str] = set()
    for samples in speakers.values():
        for sample in samples:
            vector_data = sample.get("embedding")
            meta = sample.get("meta")
            if (
                not isinstance(vector_data, list)
                or len(vector_data) != EMBEDDING_DIM
                or not all(
                    isinstance(x, (int, float)) and math.isfinite(x)
                    for x in vector_data
                )
                or not isinstance(meta, dict)
                or meta.get("embedding_model") != EMBEDDING_MODEL_ID
                or not isinstance(meta.get("session"), str)
                or not meta["session"]
            ):
                raise EnrollmentError("legacy_library_evidence_incomplete")
            sessions.add(meta["session"])
    return speakers, sessions


def result_counts(
    library: SpeakerLibrary,
    vectors: tuple[np.ndarray, ...],
    labels: tuple[str, ...],
    member_to_person: dict[str, str],
    target_person: str,
    corrected_origins: list[dict],
) -> dict:
    """Count high-confidence predictions using the current V1 matcher."""
    outcomes = {
        "correct": 0,
        "wrong": 0,
        "rejected": 0,
        "positive_correct": 0,
        "negative_correct": 0,
        "false_accepts": 0,
    }
    for vector_data, expected in zip(vectors, labels, strict=True):
        # Use the requested in-memory snapshot. ``SpeakerLibrary.match`` is
        # intentionally freshness-aware and reloads persisted data, which
        # would hide the proposed, not-yet-written sample from the after score.
        matches = MatchMixin.match(
            library, vector_data, corrected_origins=corrected_origins
        )
        predicted = None
        if matches and matches[0].tier == "high":
            predicted = member_to_person.get(
                matches[0].name, f"member:{matches[0].name}"
            )
        if predicted is None:
            outcomes["rejected"] += 1
        elif predicted == expected:
            outcomes["correct"] += 1
            if expected == target_person:
                outcomes["positive_correct"] += 1
            else:
                outcomes["negative_correct"] += 1
        else:
            outcomes["wrong"] += 1
        if expected != target_person and predicted == target_person:
            outcomes["false_accepts"] += 1
    return outcomes


def corrected_origins(evidence: tuple[object, ...]) -> list[dict]:
    """Build only the source coordinates needed to quarantine reviewed samples."""
    return [
        {
            "recording_id": field(item, "recording_id"),
            "run_id": field(item, "run_id"),
            "segment_id": field(item, "segment_id"),
            "source": field(item, "source"),
            "cluster_label": field(item, "cluster_label"),
        }
        for item in evidence
    ]

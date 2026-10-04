"""Preliminary schema descriptors, receipts, and pure JSON validation primitives."""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

SCHEMA_VERSION = 1
COMPATIBILITY_FIELDS = (
    "model_id",
    "checkpoint_revision",
    "dimension",
    "normalization",
    "extraction_kind",
    "preprocessing_revision",
    "scoring_revision",
    "calibration_receipt_id",
)
CLOCK_FIELDS = (
    "schema_version",
    "recording_id",
    "capture_generation",
    "clock_epoch_id",
    "source",
    "segment_id",
    "audio_asset_id",
    "sample_rate",
    "channel_layout",
    "archive_sample_start",
    "sample_count",
    "monotonic_start_ns",
    "monotonic_end_ns",
    "routing_revision",
    "aec_revision",
    "availability",
    "config_digest",
)
PROJECTION_FIELDS = (
    "schema_version",
    "recording_id",
    "base_revision",
    "current_revision",
    "source_prefix",
    "source_checkpoint",
    "mapping",
    "mapping_digest",
    "effective_fields",
    "visibility",
    "selected_summary_version_id",
    "human_history",
    "machine_stream",
    "projection_digest",
)
EXCERPT_FIELDS = (
    "schema_version",
    "recording_id",
    "audio_asset_id",
    "source_digest",
    "archive_sample_start",
    "sample_count",
    "sample_rate",
    "channel_layout",
    "artifact_id",
    "pcm_digest",
    "pcm_format",
    "compatibility",
    "membership",
    "pages",
    "excerpt_digest",
)
ENTRY_FIELDS = (
    "recording_id",
    "partition",
    "source_id",
    "source_digest",
    "excerpt_id",
    "excerpt_digest",
    "clock",
    "span_map",
    "projection",
    "excerpt",
    "reference_words",
    "hypothesis_words",
    "gold_segments",
    "hypothesis_segments",
    "gold_names",
    "hypothesis_names",
    "provenance",
    "gold_digest",
)
CORPUS_FIELDS = (
    "schema_version",
    "schema_hash",
    "compatibility",
    "expected_compatibility",
    "artifact_hashes",
    "entries",
    "seed",
)
# Task31.1 pins preliminary version 1; corrected rules/fields change its hash.
# Rules and required-field names are receipt-bound; validators enforce them.
SCHEMAS = {
    "compatibility": {
        "required": COMPATIBILITY_FIELDS,
        "rules": {
            "normalization": ["l2", "none"],
            "extraction_kind": ["exact_excerpt", "legacy_centroid"],
            "unknown": "null or unknown retained, never eligible",
            "thresholds": "exact tuple equality only",
        },
    },
    "clock": {
        "required": CLOCK_FIELDS,
        "rules": {
            "positions": "nonnegative integers or null with unknown_reason/evidence_kind",
            "channel_layout": "ordered unique nonempty channel names",
            "availability": ["available", "partial", "unavailable"],
            "duration": "positive sample_count; sample/ns duration within 1ns",
        },
    },
    "span_map": {
        "required": ("frozen", "spans", "digest"),
        "rules": {
            "order": "contiguous positions within segment/epoch; explicit unavailable gaps",
            "membership": "batch spans never establish word or whole-entry membership",
            "transitions": "unresolved clock changes survive null/unavailable spans; "
            "available resumption requires verified_clock_offset/offset_receipt_id",
        },
    },
    "projection": {
        "required": PROJECTION_FIELDS,
        "rules": {
            "digests": "canonical mapping and projection payload excluding projection_digest",
            "history": "retained_operations/base_revision/earliest_undoable_revision/"
            "retained_count/retained_bytes/compaction_state; <=100 ops and <=2MiB",
            "machine": "separate checkpoint/deltas/byte_budget; bounded canonical bytes",
        },
    },
    "excerpt": {
        "required": EXCERPT_FIELDS,
        "rules": {
            "membership": "exact singleton speaker confirmed; never batch membership",
            "pcm_format": "required f32le_interleaved; immutable float32 little-endian "
            "interleaved PCM; channels 1 or 2; sample_count * channels * 4 bytes",
            "pages": "artifact_id/pcm_digest/cursor/offset/byte_count; contiguous ordered "
            "offsets/cursors; offsets and byte counts aligned to 4 * channels; "
            "positive <=64KiB raw per page and <256KiB JSON; exact total PCM bytes",
            "bounds": "contained available source samples with matching channels/rate",
        },
    },
    "entry": {
        "required": ENTRY_FIELDS,
        "rules": {
            "gold": "explicit words/segments/names bound by gold_digest and provenance",
            "partition": ["train", "calibration", "held_out"],
            "leakage": "recording/source identity or digest/excerpt identity or digest "
            "must not cross partitions; reused source ID or digest must have one recording ID",
        },
    },
    "corpus": {
        "required": CORPUS_FIELDS,
        "rules": {
            "drift": "schema hash, exact compatibility tuple and supplied artifact hashes",
            "qualification": "synthetic arithmetic only; >=3 held-out recording groups",
            "lexical": "zero aggregate reference denominator is UNQUALIFIED",
            "der": "global_one_to_one_v1; maximum total overlap; fixed recording mapping; "
            "explicit consistent common archive/source-clock coordinates across excerpts; "
            "zero collar; overlap included; duplicate speaker tracks unioned",
            "names": "all maximum-overlap ties are unknown; names never select mapping",
            "finite": "recursively reject nonfinite values including preserved extras",
        },
    },
}
BASELINE_RECIPES = {
    "asr": {"model_id": "mlx-community/parakeet-tdt-1.1b", "revision": None},
    "diarizer": {"model_id": "pyannote/speaker-diarization-3.1", "revision": None},
    "v2TDT": {"model_id": None, "revision": None},
    "Community1": {
        "model_id": "pyannote/speaker-diarization-community-1",
        "revision": None,
    },
}


class EvidenceError(ValueError):
    """Invalid or insufficient supplied evidence; never a readiness decision."""


def canonical_bytes(value: Any) -> bytes:
    """Encode finite JSON deterministically, without reading any external asset."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def digest(value: Any) -> str:
    """Return the SHA-256 of canonical JSON."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


SCHEMA_HASH = digest({"schema_version": SCHEMA_VERSION, "schemas": SCHEMAS})


def schema_receipt() -> dict:
    """Publish the exact preliminary contract identity and required fields."""
    return {
        "schema_version": SCHEMA_VERSION,
        "schema_hash": SCHEMA_HASH,
        "required_fields": {
            key: list(value["required"]) for key, value in SCHEMAS.items()
        },
    }


def require(condition: bool, message: str) -> None:
    """Reject evidence with a useful reason."""
    if not condition:
        raise EvidenceError(message)


def validate_finite(value: Any) -> None:
    """Reject nonfinite values recursively while preserving every supplied field."""
    if isinstance(value, float):
        require(math.isfinite(value), "nonfinite JSON value")
    elif isinstance(value, dict):
        for item in value.values():
            validate_finite(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            validate_finite(item)


def fields(value: Any, required: tuple, label: str) -> None:
    validate_finite(value)
    require(isinstance(value, dict), f"{label}: expected object")
    require(set(required) <= value.keys(), f"{label}: missing required fields")


def text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def integer(value: Any, minimum: int = 0) -> bool:
    return type(value) is int and value >= minimum


def number(value: Any) -> bool:
    return type(value) in (float, int) and math.isfinite(value)


def hash_value(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdef" for c in value)
    )


def bound(value: dict, payload_key: str, digest_key: str) -> None:
    require(
        hash_value(value[digest_key])
        and value[digest_key] == digest(value[payload_key]),
        f"{digest_key}: drift",
    )


def self_bound(value: dict, key: str) -> None:
    require(
        hash_value(value[key])
        and value[key] == digest({k: v for k, v in value.items() if k != key}),
        f"{key}: drift",
    )


def validate_compatibility(value: dict, *, eligible: bool = True) -> None:
    """Distinct extraction routes require distinct complete calibration tuples."""
    fields(value, COMPATIBILITY_FIELDS, "compatibility")
    for key in COMPATIBILITY_FIELDS:
        if key != "dimension":
            require(value[key] is None or text(value[key]), f"compatibility: {key}")
        if eligible:
            require(
                value[key] is not None and value[key] != "unknown",
                f"compatibility: unresolved {key}",
            )
    require(
        integer(value["dimension"], 1) or (not eligible and value["dimension"] is None),
        "dimension",
    )
    require(value["normalization"] in ("l2", "none", None, "unknown"), "normalization")
    require(
        value["extraction_kind"]
        in ("exact_excerpt", "legacy_centroid", None, "unknown"),
        "extraction_kind",
    )


def compatible(left: dict, right: dict) -> bool:
    """Only fully resolved identical tuples can share calibrated thresholds."""
    try:
        validate_compatibility(left)
        validate_compatibility(right)
    except EvidenceError:
        return False
    return all(left[k] == right[k] for k in COMPATIBILITY_FIELDS)


def validate_segments(value: Any) -> None:
    """Require explicit finite, positive-duration half-open speaker intervals."""
    require(isinstance(value, list), "segments must be a list")
    for segment in value:
        fields(segment, ("start", "end", "speaker"), "segment")
        require(
            number(segment["start"])
            and number(segment["end"])
            and 0 <= segment["start"] < segment["end"]
            and text(segment["speaker"]),
            "invalid speaker interval",
        )

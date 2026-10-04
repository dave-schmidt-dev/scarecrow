"""Versioned synthetic evidence schemas and fail-closed JSON validators.

Digests bind supplied JSON, not external files or runtime/model readiness.
Unknown legacy provenance is retained verbatim and cannot qualify evidence.
"""

from __future__ import annotations

from . import (
    BASELINE_RECIPES as BASELINE_RECIPES,
)
from . import (
    CLOCK_FIELDS as CLOCK_FIELDS,
)
from . import (
    COMPATIBILITY_FIELDS as COMPATIBILITY_FIELDS,
)
from . import (
    CORPUS_FIELDS as CORPUS_FIELDS,
)
from . import (
    ENTRY_FIELDS as ENTRY_FIELDS,
)
from . import (
    EXCERPT_FIELDS as EXCERPT_FIELDS,
)
from . import (
    PROJECTION_FIELDS as PROJECTION_FIELDS,
)
from . import (
    SCHEMA_HASH as SCHEMA_HASH,
)
from . import (
    SCHEMA_VERSION as SCHEMA_VERSION,
)
from . import (
    SCHEMAS as SCHEMAS,
)
from . import (
    EvidenceError as EvidenceError,
)
from . import (
    bound as bound,
)
from . import (
    canonical_bytes as canonical_bytes,
)
from . import compatible as compatible
from . import (
    digest as digest,
)
from . import (
    fields as fields,
)
from . import (
    hash_value as hash_value,
)
from . import (
    integer as integer,
)
from . import (
    number as number,
)
from . import (
    require as require,
)
from . import (
    schema_receipt as schema_receipt,
)
from . import (
    self_bound as self_bound,
)
from . import (
    text as text,
)
from . import validate_compatibility as validate_compatibility
from . import validate_segments as validate_segments


def validate_clock(value: dict) -> None:
    """Validate producer evidence without inferring missing legacy positions."""
    fields(value, CLOCK_FIELDS, "clock")
    require(
        type(value["schema_version"]) is int and value["schema_version"] == 1,
        "clock version",
    )
    for key in (
        "recording_id",
        "clock_epoch_id",
        "source",
        "segment_id",
        "audio_asset_id",
    ):
        require(text(value[key]), f"clock: {key}")
    require(integer(value["capture_generation"]), "capture_generation")
    require(integer(value["sample_rate"], 1), "sample_rate")
    channels = value["channel_layout"]
    require(
        isinstance(channels, list)
        and bool(channels)
        and all(text(c) for c in channels)
        and len(set(channels)) == len(channels),
        "channels",
    )
    require(
        value["availability"] in ("available", "partial", "unavailable"), "availability"
    )
    require(hash_value(value["config_digest"]), "config_digest")
    for key in ("routing_revision", "aec_revision"):
        require(value[key] is None or text(value[key]), key)
    positions = (
        "archive_sample_start",
        "sample_count",
        "monotonic_start_ns",
        "monotonic_end_ns",
    )
    for key in positions:
        require(value[key] is None or integer(value[key]), f"clock: {key}")
    if any(value[k] is None for k in (*positions, "routing_revision", "aec_revision")):
        require(
            text(value.get("unknown_reason")) and text(value.get("evidence_kind")),
            "null provenance requires unknown_reason/evidence_kind",
        )
    if value["availability"] == "available":
        require(
            all(value[k] is not None for k in positions),
            "available clock missing positions",
        )
    if value["sample_count"] is not None:
        require(value["sample_count"] > 0, "empty clock span")
    start, end = value["monotonic_start_ns"], value["monotonic_end_ns"]
    if start is not None and end is not None:
        require(end > start, "invalid clock interval")
        if value["sample_count"] is not None:
            require(
                abs(
                    (end - start) * value["sample_rate"]
                    - value["sample_count"] * 1_000_000_000
                )
                <= value["sample_rate"],
                "sample/clock duration mismatch",
            )


def validate_span_map(value: dict) -> None:
    """Require a frozen, digest-bound ordered map, including explicit gap spans."""
    fields(value, SCHEMAS["span_map"]["required"], "span map")
    require(
        value["frozen"] is True
        and isinstance(value["spans"], list)
        and bool(value["spans"]),
        "span map must be frozen and nonempty",
    )
    bound(value, "spans", "digest")
    previous = None
    last_available_identity = None
    unresolved_transition = False
    identity_keys = ("source", "segment_id", "clock_epoch_id", "capture_generation")
    for span in value["spans"]:
        validate_clock(span)
        identity = tuple(span[k] for k in identity_keys)
        if previous is not None and identity != tuple(
            previous[k] for k in identity_keys
        ):
            unresolved_transition = True
        if span["availability"] == "available":
            if unresolved_transition or (
                last_available_identity is not None
                and identity != last_available_identity
            ):
                require(
                    span.get("evidence_kind") == "verified_clock_offset"
                    and text(span.get("offset_receipt_id")),
                    "new segment needs verified offset",
                )
            last_available_identity = identity
            unresolved_transition = False
        if previous is not None:
            require(
                span["recording_id"] == previous["recording_id"],
                "mixed recording spans",
            )
            if all(
                span[k] == previous[k]
                for k in (
                    "source",
                    "segment_id",
                    "clock_epoch_id",
                    "capture_generation",
                )
            ):
                for start_key, end_key in (
                    ("monotonic_start_ns", "monotonic_end_ns"),
                    ("archive_sample_start", "sample_count"),
                ):
                    end = previous[end_key]
                    if start_key == "archive_sample_start" and end is not None:
                        origin = previous[start_key]
                        end = None if origin is None else origin + end
                    if end is not None and span[start_key] is not None:
                        require(
                            span[start_key] == end, "implicit gap or unordered spans"
                        )
            elif span["availability"] == "available":
                require(
                    span.get("evidence_kind") == "verified_clock_offset"
                    and text(span.get("offset_receipt_id")),
                    "new segment needs verified offset",
                )
        previous = span


def validate_projection(value: dict) -> None:
    """Validate the canonical snapshot wire, separate from any projection API."""
    fields(value, PROJECTION_FIELDS, "projection")
    require(
        type(value["schema_version"]) is int and value["schema_version"] == 1,
        "projection version",
    )
    require(
        text(value["recording_id"]) and text(value["source_prefix"]),
        "projection identity",
    )
    for key in ("base_revision", "current_revision"):
        require(integer(value[key]), f"projection {key}")
    require(value["base_revision"] <= value["current_revision"], "projection revisions")
    require(
        isinstance(value["source_checkpoint"], dict)
        and isinstance(value["mapping"], list)
        and isinstance(value["effective_fields"], dict)
        and isinstance(value["visibility"], dict),
        "projection payload types",
    )
    require(
        value["selected_summary_version_id"] is None
        or text(value["selected_summary_version_id"]),
        "summary selection",
    )
    bound(value, "mapping", "mapping_digest")
    history = value["human_history"]
    fields(
        history,
        (
            "retained_operations",
            "base_revision",
            "earliest_undoable_revision",
            "retained_count",
            "retained_bytes",
            "compaction_state",
        ),
        "history",
    )
    require(isinstance(history["retained_operations"], list), "history operations")
    for key in (
        "base_revision",
        "earliest_undoable_revision",
        "retained_count",
        "retained_bytes",
    ):
        require(integer(history[key]), f"history {key}")
    require(
        value["base_revision"]
        <= history["base_revision"]
        <= history["earliest_undoable_revision"]
        <= value["current_revision"],
        "history revisions",
    )
    require(
        history["retained_count"] == len(history["retained_operations"]) <= 100,
        "history count budget",
    )
    require(
        history["retained_bytes"]
        == len(canonical_bytes(history["retained_operations"]))
        <= 2 * 1024 * 1024,
        "history byte budget",
    )
    require(
        history["compaction_state"] in ("none", "compacted", "byte_budget"),
        "compaction state",
    )
    machine = value["machine_stream"]
    fields(machine, ("checkpoint", "deltas", "byte_budget"), "machine stream")
    require(
        isinstance(machine["checkpoint"], dict)
        and isinstance(machine["deltas"], list)
        and integer(machine["byte_budget"], 1)
        and len(canonical_bytes({k: machine[k] for k in ("checkpoint", "deltas")}))
        <= machine["byte_budget"]
        <= 2 * 1024 * 1024,
        "machine stream budget",
    )
    self_bound(value, "projection_digest")


def validate_excerpt(value: dict, clock: dict) -> None:
    """Check exact-sample, canonical-PCM transport metadata; never decode audio."""
    fields(value, EXCERPT_FIELDS, "excerpt")
    validate_clock(clock)
    require(
        type(value["schema_version"]) is int and value["schema_version"] == 1,
        "excerpt version",
    )
    require(clock["availability"] == "available", "excerpt source unavailable")
    for key in ("recording_id", "audio_asset_id", "sample_rate", "channel_layout"):
        require(value[key] == clock[key], f"excerpt source {key} mismatch")
    require(value["pcm_format"] == "f32le_interleaved", "excerpt pcm_format")
    require(len(value["channel_layout"]) in (1, 2), "excerpt channel count")
    frame_bytes = 4 * len(value["channel_layout"])
    require(
        integer(value["archive_sample_start"]) and integer(value["sample_count"], 1),
        "excerpt samples",
    )
    require(
        clock["archive_sample_start"] <= value["archive_sample_start"]
        and value["archive_sample_start"] + value["sample_count"]
        <= clock["archive_sample_start"] + clock["sample_count"],
        "excerpt outside source",
    )
    require(
        text(value["artifact_id"])
        and hash_value(value["source_digest"])
        and hash_value(value["pcm_digest"]),
        "excerpt artifact identity",
    )
    validate_compatibility(value["compatibility"])
    require(
        value["compatibility"]["extraction_kind"] == "exact_excerpt", "excerpt route"
    )
    membership = value["membership"]
    fields(membership, ("speaker_id", "evidence_kind", "confirmed"), "membership")
    require(
        text(membership["speaker_id"])
        and membership["confirmed"] is True
        and membership["evidence_kind"] == "exact_excerpt",
        "ambiguous excerpt membership",
    )
    require(isinstance(value["pages"], list) and bool(value["pages"]), "excerpt pages")
    offset = 0
    for cursor, page in enumerate(value["pages"]):
        fields(
            page,
            ("artifact_id", "pcm_digest", "cursor", "offset", "byte_count"),
            "page",
        )
        require(
            page["artifact_id"] == value["artifact_id"]
            and page["pcm_digest"] == value["pcm_digest"],
            "page artifact drift",
        )
        require(
            integer(page["cursor"])
            and page["cursor"] == cursor
            and integer(page["offset"])
            and page["offset"] == offset
            and page["offset"] % frame_bytes == 0,
            "page ordering",
        )
        require(
            integer(page["byte_count"], 1)
            and page["byte_count"] <= 65536
            and page["byte_count"] % frame_bytes == 0
            and len(canonical_bytes(page)) < 262144,
            "page frame cap",
        )
        offset += page["byte_count"]
    require(
        offset == value["sample_count"] * frame_bytes,
        "f32le_interleaved PCM byte count",
    )
    self_bound(value, "excerpt_digest")


def validate_corpus(value: dict) -> None:
    """Reject drift, missing gold/provenance, and identity/content partition leaks."""
    fields(value, CORPUS_FIELDS, "corpus")
    require(
        type(value["schema_version"]) is int
        and value["schema_version"] == 1
        and value["schema_hash"] == SCHEMA_HASH,
        "schema drift",
    )
    require(
        compatible(value["compatibility"], value["expected_compatibility"]),
        "revision/route drift",
    )
    require(integer(value["seed"]), "seed")
    require(
        isinstance(value["artifact_hashes"], dict) and bool(value["artifact_hashes"]),
        "artifact hashes",
    )
    require(
        all(text(k) and hash_value(v) for k, v in value["artifact_hashes"].items()),
        "artifact hashes",
    )
    require(
        isinstance(value["entries"], list) and bool(value["entries"]),
        "missing corpus entries",
    )
    seen: dict[tuple[str, str], str] = {}
    source_recordings: dict[tuple[str, str], str] = {}
    for entry in value["entries"]:
        fields(entry, ENTRY_FIELDS, "entry")
        partition = entry["partition"]
        require(partition in ("train", "calibration", "held_out"), "partition")
        for key in ("recording_id", "source_id", "excerpt_id"):
            require(text(entry[key]), f"entry {key}")
        for key, identity in (
            ("source_digest", "source_id"),
            ("excerpt_digest", "excerpt_id"),
        ):
            require(
                hash_value(entry[key])
                and value["artifact_hashes"].get(entry[identity]) == entry[key],
                "artifact hash drift",
            )
        for key in (
            "recording_id",
            "source_id",
            "source_digest",
            "excerpt_id",
            "excerpt_digest",
        ):
            token = (key, entry[key])
            require(
                token not in seen or seen[token] == partition, "cross-partition leakage"
            )
            seen[token] = partition
        for key in ("source_id", "source_digest"):
            token = (key, entry[key])
            require(
                token not in source_recordings
                or source_recordings[token] == entry["recording_id"],
                "conflicting source recording identities",
            )
            source_recordings[token] = entry["recording_id"]
        fields(entry["excerpt"], EXCERPT_FIELDS, "excerpt")
        pcm_token = ("pcm_digest", entry["excerpt"].get("pcm_digest"))
        require(
            pcm_token not in seen or seen[pcm_token] == partition,
            "cross-partition PCM leakage",
        )
        seen[pcm_token] = partition
        validate_clock(entry["clock"])
        validate_span_map(entry["span_map"])
        require(
            entry["clock"] in entry["span_map"]["spans"], "clock absent from frozen map"
        )
        validate_projection(entry["projection"])
        validate_excerpt(entry["excerpt"], entry["clock"])
        require(
            all(
                entry[k]["recording_id"] == entry["recording_id"]
                for k in ("clock", "projection", "excerpt")
            ),
            "recording identity drift",
        )
        require(
            entry["excerpt"]["artifact_id"] == entry["excerpt_id"]
            and entry["excerpt"]["excerpt_digest"] == entry["excerpt_digest"]
            and entry["excerpt"]["source_digest"] == entry["source_digest"]
            and entry["clock"]["audio_asset_id"] == entry["source_id"],
            "source/excerpt drift",
        )
        require(
            compatible(entry["excerpt"]["compatibility"], value["compatibility"]),
            "excerpt revision drift",
        )
        for key in ("reference_words", "hypothesis_words"):
            require(
                isinstance(entry[key], list) and all(text(w) for w in entry[key]),
                "lexical tokens",
            )
        for key in ("gold_segments", "hypothesis_segments"):
            validate_segments(entry[key])
            duration = entry["excerpt"]["sample_count"] / entry["clock"]["sample_rate"]
            require(
                all(s["end"] <= duration for s in entry[key]),
                "segments outside excerpt",
            )
        for key in ("gold_names", "hypothesis_names"):
            require(
                isinstance(entry[key], dict)
                and all(text(k) and text(v) for k, v in entry[key].items()),
                "name labels",
            )
            segments_key = (
                "gold_segments" if key == "gold_names" else "hypothesis_segments"
            )
            require(
                set(entry[key]) <= {s["speaker"] for s in entry[segments_key]},
                "unknown named speaker",
            )
        fields(
            entry["provenance"],
            ("annotation_id", "annotator", "evidence_kind"),
            "gold provenance",
        )
        require(
            all(
                text(entry["provenance"][k]) and entry["provenance"][k] != "unknown"
                for k in ("annotation_id", "annotator", "evidence_kind")
            ),
            "missing gold provenance",
        )
        require(
            hash_value(entry["gold_digest"])
            and entry["gold_digest"]
            == digest(
                {
                    k: entry[k]
                    for k in (
                        "reference_words",
                        "gold_segments",
                        "gold_names",
                        "provenance",
                    )
                }
            ),
            "gold hash drift",
        )

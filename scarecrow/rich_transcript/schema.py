"""Strict JSON serialization for citation artifacts, with no transcript copy."""

from __future__ import annotations

import json
from dataclasses import asdict

from scarecrow.transcript_spans import Span

from .models import (
    MAX_ARTIFACT_BYTES,
    SCHEMA_VERSION,
    CitationArtifact,
    CitationError,
    GeneratedItem,
    InputIdentity,
    SourceRef,
    SummaryExcerptRef,
    VersionIdentity,
)


def fields(value: object, keys: set[str]) -> dict:
    """Reject unknown/missing fields instead of silently dropping evidence."""
    if type(value) is not dict or set(value) != keys:
        raise CitationError("invalid_schema_fields")
    return value


def _input(value: object) -> InputIdentity:
    return InputIdentity(
        **fields(
            value,
            {
                "recording_key",
                "admission_digest",
                "input_digest",
                "source_digest",
                "projection_digest",
                "revision",
            },
        )
    )


def _version(value: object) -> VersionIdentity:
    row = fields(value, {"input", "version_id", "summary_digest"})
    return VersionIdentity(
        _input(row["input"]), row["version_id"], row["summary_digest"]
    )


def decode_ref(value: object) -> SourceRef | SummaryExcerptRef:
    """Decode the single strict closed union by explicit reference origin."""
    if type(value) is not dict:
        raise CitationError("invalid_reference")
    if value.get("origin") == "prior_summary":
        row = fields(
            value,
            {
                "origin",
                "recording_key",
                "title",
                "version_id",
                "manifest_digest",
                "summary_digest",
                "input_digest",
                "admission_digest",
                "start",
                "end",
                "quote",
                "stale_at_admission",
            },
        )
        return SummaryExcerptRef(**{k: v for k, v in row.items() if k != "origin"})
    if value.get("origin") != "transcript":
        raise CitationError("invalid_reference_origin")
    row = fields(
        value,
        {
            "input",
            "entry_id",
            "projection",
            "start",
            "end",
            "quote",
            "provenance",
            "original_span",
            "origin",
        },
    )
    span = row["original_span"]
    if span is not None:
        try:
            span = Span(**fields(span, {"entry_id", "start", "end"}))
        except ValueError as exc:
            raise CitationError("invalid_original_span") from exc
    return SourceRef(
        **{
            key: value
            for key, value in row.items()
            if key not in {"input", "original_span", "origin"}
        },
        input=_input(row["input"]),
        original_span=span,
    )


def _item(value: object) -> GeneratedItem:
    row = fields(
        value, {"item_id", "kind", "text", "source_refs", "section", "owner", "done"}
    )
    if type(row["section"]) is not str:
        raise CitationError("invalid_item_section")
    if type(row["source_refs"]) is not list:
        raise CitationError("invalid_source_refs")
    # Bound before constructing nested objects, including on untrusted reads.
    from .models import MAX_REFS_PER_ITEM

    if len(row["source_refs"]) > MAX_REFS_PER_ITEM:
        raise CitationError("source_refs_capacity")
    return GeneratedItem(
        row["item_id"],
        row["kind"],
        row["text"],
        tuple(map(decode_ref, row["source_refs"])),
        row["section"],
        row["owner"],
        row["done"],
    )


def _unique_object(pairs: list[tuple]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise CitationError("duplicate_json_key")
        result[key] = value
    return result


def encode_artifact(artifact: CitationArtifact) -> bytes:
    """Return bounded deterministic JSON, including explicit uncited empty refs."""
    if type(artifact) is not CitationArtifact:
        raise CitationError("invalid_artifact")
    raw = json.dumps(
        {"schema_version": SCHEMA_VERSION, **asdict(artifact)},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(raw) > MAX_ARTIFACT_BYTES:
        raise CitationError("artifact_capacity")
    return raw


def decode_artifact(raw: bytes) -> CitationArtifact:
    """Decode exact schema; malformed/unsupported evidence never becomes uncited."""
    if type(raw) is not bytes or len(raw) > MAX_ARTIFACT_BYTES:
        raise CitationError("artifact_capacity")
    try:
        value = json.loads(raw, object_pairs_hook=_unique_object)
        row = fields(value, {"schema_version", "version", "items"})
        if type(row["schema_version"]) is not int or row["schema_version"] != 1:
            raise CitationError("unsupported_schema")
        from .models import MAX_ITEMS

        if type(row["items"]) is not list or len(row["items"]) > MAX_ITEMS:
            raise CitationError("items_capacity")
        return CitationArtifact(
            _version(row["version"]), tuple(map(_item, row["items"]))
        )
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        if isinstance(exc, CitationError):
            raise
        raise CitationError("invalid_artifact_json") from exc

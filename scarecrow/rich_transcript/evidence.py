"""Validate supporting locations against existing frozen summary admissions.

This is a location/provenance contract, not a semantic entailment evaluator.
Transcript refs use this version's frozen source. Prior-summary refs require
an exact admitted excerpt; unlabeled hints cannot become source citations.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from scarecrow.summarizer.requests import MAX_VALUE_BYTES, canonical, digest
from scarecrow.summarizer.stored_snapshot import admission_events, snapshot_entries
from scarecrow.transcript_spans import Span

from .models import (
    MAX_SOURCE_TEXT_BYTES,
    CitationArtifact,
    CitationError,
    InputIdentity,
    SourceRef,
    SummaryExcerptRef,
    VersionIdentity,
)
from .render import render_items

MAX_EVIDENCE_ENTRIES = 8192


@dataclass(frozen=True, slots=True)
class AdmissionEvidence:
    """An existing canonical admission held by bytes; no new transcript artifact.

    ``recording_key`` must be resolved by the caller using the recording identity
    API under its existing source/address guard. Schema checks cannot derive or
    authenticate that key from input.json, which currently lacks the key.
    """

    identity: InputIdentity
    canonical_json: bytes

    @classmethod
    def from_admission(cls, recording_key: str, raw: bytes) -> AdmissionEvidence:
        """Bind exact canonical input.json bytes and existing snapshot identities."""
        if type(raw) is not bytes or len(raw) > MAX_VALUE_BYTES:
            raise CitationError("admission_capacity")
        try:
            value = json.loads(raw)
            if canonical(value) != raw:
                raise CitationError("noncanonical_admission")
            snapshot = value["snapshot"]
            if (
                value["recording_id"] != snapshot["recording_id"]
                or type(value["expected_revision"]) is not int
                or value["expected_revision"] != snapshot["revision"]
            ):
                raise CitationError("admission_identity_mismatch")
            identity = InputIdentity(
                recording_key,
                digest(raw),
                snapshot["input_digest"],
                snapshot["source_digest"],
                snapshot["projection_digest"],
                snapshot["revision"],
            )
            return cls(identity, raw)
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            if isinstance(exc, CitationError):
                raise
            raise CitationError("invalid_admission_evidence") from exc

    def __post_init__(self) -> None:
        if (
            type(self.identity) is not InputIdentity
            or type(self.canonical_json) is not bytes
            or len(self.canonical_json) > MAX_VALUE_BYTES
            or digest(self.canonical_json) != self.identity.admission_digest
        ):
            raise CitationError("admission_identity_mismatch")
        try:
            value = json.loads(self.canonical_json)
            if (
                canonical(value) != self.canonical_json
                or value["recording_id"] != value["snapshot"]["recording_id"]
                or type(value["expected_revision"]) is not int
                or value["expected_revision"] != self.identity.revision
            ):
                raise CitationError("admission_identity_mismatch")
            self._source_entries()
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            if isinstance(exc, CitationError):
                raise
            raise CitationError("invalid_admission_evidence") from exc

    def _source_entries(self) -> dict[str, dict]:
        value = json.loads(self.canonical_json)
        snapshot = value["snapshot"]
        expected = self.identity
        if any(
            snapshot.get(key) != getattr(expected, key)
            for key in (
                "input_digest",
                "source_digest",
                "projection_digest",
                "revision",
            )
        ):
            raise CitationError("snapshot_identity_mismatch")
        entries = snapshot_entries(snapshot)
        events = admission_events(value)
        if len(entries) > MAX_EVIDENCE_ENTRIES or len(events) > MAX_EVIDENCE_ENTRIES:
            raise CitationError("source_entries_capacity")
        by_source = set()
        by_source_range = {}
        by_sidecar = set()
        for event in events:
            kind, text = event.get("type"), event.get("text")
            if kind not in ("transcript", "note") or type(text) is not str:
                continue
            source, sidecar = (
                event.get("_source_entry_digest"),
                event.get("_sidecar_entry_id"),
            )
            if type(source) is str and source:
                by_source.add((source, kind, text))
                source_range = event.get("_source_range")
                parent_id = event.get("_sidecar_entry_id")
                if isinstance(source_range, dict) and isinstance(parent_id, str):
                    start, end = source_range.get("start"), source_range.get("end")
                    if type(start) is int and type(end) is int and 0 <= start < end:
                        by_source_range.setdefault(
                            (source, parent_id, kind), []
                        ).append((start, end, text))
            if type(sidecar) is str and sidecar:
                by_sidecar.add((sidecar, kind, text))
        seen = set()
        visible = {}
        for entry in entries:
            entry_id = entry["entry_id"]
            if type(entry_id) is not str or not entry_id or entry_id in seen:
                raise CitationError("invalid_source_entry_identity")
            seen.add(entry_id)
            for key in ("is_deleted", "is_modified", "is_sidecar_addition"):
                if key in entry and type(entry[key]) is not bool:
                    raise CitationError("invalid_source_provenance")
            if entry.get("is_deleted") or entry.get("entry_type") not in (
                "transcript",
                "note",
            ):
                continue
            for key in ("original_text", "text"):
                if (
                    type(entry.get(key)) is not str
                    or len(entry[key].encode("utf-8")) > MAX_SOURCE_TEXT_BYTES
                ):
                    raise CitationError("source_text_capacity")
            # Never resolve by text alone: source identity and text must agree.
            ranged_match = any(
                end <= len(entry["original_text"])
                and entry["original_text"][start:end] == text
                and entry["text"] == entry["original_text"]
                for start, end, text in by_source_range.get(
                    (entry.get("source_digest"), entry_id, entry["entry_type"]), ()
                )
            )
            matched = (
                ranged_match
                or (entry_id, entry["entry_type"], entry["text"]) in by_sidecar
                or (
                    entry.get("source_digest"),
                    entry["entry_type"],
                    entry["text"],
                )
                in by_source
            )
            if matched:
                visible[entry_id] = entry
        return visible


def _original_location(span: Span, entry: dict, start: int, end: int, quote: str):
    """Prove that an original anchor remains the exact admitted effective quote."""
    if entry.get("is_sidecar_addition"):
        raise CitationError("human_addition_has_no_original_span")
    original = entry["original_text"]
    if span.end > len(original) or original[span.start : span.end] != quote:
        raise CitationError("original_quote_mismatch")
    mapping = span.map(original, entry["text"])
    if mapping.status not in ("exact", "shifted") or (
        start is not None and (mapping.start, mapping.end) != (start, end)
    ):
        raise CitationError("original_span_not_proven")


def _validate_ref(
    ref: SourceRef | SummaryExcerptRef, evidence: AdmissionEvidence, entries: dict
):
    if isinstance(ref, SummaryExcerptRef):
        from dataclasses import replace

        from .schema import decode_ref

        frozen = (
            json.loads(evidence.canonical_json)
            .get("rich_transcript", {})
            .get("connected_sources", [])
        )
        for source in frozen:
            base = decode_ref(source["reference"])
            if (
                not isinstance(base, SummaryExcerptRef)
                or not base.start <= ref.start < ref.end <= base.end
            ):
                continue
            if (
                base.quote[ref.start - base.start : ref.end - base.start] == ref.quote
                and replace(base, start=ref.start, end=ref.end, quote=ref.quote) == ref
            ):
                return
        raise CitationError("prior_summary_not_admitted")
    if ref.input != evidence.identity:
        raise CitationError("source_input_mismatch")
    entry = entries.get(ref.entry_id)
    if entry is None:
        raise CitationError("source_entry_not_admitted")
    text = entry["original_text"] if ref.projection == "original" else entry["text"]
    if ref.end > len(text) or text[ref.start : ref.end] != ref.quote:
        raise CitationError("source_quote_mismatch")
    changed = entry["text"] != entry["original_text"]
    if (
        changed
        and not entry.get("is_modified")
        and not entry.get("is_sidecar_addition")
    ):
        raise CitationError("unsupported_text_projection")
    if ref.projection == "original":
        if ref.provenance != "original":
            raise CitationError("original_provenance_mismatch")
        span = Span(ref.entry_id, ref.start, ref.end)
        _original_location(span, entry, None, None, ref.quote)
    else:
        provenance = (
            "human_addition"
            if entry.get("is_sidecar_addition")
            else "human_correction"
            if changed
            else "original"
        )
        if ref.provenance != provenance:
            raise CitationError("effective_provenance_mismatch")
        if ref.original_span is not None:
            _original_location(ref.original_span, entry, ref.start, ref.end, ref.quote)


def validate_artifact(
    artifact: CitationArtifact,
    *,
    expected: VersionIdentity,
    evidence: AdmissionEvidence,
    summary_bytes: bytes,
) -> None:
    """Require exact version, input, rendered output and supporting locations.

    expected comes from the existing verified manifest/publication inputs, never
    from the artifact itself. This does not select or alter a summary version.
    """
    if artifact.version != expected or evidence.identity != expected.input:
        raise CitationError("version_identity_mismatch")
    if json.loads(evidence.canonical_json)["admission_id"] != expected.version_id:
        raise CitationError("version_admission_mismatch")
    if (
        type(summary_bytes) is not bytes
        or digest(summary_bytes) != expected.summary_digest
    ):
        raise CitationError("summary_identity_mismatch")
    from scarecrow.summary_compose import split_footer

    body, _footer = split_footer(summary_bytes.decode("utf-8"))
    if body != render_items(artifact.items).markdown:
        raise CitationError("rendered_items_mismatch")
    entries = evidence._source_entries()
    checked = set()
    for item in artifact.items:
        for ref in item.source_refs:
            if ref not in checked:
                _validate_ref(ref, evidence, entries)
                checked.add(ref)
        if (
            item.kind == "quote"
            and item.source_refs
            and not any(ref.quote == item.text for ref in item.source_refs)
        ):
            raise CitationError("quoted_item_not_verbatim")

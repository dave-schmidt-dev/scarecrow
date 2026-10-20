"""Structured source output, citation degradation and immutable artifacts."""

from __future__ import annotations

import json
from dataclasses import replace

from scarecrow.summarizer.requests import canonical, digest
from scarecrow.summarizer.stored_snapshot import admission_prompts

from .evidence import AdmissionEvidence, _validate_ref, validate_artifact
from .models import (
    MAX_ITEMS,
    MAX_REFS_PER_ITEM,
    MAX_TOTAL_REFS,
    CitationArtifact,
    CitationError,
    GeneratedItem,
    SourceRef,
    SummaryExcerptRef,
    VersionIdentity,
    identifier,
)
from .render import render_items
from .schema import _unique_object, encode_artifact, fields
from .source_prompts import MODE, labeled_prompt

MAX_MODEL_BYTES = 256 * 1024


def select_call(value, backend):
    """Choose an admitted branch before load/inference; never retry for citations."""
    spec = value.get("rich_transcript", {})
    reason = spec.get("reason", "legacy_admission")
    if value.get("origin", "model") != "model":
        reason = "revision_uncited"
    elif spec.get("mode") == MODE:
        if callable(getattr(backend, "complete_json", None)) and callable(
            getattr(backend, "prepare_json", None)
        ):
            return (
                [
                    labeled_prompt(spec, value["snapshot"], spans)
                    for spans in spec["requests"]
                ],
                spec["schema"],
                "eligible",
            )
        reason = "backend_unsupported"
    return admission_prompts(value), None, reason


def parse_output(raw: str, value: dict, *, allowed_ranges=None, phase="initial"):
    """Preserve valid item text while refusing individual unsupported references."""
    if type(raw) is not str or len(raw.encode()) > MAX_MODEL_BYTES:
        raise ValueError("invalid_structured_summary")
    try:
        payload = fields(json.loads(raw, object_pairs_hook=_unique_object), {"items"})
        rows = payload["items"]
        if type(rows) is not list or not 1 <= len(rows) <= MAX_ITEMS:
            raise CitationError("invalid_items")
        spec = value["rich_transcript"]
        evidence = AdmissionEvidence.from_admission(
            spec["recording_key"], canonical(value)
        )
        entries = evidence._source_entries()
        sources = {
            source["source_id"]: source
            for source in [*spec["sources"], *spec.get("connected_sources", [])]
        }
        items, ids, dropped, total = [], set(), 0, 0
        for row in rows:
            row = fields(
                row, {"id", "kind", "section", "text", "owner", "done", "refs"}
            )
            identifier(row["id"])
            if type(row["section"]) is not str:
                raise CitationError("invalid_item_section")
            if row["id"] in ids:
                raise CitationError("duplicate_item_id")
            ids.add(row["id"])
            item = GeneratedItem(
                "item-" + digest(canonical([value["admission_id"], phase, row["id"]])),
                row["kind"],
                row["text"],
                (),
                row["section"],
                row["owner"],
                row["done"],
            )
            refs = []
            raw_refs = row["refs"]
            if type(raw_refs) is not list or len(raw_refs) > MAX_REFS_PER_ITEM:
                raw_refs, dropped = [], dropped + 1
            for raw_ref in raw_refs:
                try:
                    ref_row = fields(raw_ref, {"source_id", "start", "end", "quote"})
                    source = sources.get(ref_row["source_id"])
                    if source is None:
                        raise CitationError("unknown_source")
                    if "reference" in source:
                        from .schema import decode_ref

                        base = decode_ref(source["reference"])
                        ref = replace(
                            base,
                            start=ref_row["start"],
                            end=ref_row["end"],
                            quote=ref_row["quote"],
                        )
                        lower, upper = base.start, base.end
                    else:
                        ref = SourceRef(
                            evidence.identity,
                            source["entry_id"],
                            "effective",
                            ref_row["start"],
                            ref_row["end"],
                            ref_row["quote"],
                            source["provenance"],
                        )
                        lower, upper = source["start"], source["end"]
                    if not lower <= ref.start < ref.end <= upper:
                        raise CitationError("range_not_admitted")
                    if allowed_ranges is not None and not any(
                        span["source_id"] == ref_row["source_id"]
                        and span["start"] <= ref.start < ref.end <= span["end"]
                        for span in allowed_ranges
                    ):
                        raise CitationError("range_not_in_phase")
                    _validate_ref(ref, evidence, entries)
                    if ref in refs or total >= MAX_TOTAL_REFS:
                        raise CitationError("duplicate_or_excess_ref")
                    if item.kind == "quote" and ref.quote != item.text:
                        raise CitationError("nonverbatim_quote")
                    refs.append(ref)
                    total += 1
                except (CitationError, TypeError, KeyError):
                    dropped += 1
            items.append(replace(item, source_refs=tuple(refs)))
        status = "partial" if dropped else "cited" if total else "uncited"
        return tuple(items), status, "invalid_refs" if dropped else "validated"
    except (ValueError, TypeError, KeyError, UnicodeError, RecursionError) as exc:
        raise ValueError("invalid_structured_summary") from exc


def output_artifacts(value, summary, items, status, reason):
    """Bind status and optional citations before the existing bundle publication."""
    if value.get("origin", "model") != "model" or "rich_transcript" not in value:
        return {}
    version = value["admission_id"]
    raw_summary = summary.encode()
    result = {}
    if items is not None:
        evidence = AdmissionEvidence.from_admission(
            value["rich_transcript"]["recording_key"], canonical(value)
        )
        identity = VersionIdentity(evidence.identity, version, digest(raw_summary))
        artifact = CitationArtifact(identity, items)
        validate_artifact(
            artifact, expected=identity, evidence=evidence, summary_bytes=raw_summary
        )
        result["citations.json"] = encode_artifact(artifact)
    result["citation_status.json"] = canonical(
        {
            "schema_version": 1,
            "version_id": version,
            "admission_digest": digest(canonical(value)),
            "input_digest": value["snapshot"]["input_digest"],
            "summary_digest": digest(raw_summary),
            "status": status,
            "reason": reason,
        }
    )
    return result


def rendered_output(raw, value):
    """Render structured output deterministically after independent ref checks."""
    items, status, reason = parse_output(raw, value)
    return render_items(items).markdown, items, status, reason


def compact_items(value, items):
    """Serialize validated items using admitted source IDs, never prose matching."""
    from .schema import decode_ref

    spec = value["rich_transcript"]
    rows, ranges = [], []
    for item in items:
        refs = []
        for ref in item.source_refs:
            source_id = None
            if isinstance(ref, SummaryExcerptRef):
                for source in spec.get("connected_sources", []):
                    base = decode_ref(source["reference"])
                    if (
                        replace(base, start=ref.start, end=ref.end, quote=ref.quote)
                        == ref
                    ):
                        source_id = source["source_id"]
                        break
            else:
                source_id = next(
                    (
                        s["source_id"]
                        for s in spec["sources"]
                        if s["entry_id"] == ref.entry_id
                    ),
                    None,
                )
            if source_id is None:
                raise CitationError("source_identity_unavailable")
            compact = {
                "source_id": source_id,
                "start": ref.start,
                "end": ref.end,
                "quote": ref.quote,
            }
            refs.append(compact)
            span = {k: compact[k] for k in ("source_id", "start", "end")}
            if span not in ranges:
                ranges.append(span)
        rows.append(
            {
                "id": item.item_id,
                "kind": item.kind,
                "section": item.section,
                "text": item.text,
                "owner": item.owner,
                "done": item.done,
                "refs": refs,
            }
        )
    return rows, ranges


def check_grammar(llm, schema):
    """Reuse the existing native grammar precheck before a structured completion."""
    import llama_cpp

    from scarecrow.live_summary_child import grammar_accepted

    grammar = llama_cpp.LlamaGrammar.from_json_schema(json.dumps(schema), verbose=False)
    if not grammar_accepted(llama_cpp, llm, grammar):
        raise ValueError("structured_grammar_rejected")

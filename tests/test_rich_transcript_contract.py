"""Citation identities, strict schema and bounded collection contracts."""

import json
from dataclasses import replace

import pytest

from scarecrow.rich_transcript.evidence import AdmissionEvidence, validate_artifact
from scarecrow.rich_transcript.models import (
    MAX_ARTIFACT_BYTES,
    MAX_ITEM_TEXT_BYTES,
    MAX_ITEMS,
    MAX_QUOTE_BYTES,
    MAX_REFS_PER_ITEM,
    MAX_TOTAL_REFS,
    CitationArtifact,
    CitationError,
    GeneratedItem,
    SourceRef,
    VersionIdentity,
)
from scarecrow.rich_transcript.render import render_items
from scarecrow.rich_transcript.schema import decode_artifact, encode_artifact
from scarecrow.summarizer.requests import canonical, digest
from scarecrow.summarizer.stored_snapshot import compact_events, compact_snapshot

KEY = "rk:" + "a" * 64


def source_entry(
    entry_id="entry-1", original="The budget is ten. Ship Friday.", effective=None
):
    """Build a synthetic original/effective source row, without owner content."""
    return {
        "entry_id": entry_id,
        "entry_type": "transcript",
        "source_digest": digest(entry_id.encode()),
        "original_text": original,
        "text": original if effective is None else effective,
        "is_modified": effective is not None and effective != original,
        "is_deleted": False,
    }


def admission_case(entries=None, events=None, *, compact=True, revision=4):
    """Use the existing admission snapshot encoding, including old full format."""
    entries = [source_entry()] if entries is None else entries
    projection = {
        "recording_id": "recording-1",
        "revision": revision,
        "source_digest": "b" * 64,
        "input_digest": "c" * 64,
        "projection_digest": "d" * 64,
        "entries": entries,
    }
    if events is None:
        events = [
            {
                "type": entry["entry_type"],
                "text": entry["text"],
                "_source_entry_digest": entry["source_digest"],
            }
            for entry in entries
            if not entry["is_deleted"]
        ]
    value = {
        "admission_id": "version-1",
        "recording_id": "recording-1",
        "expected_revision": revision,
        "snapshot": compact_snapshot(projection) if compact else projection,
        **(compact_events(events, projection) if compact else {"events": events}),
    }
    return AdmissionEvidence.from_admission(KEY, canonical(value))


def source_ref(evidence, *, entry_id="entry-1", start=14, end=17, quote="ten", **kw):
    """Create one location reference; the validator still must prove it."""
    defaults = {"projection": "original", "provenance": "original", **kw}
    return SourceRef(
        evidence.identity, entry_id, start=start, end=end, quote=quote, **defaults
    )


def artifact_case(evidence, items=None, *, footer=""):
    """Bind deterministic synthetic output including optional existing footer."""
    if items is None:
        items = (
            GeneratedItem(
                "item-1", "claim", "Budget discussed.", (source_ref(evidence),)
            ),
        )
    summary = (render_items(tuple(items)).markdown + footer).encode()
    identity = VersionIdentity(evidence.identity, "version-1", digest(summary))
    return CitationArtifact(identity, items), summary


def validate_case(artifact, evidence, summary):
    """Validate with independently supplied expected version/output identity."""
    validate_artifact(
        artifact, expected=artifact.version, evidence=evidence, summary_bytes=summary
    )


def test_existing_compact_and_legacy_admissions_preserve_identical_evidence():
    for compact in (False, True):
        evidence = admission_case(compact=compact)
        artifact, summary = artifact_case(evidence)
        validate_case(artifact, evidence, summary)
        assert decode_artifact(encode_artifact(artifact)) == artifact
        assert artifact.items[0].citation_status == "cited"


def test_empty_refs_are_explicit_and_quote_location_does_not_prove_claim():
    evidence = admission_case()
    # Intentionally unsupported claim: API proves only the cited substring's location.
    items = (
        GeneratedItem(
            "id", "claim", "The budget is infinite.", (source_ref(evidence),)
        ),
    )
    artifact, summary = artifact_case(evidence, items)
    validate_case(artifact, evidence, summary)
    uncited = GeneratedItem("uncited", "quote", "No supplied evidence.")
    assert uncited.citation_status == "uncited"
    raw = encode_artifact(artifact_case(evidence, (uncited,))[0])
    assert b'"source_refs":[]' in raw


@pytest.mark.parametrize(
    "field", ["revision", "input_digest", "source_digest", "projection_digest"]
)
def test_direct_evidence_construction_rejects_wrong_snapshot_identity(field):
    evidence = admission_case()
    wrong = 5 if field == "revision" else "e" * 64
    with pytest.raises(CitationError, match="identity_mismatch"):
        AdmissionEvidence(
            replace(evidence.identity, **{field: wrong}), evidence.canonical_json
        )


@pytest.mark.parametrize(
    "field",
    [
        "recording_key",
        "admission_digest",
        "input_digest",
        "source_digest",
        "projection_digest",
        "revision",
    ],
)
def test_refs_reject_any_stale_or_wrong_input_identity(field):
    evidence = admission_case()
    ref = source_ref(evidence)
    wrong = (
        5
        if field == "revision"
        else "rk:" + "e" * 64
        if field == "recording_key"
        else "e" * 64
    )
    bad = replace(ref, input=replace(ref.input, **{field: wrong}))
    artifact, summary = artifact_case(
        evidence, (GeneratedItem("id", "claim", "Fact.", (bad,)),)
    )
    with pytest.raises(CitationError, match="source_input_mismatch"):
        validate_case(artifact, evidence, summary)


@pytest.mark.parametrize("field", ["version_id", "summary_digest", "input"])
def test_expected_version_is_independent_of_artifact_claims(field):
    evidence = admission_case()
    artifact, summary = artifact_case(evidence)
    wrong = {
        "version_id": "another-version",
        "summary_digest": "e" * 64,
        "input": replace(evidence.identity, revision=5),
    }[field]
    with pytest.raises(CitationError, match="version_identity_mismatch"):
        validate_artifact(
            artifact,
            expected=replace(artifact.version, **{field: wrong}),
            evidence=evidence,
            summary_bytes=summary,
        )


def test_version_id_must_match_admission_and_output_bytes_must_match_items():
    evidence = admission_case()
    artifact, summary = artifact_case(evidence)
    artifact = replace(
        artifact, version=replace(artifact.version, version_id="unrelated")
    )
    with pytest.raises(CitationError, match="version_admission_mismatch"):
        validate_case(artifact, evidence, summary)
    artifact, summary = artifact_case(evidence)
    with pytest.raises(CitationError, match="summary_identity_mismatch"):
        validate_case(artifact, evidence, summary + b"changed")
    artifact = replace(artifact, items=(GeneratedItem("other", "claim", "Changed."),))
    with pytest.raises(CitationError, match="rendered_items_mismatch"):
        validate_case(artifact, evidence, summary)


def test_constructor_copies_collections_and_rejects_duplicate_items_refs():
    evidence = admission_case()
    refs = [source_ref(evidence)]
    item = GeneratedItem("id", "claim", "Fact.", refs)
    refs.clear()
    assert len(item.source_refs) == 1
    with pytest.raises(CitationError, match="duplicate_source_ref"):
        replace(item, source_refs=item.source_refs * 2)
    artifact, _ = artifact_case(evidence, (item,))
    with pytest.raises(CitationError, match="duplicate_item_id"):
        replace(artifact, items=(item, item))


@pytest.mark.parametrize(
    "field,value",
    [
        ("kind", "unknown"),
        ("item_id", "../file"),
        ("text", "bad\nheading"),
        ("text", "bad\x00"),
        ("text", "\ud800"),
        ("text", " Text."),
        ("text", "Text. "),
        ("source_refs", "refs"),
        ("section", False),
        ("section", 0),
        ("section", ""),
    ],
)
def test_item_scalars_are_strict(field, value):
    with pytest.raises(CitationError):
        GeneratedItem(
            **{"item_id": "id", "kind": "claim", "text": "Text.", field: value}
        )


def test_real_count_text_quote_and_artifact_capacity_boundaries():
    evidence = admission_case()
    item = GeneratedItem("id", "claim", "a" * MAX_ITEM_TEXT_BYTES)
    assert len(item.text) == MAX_ITEM_TEXT_BYTES
    with pytest.raises(CitationError, match="capacity"):
        replace(item, text="é" * MAX_ITEM_TEXT_BYTES)
    ref = source_ref(evidence, quote="a" * MAX_QUOTE_BYTES)
    with pytest.raises(CitationError, match="capacity"):
        replace(ref, quote=ref.quote + "a")
    refs = tuple(replace(ref, start=n, end=n + 1) for n in range(MAX_REFS_PER_ITEM))
    replace(item, source_refs=refs)
    with pytest.raises(CitationError, match="capacity"):
        replace(item, source_refs=(*refs, replace(ref, start=99, end=100)))
    items = tuple(replace(item, item_id=f"id-{n}") for n in range(MAX_ITEMS))
    artifact, _ = artifact_case(evidence, items)
    with pytest.raises(CitationError, match="capacity"):
        encode_artifact(artifact)
    with pytest.raises(CitationError, match="capacity"):
        replace(artifact, items=(*items, replace(item, item_id="overflow")))
    groups = MAX_TOTAL_REFS // MAX_REFS_PER_ITEM
    crowded = tuple(
        replace(item, item_id=f"id-{n}", source_refs=refs) for n in range(groups)
    )
    artifact_case(evidence, crowded)
    with pytest.raises(CitationError, match="total_source_refs_capacity"):
        artifact_case(
            evidence, (*crowded, replace(item, item_id="overflow", source_refs=refs))
        )
    with pytest.raises(CitationError, match="capacity"):
        decode_artifact(b" " * (MAX_ARTIFACT_BYTES + 1))


@pytest.mark.parametrize(
    "mutation",
    [
        "extra",
        "missing",
        "float",
        "bool",
        "unknown_schema",
        "ref_extra",
        "null_section",
        "duplicate_json_key",
    ],
)
def test_strict_schema_rejects_coercion_unknown_keys_and_duplicate_json(mutation):
    evidence = admission_case()
    raw = encode_artifact(artifact_case(evidence)[0])
    value = json.loads(raw)
    if mutation == "extra":
        value["extra"] = "ignored?"
    elif mutation == "missing":
        del value["items"][0]["source_refs"]
    elif mutation == "float":
        value["items"][0]["source_refs"][0]["start"] = 14.0
    elif mutation == "bool":
        value["version"]["input"]["revision"] = True
    elif mutation == "unknown_schema":
        value["schema_version"] = 2
    elif mutation == "ref_extra":
        value["items"][0]["source_refs"][0]["confidence"] = 1
    elif mutation == "null_section":
        value["items"][0]["section"] = None
    else:
        raw = raw.replace(
            b'"schema_version":1', b'"schema_version":1,"schema_version":1'
        )
    if mutation != "duplicate_json_key":
        raw = json.dumps(value).encode()
    with pytest.raises(CitationError):
        decode_artifact(raw)

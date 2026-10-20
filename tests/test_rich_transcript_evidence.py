"""Supporting quotes are exact admitted locations, with honest edit provenance."""

from dataclasses import replace

import pytest

from scarecrow.rich_transcript.evidence import AdmissionEvidence
from scarecrow.rich_transcript.models import CitationError, GeneratedItem
from scarecrow.summarizer.requests import canonical
from scarecrow.transcript_spans import Span
from tests.test_rich_transcript_contract import (
    KEY,
    admission_case,
    artifact_case,
    source_entry,
    source_ref,
    validate_case,
)


def check_ref(evidence, ref, *, item_text="A claim.", kind="claim"):
    """Validate one synthetic citation through the complete artifact boundary."""
    artifact, summary = artifact_case(
        evidence, (GeneratedItem("item", kind, item_text, (ref,)),)
    )
    validate_case(artifact, evidence, summary)


def test_corrected_effective_word_has_human_provenance_and_no_original_span():
    entry = source_entry(effective="The budget is eleven. Ship Friday.")
    evidence = admission_case([entry])
    ref = source_ref(
        evidence,
        projection="effective",
        end=20,
        quote="eleven",
        provenance="human_correction",
    )
    check_ref(evidence, ref)
    assert ref.original_span is None
    with pytest.raises(CitationError, match="effective_provenance_mismatch"):
        check_ref(evidence, replace(ref, provenance="original"))
    with pytest.raises(CitationError, match="original_quote_mismatch"):
        check_ref(evidence, replace(ref, original_span=Span("entry-1", 14, 17)))
    with pytest.raises(CitationError, match="original_span_not_proven"):
        check_ref(evidence, source_ref(evidence))


def test_inserted_human_word_cannot_claim_original_but_unchanged_span_can_map():
    entry = source_entry(effective="Approved: The budget is ten. Ship Friday.")
    evidence = admission_case([entry])
    added = source_ref(
        evidence,
        projection="effective",
        start=0,
        end=8,
        quote="Approved",
        provenance="human_correction",
    )
    check_ref(evidence, added)
    with pytest.raises(CitationError, match="original_quote_mismatch"):
        check_ref(evidence, replace(added, original_span=Span("entry-1", 0, 8)))
    unchanged = source_ref(
        evidence,
        projection="effective",
        start=24,
        end=27,
        provenance="human_correction",
        original_span=Span("entry-1", 14, 17),
    )
    check_ref(evidence, unchanged)
    # Original-to-effective navigation is shifted, without rewriting original offsets.
    check_ref(evidence, source_ref(evidence))


def test_repeated_text_never_restores_original_anchor_by_a_text_search():
    evidence = admission_case([source_entry(original="ten X ten", effective="X ten")])
    ref = source_ref(evidence, start=0, end=3)
    with pytest.raises(CitationError, match="original_span_not_proven"):
        check_ref(evidence, ref)


def test_human_note_addition_has_no_original_source():
    entry = {
        **source_entry(original="", effective="Call Sam."),
        "entry_type": "note",
        "source_digest": "",
        "is_sidecar_addition": True,
    }
    events = [{"type": "note", "text": entry["text"], "_sidecar_entry_id": "entry-1"}]
    evidence = admission_case([entry], events)
    ref = source_ref(
        evidence,
        start=0,
        end=9,
        quote="Call Sam.",
        projection="effective",
        provenance="human_addition",
    )
    check_ref(evidence, ref)
    with pytest.raises(CitationError, match="no_original_span"):
        check_ref(evidence, replace(ref, original_span=Span("entry-1", 0, 1)))


@pytest.mark.parametrize(
    "start,end,quote",
    [(14, 18, "ten"), (14, 999, "ten"), (1, 4, "ten"), (14, 17, "TEN")],
)
def test_quote_range_must_match_exact_codepoints(start, end, quote):
    evidence = admission_case()
    with pytest.raises(CitationError, match="source_quote_mismatch"):
        check_ref(evidence, source_ref(evidence, start=start, end=end, quote=quote))


@pytest.mark.parametrize("start,end", [(True, 3), (1, 1), (-1, 4), (1, 2.0)])
def test_no_bool_float_negative_or_empty_offsets(start, end):
    with pytest.raises(CitationError, match="invalid_range"):
        source_ref(admission_case(), start=start, end=end)


def test_unicode_offsets_are_codepoints_and_utf16_offsets_are_rejected():
    original = "A😀 e\u0301 Z"
    evidence = admission_case([source_entry(original=original)])
    ref = source_ref(evidence, start=3, end=5, quote="e\u0301")
    check_ref(evidence, ref, kind="quote", item_text=ref.quote)
    assert len(original[: ref.start].encode("utf-16-le")) // 2 == 4
    with pytest.raises(CitationError, match="source_quote_mismatch"):
        check_ref(evidence, replace(ref, start=4, end=6))
    assert (ref.start, ref.end) == (3, 5)


@pytest.mark.parametrize(
    "unavailable", ["deleted", "excluded", "wrong_id", "same_text_other_source"]
)
def test_cannot_cite_deleted_excluded_unadmitted_or_text_matched_entries(unavailable):
    entry = source_entry()
    events = None
    if unavailable == "deleted":
        entry["is_deleted"] = True
    elif unavailable == "excluded":
        events = []
    elif unavailable == "same_text_other_source":
        events = [
            {
                "type": "transcript",
                "text": entry["text"],
                "_source_entry_digest": "e" * 64,
            }
        ]
    evidence = admission_case([entry], events)
    ref = source_ref(
        evidence, entry_id="other" if unavailable == "wrong_id" else "entry-1"
    )
    with pytest.raises(CitationError, match="source_entry_not_admitted"):
        check_ref(evidence, ref)


def test_live_split_or_other_projection_cannot_be_mislabeled_human_correction():
    entry = source_entry(effective="The budget is eleven. Ship Friday.")
    entry["is_modified"] = False
    evidence = admission_case([entry])
    ref = source_ref(
        evidence,
        projection="effective",
        end=20,
        quote="eleven",
        provenance="human_correction",
    )
    with pytest.raises(CitationError, match="unsupported_text_projection"):
        check_ref(evidence, ref)


def test_multiple_discontiguous_refs_and_verbatim_quote_rules():
    evidence = admission_case([source_entry(original="Alpha then Beta.")])
    refs = (
        source_ref(evidence, start=0, end=5, quote="Alpha"),
        source_ref(evidence, start=11, end=15, quote="Beta"),
    )
    artifact, summary = artifact_case(
        evidence, (GeneratedItem("id", "claim", "Two topics.", refs),)
    )
    validate_case(artifact, evidence, summary)
    check_ref(evidence, refs[0], kind="quote", item_text="Alpha")
    with pytest.raises(CitationError, match="quoted_item_not_verbatim"):
        check_ref(evidence, refs[0], kind="quote", item_text="Alpha then Beta")


def test_original_companion_requires_same_entry_and_effective_projection():
    evidence = admission_case()
    with pytest.raises(CitationError, match="invalid_original_span"):
        source_ref(evidence, original_span=Span("entry-1", 14, 17))
    with pytest.raises(CitationError, match="invalid_original_span"):
        source_ref(
            evidence, projection="effective", original_span=Span("other", 14, 17)
        )


def test_admission_capacity_duplicate_entries_and_noncanonical_json_fail(monkeypatch):
    evidence = admission_case()
    with pytest.raises(CitationError, match="noncanonical_admission"):
        AdmissionEvidence.from_admission(KEY, evidence.canonical_json + b" ")
    with pytest.raises(CitationError, match="source_entry_identity"):
        admission_case([source_entry(), source_entry()])
    monkeypatch.setattr("scarecrow.rich_transcript.evidence.MAX_EVIDENCE_ENTRIES", 1)
    with pytest.raises(CitationError, match="source_entries_capacity"):
        admission_case([source_entry(), source_entry("entry-2")])
    with pytest.raises(CitationError, match="invalid_admission_evidence"):
        AdmissionEvidence.from_admission(KEY, canonical({"snapshot": {}}))


def test_source_provenance_cannot_be_truthy_string_or_number():
    for field in ("is_modified", "is_deleted", "is_sidecar_addition"):
        for value in (1, "false"):
            with pytest.raises(CitationError, match="invalid_source_provenance"):
                admission_case([{**source_entry(), field: value}])


def test_real_admission_and_sealed_correction_work_without_backend_execution(tmp_path):
    from scarecrow.prior_context.identity import recording_key
    from scarecrow.summarizer.generation import admit_generation
    from scarecrow.summarizer.stored_snapshot import snapshot_entries
    from tests.test_summary_requests import synthetic

    store, session, job = synthetic(tmp_path)
    snapshot = store.snapshot_for_job("synthetic", 0)
    entry = snapshot["entries"][0]
    store.apply_edits(
        "synthetic",
        edits=[
            {
                "entry_id": entry["entry_id"],
                "expected_digest": entry["source_digest"],
                "text": "corrected fixture 😀",
            }
        ],
        expected_revision=0,
        expected_source_sha256=snapshot["source_digest"],
        mutation_id="rich-citation-test",
    )
    admission = admit_generation(
        store,
        "synthetic",
        1,
        job,
        admission_id="version-1",
        context_budget=4096,
    )
    evidence = AdmissionEvidence.from_admission(
        recording_key(session), admission.canonical_json
    )
    frozen = snapshot_entries(admission.to_dict()["snapshot"])[0]
    ref = source_ref(
        evidence,
        entry_id=frozen["entry_id"],
        start=0,
        end=9,
        quote="corrected",
        projection="effective",
        provenance="human_correction",
    )
    check_ref(evidence, ref)
    assert frozen["original_text"] == "raw fixture"
    assert (session / "summary.md").read_bytes() == b"legacy synthetic original"

"""Frozen connected summaries prove summary locations, never transcript spans."""

import json
from dataclasses import asdict, replace

import pytest

from scarecrow.prior_context.admission import admit_with_prior_context
from scarecrow.prior_context.identity import recording_key
from scarecrow.prior_context.store import CONFIRMED, Link, record_decision
from scarecrow.rich_transcript.connected_sources import (
    excerpt_ranges,
    freeze_connected_sources,
)
from scarecrow.rich_transcript.evidence import AdmissionEvidence, _validate_ref
from scarecrow.rich_transcript.models import CitationError, SummaryExcerptRef
from scarecrow.rich_transcript.schema import decode_ref
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.requests import canonical
from tests.test_rich_transcript_generation import RichOwner, item, read_artifacts
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)

SUMMARY = (
    "## Summary\n\nCafe\u0301 budget discussed.\n\n## Key Points\n"
    "- Approved budget.\n\n## Action Items\n- [ ] (Sam) Call vendor."
)


def connected_case(root):
    store, prior, job = synthetic(root)
    transcript = prior / "transcript.jsonl"
    start = {"type": "session_start", "timestamp": "2026-10-10T09:00:00Z"}
    transcript.write_bytes(canonical(start) + b"\n" + transcript.read_bytes())
    with (prior / "transcript.jsonl").open("ab") as handle:
        handle.write(canonical({"type": "session_end"}) + b"\n")
    admission = admit_generation(
        store, prior.name, 0, job, admission_id="prior-version", context_budget=4096
    )
    outcome = generate_summary_version(
        store,
        admission,
        owner=ExistingOwner(FakeCompletion(outputs=[SUMMARY])),
        select=True,
        pdf_adapter=fake_pdf,
    )
    assert outcome.code == "ok"
    current = root / "current"
    current.mkdir()
    events = [
        {"type": "session_start", "timestamp": "2026-10-20T16:00:00"},
        {"type": "transcript", "text": "Follow up budget."},
    ]
    (current / "transcript.jsonl").write_bytes(
        b"".join(canonical(e) + b"\n" for e in events)
    )
    link = Link(recording_key(prior), CONFIRMED, address=prior.name)
    record_decision(current, link)
    return store, prior, current, job, link


def connected_admission(store, current, job):
    return admit_with_prior_context(
        store,
        current.name,
        current,
        job,
        admission_id_factory=lambda: "connected",
        context_budget=8192,
        context="Permanent hint",
        task_guidance="",
        live_draft="",
        template=None,
    )


def test_connected_generation_binds_exact_prior_summary_and_closed_union(tmp_path):
    store, prior, current, job, _ = connected_case(tmp_path)
    admission = connected_admission(store, current, job)
    value = admission.to_dict()
    source = value["rich_transcript"]["connected_sources"][0]
    ref = decode_ref(source["reference"])
    assert isinstance(ref, SummaryExcerptRef) and ref.origin == "prior_summary"
    assert ref.version_id == "prior-version" and not hasattr(ref, "entry_id")
    assert ref.end - ref.start == len(ref.quote)
    assert ref.quote in SUMMARY
    assert ref.recording_key == recording_key(prior)
    row = item(
        "prior-quote",
        "quote",
        ref.quote,
        source_id=source["source_id"],
        quote=ref.quote,
        start=ref.start,
        end=ref.end,
    )
    outcome = generate_summary_version(
        store,
        admission,
        owner=RichOwner(FakeCompletion(outputs=[json.dumps({"items": [row]})])),
        pdf_adapter=fake_pdf,
    )
    _, artifact = read_artifacts(current, outcome)
    assert artifact.items[0].source_refs == (ref,)
    assert set(asdict(ref)) == {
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
    }


def test_summary_offsets_are_from_raw_unicode_not_normalized_signature_prose():
    ranges = excerpt_ranges(SUMMARY, ("budget",))
    first = SUMMARY[ranges[0][0] : ranges[0][1]]
    assert first == "Cafe\u0301 budget discussed."
    assert ranges[0][1] - ranges[0][0] == len(first)


@pytest.mark.parametrize(
    "field",
    [
        "recording_key",
        "title",
        "version_id",
        "manifest_digest",
        "summary_digest",
        "input_digest",
        "admission_digest",
        "stale_at_admission",
        "quote",
        "range",
    ],
)
def test_prior_ref_cannot_retarget_any_frozen_identity_or_quote(tmp_path, field):
    store, _, current, job, _ = connected_case(tmp_path)
    admission = connected_admission(store, current, job)
    value = admission.to_dict()
    ref = decode_ref(value["rich_transcript"]["connected_sources"][0]["reference"])
    evidence = AdmissionEvidence.from_admission(
        value["rich_transcript"]["recording_key"], admission.canonical_json
    )
    if field == "range":
        bad = replace(ref, start=ref.start + 1, end=ref.end + 1)
    elif field == "quote":
        bad = replace(ref, quote="x" * len(ref.quote))
    elif field == "stale_at_admission":
        bad = replace(ref, stale_at_admission=not ref.stale_at_admission)
    else:
        wrong = "rk:" + "f" * 64 if field == "recording_key" else "f" * 64
        bad = replace(ref, **{field: wrong})
    with pytest.raises(CitationError, match="prior_summary_not_admitted"):
        _validate_ref(bad, evidence, evidence._source_entries())


def test_prior_change_or_disappearance_does_not_retarget_frozen_admission(tmp_path):
    store, prior, current, job, _ = connected_case(tmp_path)
    admission = connected_admission(store, current, job)
    raw = admission.canonical_json
    value = admission.to_dict()
    source = value["rich_transcript"]["connected_sources"][0]
    ref = decode_ref(source["reference"])
    renamed = prior.with_name("renamed-prior")
    prior.rename(renamed)
    evidence = AdmissionEvidence.from_admission(
        value["rich_transcript"]["recording_key"], raw
    )
    _validate_ref(ref, evidence, evidence._source_entries())
    assert admission.canonical_json == raw


def test_missing_selection_deadline_and_small_budget_leave_hints_uncited(tmp_path):
    store, prior, _, _, link = connected_case(tmp_path)
    assert (
        freeze_connected_sources(
            store,
            [link],
            [link.target_key],
            (),
            deadline=0,
            budget_chars=8000,
            clock=lambda: 0,
        )
        == ()
    )
    assert (
        freeze_connected_sources(
            store,
            [link],
            [link.target_key],
            (),
            deadline=10,
            budget_chars=1,
            clock=lambda: 0,
        )
        == ()
    )
    (prior / "summary_versions/prior-version/summary.md").write_bytes(b"tampered")
    assert (
        freeze_connected_sources(
            store,
            [link],
            [link.target_key],
            (),
            deadline=10,
            budget_chars=8000,
            clock=lambda: 0,
        )
        == ()
    )


def test_unproved_connected_hint_remains_within_shared_prior_budget(tmp_path):
    from scarecrow.prior_context.admission import admission_block
    from scarecrow.rich_transcript.connected_sources import model_row

    store, _, current, job, _ = connected_case(tmp_path)
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "transcript.jsonl").write_bytes(
        canonical({"type": "session_start", "timestamp": "2026-10-09T09:00:00Z"})
        + b"\n"
        + canonical({"type": "transcript", "text": "budget marker"})
        + b"\n"
        + canonical({"type": "session_end"})
        + b"\n"
    )
    (legacy / "summary.md").write_text("## Summary\n\nLegacy budget marker retained.")
    record_decision(
        current, Link(recording_key(legacy), CONFIRMED, address=legacy.name)
    )
    prior = admission_block(store, current, job, 8192)
    assert prior.sources and "Legacy budget marker retained" in prior.rich_text
    cost = len(json.dumps(list(map(model_row, prior.sources)), ensure_ascii=False))
    assert cost + len(prior.rich_text) <= prior.budget_chars
    value = connected_admission(store, current, job).to_dict()
    assert "Legacy budget marker retained" in value["rich_transcript"]["system"]
    assert all(
        source["reference"]["recording_key"] != recording_key(legacy)
        for source in value["rich_transcript"]["connected_sources"]
    )

"""Current-recording production through mocked completions and real publication."""

import json
from pathlib import Path

import pytest

from scarecrow.rich_transcript.evidence import AdmissionEvidence, validate_artifact
from scarecrow.rich_transcript.models import VersionIdentity
from scarecrow.rich_transcript.render import reverse_index
from scarecrow.rich_transcript.schema import decode_artifact
from scarecrow.rich_transcript.source_prompts import MODE, response_schema
from scarecrow.summarizer.backends import _GgufBackend
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.requests import digest, validate_call_evidence
from scarecrow.summarizer.versions import read_summary_version
from scarecrow.summary_compose import parent_tasks
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


class RichOwner(ExistingOwner):
    """Exercise actual complete_json/journaling with an in-memory fake model."""

    def complete_json(self, system, user, schema, max_tokens):
        backend = _GgufBackend(
            Path(self.job.selection.asset.path), self.ctx_size, self.job.generation
        )
        backend._llm = self.llm
        return backend.complete_json(system, user, schema, max_tokens)

    def prepare_json(self, schema):
        backend = _GgufBackend(
            Path(self.job.selection.asset.path), self.ctx_size, self.job.generation
        )
        backend._llm = self.llm
        return backend.prepare_json(schema)


def item(
    local_id,
    kind="claim",
    text="Fixture discussed.",
    section="summary",
    *,
    source_id="src-0",
    quote="raw fixture",
    start=0,
    end=11,
    owner=None,
    done=False,
):
    return {
        "id": local_id,
        "kind": kind,
        "text": text,
        "section": section,
        "owner": owner,
        "done": done,
        "refs": [{"source_id": source_id, "start": start, "end": end, "quote": quote}],
    }


def produce(tmp_path, rows=None, *, raw=None, owner_type=RichOwner, **admit_options):
    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store,
        session.name,
        0,
        job,
        admission_id="rich-1",
        context_budget=4096,
        **admit_options,
    )
    llm = FakeCompletion(
        outputs=[
            raw if raw is not None else json.dumps({"items": rows or [item("fact")]})
        ]
    )
    owner = owner_type(llm)
    outcome = generate_summary_version(
        store, admission, owner=owner, select=True, pdf_adapter=fake_pdf
    )
    return store, session, admission, owner, outcome


def read_artifacts(session, outcome):
    assert outcome.code == "ok", outcome.code
    bundle = session / "summary_versions" / outcome.version.version_id
    status = json.loads((bundle / "citation_status.json").read_bytes())
    path = bundle / "citations.json"
    return status, decode_artifact(path.read_bytes()) if path.exists() else None


def test_fact_key_point_task_and_quote_publish_with_exact_bound_sources(tmp_path):
    rows = [
        item("fact"),
        item("decision", section="key_points"),
        item(
            "task",
            "task",
            "synthetic task",
            "action_items",
            source_id="src-1",
            quote="synthetic task",
            end=14,
            owner="Sam",
        ),
        item("quote", "quote", "raw fixture"),
    ]
    store, session, admission, owner, outcome = produce(tmp_path, rows)
    status, artifact = read_artifacts(session, outcome)
    assert status["status"] == "cited"
    assert outcome.selection == "selected"
    assert len(owner.llm.calls) == 1
    assert "## Key Points\n- Fixture discussed." in outcome.version.summary
    assert parent_tasks(outcome.version.summary) == [("(Sam) synthetic task", False)]
    assert artifact.items[2].owner == "Sam"
    assert len(reverse_index(artifact)) == 2
    value = admission.to_dict()
    evidence = AdmissionEvidence.from_admission(
        value["rich_transcript"]["recording_key"], admission.canonical_json
    )
    validate_artifact(
        artifact,
        expected=VersionIdentity(
            evidence.identity, "rich-1", digest(outcome.version.summary_bytes)
        ),
        evidence=evidence,
        summary_bytes=outcome.version.summary_bytes,
    )
    (call,) = owner.llm.calls
    assert call["response_format"] == {
        "type": "json_object",
        "schema": response_schema(),
    }
    assert call["max_tokens"] == 99
    records = json.loads(
        (session / "summary_versions/rich-1/requests.json").read_bytes()
    )
    assert [r["request"]["kwargs"] for r in records if r["kind"] == "request"] == [call]
    assert (
        store.snapshot_for_job(session.name, 1).selected_summary_version_id == "rich-1"
    )


@pytest.mark.parametrize(
    "mutation", ["unknown_id", "stale_id", "range", "quote", "duplicate", "extra_field"]
)
def test_bad_refs_degrade_without_discarding_bounded_text_or_extra_calls(
    tmp_path, mutation
):
    row = item("fact")
    if mutation in ("unknown_id", "stale_id"):
        row["refs"][0]["source_id"] = (
            "other-recording" if mutation == "unknown_id" else "old-src-0"
        )
    elif mutation == "range":
        row["refs"][0]["end"] = 999
    elif mutation == "quote":
        row["refs"][0]["quote"] = "invented"
    elif mutation == "duplicate":
        row["refs"] *= 2
    else:
        row["refs"][0]["original_span"] = {"start": 0, "end": 11}
    _, session, _, owner, outcome = produce(tmp_path, [row])
    status, artifact = read_artifacts(session, outcome)
    assert status["status"] == "partial"
    assert "Fixture discussed." in outcome.version.summary
    assert len(owner.llm.calls) == 1
    if mutation != "duplicate":
        assert artifact.items[0].source_refs == ()


@pytest.mark.parametrize(
    "raw",
    [
        "not JSON",
        '{"items":',
        '{"items":[]}',
        json.dumps({"items": [{**item("null-section"), "section": None}]}),
    ],
)
def test_wholly_malformed_output_does_not_select_or_rewrite_original(tmp_path, raw):
    store, session, _, owner, outcome = produce(tmp_path, raw=raw)
    assert outcome.version is None
    assert len(owner.llm.calls) == 1
    assert store.snapshot_for_job(session.name, 0).selected_summary_version_id is None
    assert (session / "summary.md").read_bytes() == b"legacy synthetic original"


@pytest.mark.parametrize(
    "options,reason",
    [
        ({"citations": False}, "disabled"),
        ({"template": "## Summary\n{summary_guidance}"}, "custom_template"),
        ({}, "backend_unsupported"),
    ],
)
def test_pre_inference_fallback_preserves_plain_markdown_and_one_call(
    tmp_path, options, reason
):
    raw = "## Summary\n\nOriginal **Markdown**.\n\n## Key Points\n- Decision."
    _, session, admission, owner, outcome = produce(
        tmp_path, raw=raw, owner_type=ExistingOwner, **options
    )
    status, artifact = read_artifacts(session, outcome)
    assert status["reason"] == reason and status["status"] == "uncited"
    assert artifact is None
    assert outcome.version.summary.startswith(raw)
    assert len(owner.llm.calls) == 1 and "response_format" not in owner.llm.calls[0]
    assert admission.to_dict()["rich_transcript"]["mode"] in (MODE, "uncited")


def test_structured_receipt_requires_exact_admitted_schema_and_artifact_tampering_fails(
    tmp_path,
):
    _, session, admission, _, outcome = produce(tmp_path)
    read_artifacts(session, outcome)
    value = admission.to_dict()
    bundle = session / "summary_versions/rich-1"
    records = json.loads((bundle / "requests.json").read_bytes())
    wrong = {**value["rich_transcript"], "schema": {"type": "object"}}
    with pytest.raises(ValueError, match="unadmitted_citation_schema"):
        validate_call_evidence(
            records, job=value["job"], context_budget=4096, citation_contract=wrong
        )
    (bundle / "citations.json").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="artifact_drift"):
        read_summary_version(session, "rich-1")


def test_effective_correction_and_inserted_text_never_claim_original(tmp_path):
    store, session, job = synthetic(tmp_path)
    snapshot = store.snapshot_for_job(session.name, 0)
    entry = snapshot["entries"][0]
    store.apply_edits(
        session.name,
        edits=[
            {
                "entry_id": entry["entry_id"],
                "expected_digest": entry["source_digest"],
                "text": "inserted correction",
            }
        ],
        expected_revision=0,
        expected_source_sha256=snapshot["source_digest"],
        mutation_id="edit",
    )
    admission = admit_generation(
        store, session.name, 1, job, admission_id="rich-1", context_budget=4096
    )
    row = item("fact", quote="inserted", end=8)
    owner = RichOwner(FakeCompletion(outputs=[json.dumps({"items": [row]})]))
    outcome = generate_summary_version(
        store, admission, owner=owner, pdf_adapter=fake_pdf
    )
    _, artifact = read_artifacts(session, outcome)
    ref = artifact.items[0].source_refs[0]
    assert ref.provenance == "human_correction" and ref.projection == "effective"
    assert ref.original_span is None

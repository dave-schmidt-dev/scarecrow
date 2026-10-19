"""A failed summary attempt can be retried (round-2 audit C10), synthetic only."""

import json

import pytest

from scarecrow.native_runtime.summary_versions import prepare_pipeline_admission
from scarecrow.pipeline import NativePipelineIncompleteError
from scarecrow.summarizer.admission_retry import MAX_RETRIES, retry_failed_admission
from scarecrow.summarizer.generation import (
    GenerationAdmission,
    admit_generation,
    generate_summary_version,
)
from scarecrow.summarizer.requests import RequestJournal, canonical
from tests.test_summary_pipeline_consumers import Session, run
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


def _admit(store, job, admission_id="v1"):
    return admit_generation(
        store, "synthetic", 0, job, admission_id=admission_id, context_budget=4096
    )


def _failing_owner():
    return ExistingOwner(FakeCompletion(outputs=[RuntimeError("synthetic failure")]))


def test_failed_attempt_retries_under_derived_id(tmp_path):
    store, _session, job = synthetic(tmp_path)
    admission = _admit(store, job)
    failed = generate_summary_version(store, admission, owner=_failing_owner())
    assert failed.code == "generation_failed"
    owner = ExistingOwner(FakeCompletion())
    # The same admission never starts another model call.
    again = generate_summary_version(store, admission, owner=owner)
    assert again.code == "incomplete_admission" and owner.llm.calls == []
    retry = retry_failed_admission(store, admission)
    assert retry is not None
    value = retry.to_dict()
    assert value["admission_id"] == "v1-retry-1"
    assert {**value, "admission_id": "v1"} == admission.to_dict()
    outcome = generate_summary_version(
        store, retry, owner=owner, select=True, pdf_adapter=fake_pdf
    )
    assert outcome.code == "ok" and outcome.selection == "selected"
    assert outcome.version.version_id == "v1-retry-1"
    assert retry_failed_admission(store, retry) is None


def test_in_flight_published_and_unstarted_attempts_are_not_retried(tmp_path):
    store, session, job = synthetic(tmp_path)
    assert retry_failed_admission(store, _admit(store, job, "fresh")) is None
    in_flight = _admit(store, job, "running")
    journal = RequestJournal(session / "summary_requests" / "running.jsonl")
    journal.append({"kind": "admitted", "binding_digest": in_flight.sha256})
    assert retry_failed_admission(store, in_flight) is None
    published = _admit(store, job, "done")
    generate_summary_version(
        store, published, owner=ExistingOwner(FakeCompletion()), pdf_adapter=fake_pdf
    )
    assert retry_failed_admission(store, published) is None


def test_retry_budget_is_bounded(tmp_path):
    store, _session, job = synthetic(tmp_path)
    value = _admit(store, job).to_dict()
    last = GenerationAdmission(
        canonical({**value, "admission_id": f"v1-retry-{MAX_RETRIES}"})
    )
    assert generate_summary_version(store, last, owner=_failing_owner()).code == (
        "generation_failed"
    )
    assert retry_failed_admission(store, last) is None


def test_pipeline_rerun_after_failure_generates_and_rebinds_checkpoint(
    tmp_path, monkeypatch
):
    store, session, job = synthetic(tmp_path)
    admission = prepare_pipeline_admission(
        store, Session(session), job, context_budget=4096
    )
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *a, **k: False)
    with pytest.raises(NativePipelineIncompleteError):
        run(store, session, job, _failing_owner(), admission)
    owner = ExistingOwner(FakeCompletion())
    result = run(store, session, job, owner, None)
    retry_id = admission.to_dict()["admission_id"] + "-retry-1"
    assert len(owner.llm.calls) == 1
    checkpoint = json.loads((session / ".native-pipeline.json").read_text())
    assert checkpoint["admission"]["admission_id"] == retry_id
    assert checkpoint["summary_version"]["version_id"] == retry_id
    assert result.summary_path.parent.parent.name == "summary_versions"

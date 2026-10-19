"""A failed summary attempt can be retried (round-2 audit C10), synthetic only."""

import json
import subprocess
import sys

import pytest

from scarecrow.native_runtime.summary_versions import prepare_pipeline_admission
from scarecrow.pipeline import NativePipelineIncompleteError, SummaryIncompleteError
from scarecrow.summarizer.admission_retry import MAX_RETRIES, retry_failed_admission
from scarecrow.summarizer.attempt_lease import LEASE_SUFFIX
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
    assert again.code == "failed_admission" and owner.llm.calls == []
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


def _crashed(session, admission, *, lease=True, torn=False):
    """Leave the journal a SIGKILLed worker leaves: no terminal record."""
    admission_id = admission.to_dict()["admission_id"]
    (session / "summary_requests").mkdir(exist_ok=True)
    journal = RequestJournal(session / "summary_requests" / f"{admission_id}.jsonl")
    journal.append({"kind": "admitted", "binding_digest": admission.sha256})
    journal.append({"kind": "owner_request", "digest": "0" * 64})
    if torn:
        with journal.path.open("ab") as handle:
            handle.write(b'{"kind": "call_comp')
    if lease:
        journal.path.with_suffix(LEASE_SUFFIX).touch()
    return journal


_HOLD_LEASE = r"""
import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR)
fcntl.flock(fd, fcntl.LOCK_EX)
print("held", flush=True)
time.sleep(60)
"""


def test_attempt_whose_worker_was_killed_is_retried(tmp_path):
    store, session, job = synthetic(tmp_path)
    admission = _admit(store, job)
    journal = _crashed(session, admission)
    worker = subprocess.Popen(
        [sys.executable, "-c", _HOLD_LEASE, str(journal.path.with_suffix(".lease"))],
        stdout=subprocess.PIPE,
    )
    try:
        assert worker.stdout.readline() == b"held\n"
        owner = ExistingOwner(FakeCompletion())
        held = generate_summary_version(store, admission, owner=owner)
        assert held.code == "generation_in_progress"
        assert retry_failed_admission(store, admission) is None
    finally:
        worker.kill()
        worker.wait(timeout=30)
    stale = generate_summary_version(store, admission, owner=owner)
    assert stale.code == "interrupted_admission" and owner.llm.calls == []
    retry = retry_failed_admission(store, admission)
    assert retry.to_dict()["admission_id"] == "v1-retry-1"
    outcome = generate_summary_version(store, retry, owner=owner, pdf_adapter=fake_pdf)
    assert outcome.code == "ok" and len(owner.llm.calls) == 1


def test_running_attempt_holds_its_lease_until_terminal_record(tmp_path):
    store, _session, job = synthetic(tmp_path)
    admission = _admit(store, job)
    seen = []

    def during_call():
        seen.append(retry_failed_admission(store, admission))
        again = generate_summary_version(store, admission, owner=ExistingOwner(llm))
        seen.append(again.code)

    llm = FakeCompletion(hook=during_call)
    outcome = generate_summary_version(
        store, admission, owner=ExistingOwner(llm), pdf_adapter=fake_pdf
    )
    assert outcome.code == "ok"
    assert seen == [None, "generation_in_progress"]
    assert retry_failed_admission(store, admission) is None


def test_torn_journal_with_free_lease_is_retried(tmp_path):
    store, session, job = synthetic(tmp_path)
    admission = _admit(store, job)
    _crashed(session, admission, torn=True)
    owner = ExistingOwner(FakeCompletion())
    assert generate_summary_version(store, admission, owner=owner).code == (
        "interrupted_admission"
    )
    retry = retry_failed_admission(store, admission)
    assert retry.to_dict()["admission_id"] == "v1-retry-1"


def test_journal_from_before_leases_is_never_called_stale(tmp_path):
    store, session, job = synthetic(tmp_path)
    admission = _admit(store, job)
    _crashed(session, admission, lease=False)
    owner = ExistingOwner(FakeCompletion())
    assert generate_summary_version(store, admission, owner=owner).code == (
        "incomplete_admission"
    )
    assert retry_failed_admission(store, admission) is None
    assert not (session / "summary_requests" / "v1.lease").exists()


def test_interrupted_last_retry_reports_exhausted_budget(tmp_path):
    store, session, job = synthetic(tmp_path)
    value = _admit(store, job).to_dict()
    last = GenerationAdmission(
        canonical({**value, "admission_id": f"v1-retry-{MAX_RETRIES}"})
    )
    _crashed(session, last)
    owner = ExistingOwner(FakeCompletion())
    assert generate_summary_version(store, last, owner=owner).code == (
        "retry_exhausted"
    )
    assert retry_failed_admission(store, last) is None


def test_pipeline_rerun_after_worker_crash_generates_retry(tmp_path, monkeypatch):
    store, session, job = synthetic(tmp_path)
    admission = prepare_pipeline_admission(
        store, Session(session), job, context_budget=4096
    )
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *a, **k: False)
    with pytest.raises(NativePipelineIncompleteError):
        run(store, session, job, _failing_owner(), admission)
    admission_id = admission.to_dict()["admission_id"]
    journal = session / "summary_requests" / f"{admission_id}.jsonl"
    lines = journal.read_bytes().splitlines(keepends=True)
    assert json.loads(lines[-1])["kind"] == "failed"
    journal.write_bytes(b"".join(lines[:-1]))
    owner = ExistingOwner(FakeCompletion())
    run(store, session, job, owner, None)
    checkpoint = json.loads((session / ".native-pipeline.json").read_text())
    assert checkpoint["summary_version"]["version_id"] == admission_id + "-retry-1"
    assert len(owner.llm.calls) == 1


@pytest.mark.parametrize("second_hop", ["failed", "crashed"])
def test_pipeline_retry_chain_advances_past_a_failed_retry(
    tmp_path, monkeypatch, second_hop
):
    store, session, job = synthetic(tmp_path)
    admission = prepare_pipeline_admission(
        store, Session(session), job, context_budget=4096
    )
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *a, **k: False)
    with pytest.raises(NativePipelineIncompleteError):
        run(store, session, job, _failing_owner(), admission)
    with pytest.raises(NativePipelineIncompleteError):
        run(store, session, job, _failing_owner(), None)
    base = admission.to_dict()["admission_id"]
    if second_hop == "crashed":
        journal = session / "summary_requests" / f"{base}-retry-1.jsonl"
        lines = journal.read_bytes().splitlines(keepends=True)
        assert json.loads(lines[-1])["kind"] == "failed"
        journal.write_bytes(b"".join(lines[:-1]))
    owner = ExistingOwner(FakeCompletion())
    run(store, session, job, owner, None)
    checkpoint = json.loads((session / ".native-pipeline.json").read_text())
    assert checkpoint["summary_version"]["version_id"] == base + "-retry-2"
    assert len(owner.llm.calls) == 1


def test_pipeline_reports_spent_retry_budget(tmp_path, monkeypatch):
    store, session, job = synthetic(tmp_path)
    admission = prepare_pipeline_admission(
        store, Session(session), job, context_budget=4096
    )
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *a, **k: False)
    for first in [admission] + [None] * MAX_RETRIES:
        with pytest.raises(NativePipelineIncompleteError):
            run(store, session, job, _failing_owner(), first)
    owner = ExistingOwner(FakeCompletion())
    with pytest.raises(SummaryIncompleteError) as caught:
        run(store, session, job, owner, None)
    assert caught.value.reason == "retry_exhausted"
    assert owner.llm.calls == []

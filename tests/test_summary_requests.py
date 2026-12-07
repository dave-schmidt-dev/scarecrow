"""Actual GGUF call seam and canonical snapshot admission, synthetic inputs only."""

import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest

from scarecrow.components.assets import LoadReceipt, inspect_asset
from scarecrow.components.settings_store import Selection
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.summarizer.backends import GenerationSettings, SummaryJob, _generate
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.requests import (
    FrozenRequest,
    RequestJournal,
    bind_request_journal,
    canonical,
    digest,
    validate_call_evidence,
)
from scarecrow.summarizer.stored_snapshot import admission_events
from tests.test_component_job_snapshots import fixture_bytes


class FakeCompletion:
    def __init__(self, journal=None, outputs=None, hook=None):
        self.calls = []
        self.journal = journal
        self.outputs = list(outputs or ["## Summary\n\nSynthetic summary."])
        self.hook = hook

    def create_chat_completion(self, **kwargs):
        if self.journal:
            assert self.journal.read()[-1]["request"]["kwargs"] == kwargs
        self.calls.append(kwargs)
        if self.hook:
            self.hook()
        output = self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
        if isinstance(output, Exception):
            raise output
        return {
            "choices": [{"message": {"content": output}}],
            "usage": {"total_tokens": 12},
        }


class ExistingOwner:
    owner_id = "synthetic-existing-owner"

    def __init__(self, llm):
        self.llm = llm
        self.jobs = []
        self.closed = False

    def create_backend(self, job, ctx_size):
        self.jobs.append(job)
        self.job = job
        self.ctx_size = ctx_size
        return self

    def load(self):
        pass

    def generate(self, system_prompt, user_content):
        return _generate(
            Path(self.job.selection.asset.path),
            system_prompt,
            user_content,
            self.ctx_size,
            llm=self.llm,
            generation=self.job.generation,
        )

    def close(self):
        self.closed = True


def synthetic(root, *, segments=False):
    session = root / "synthetic"
    session.mkdir()
    events = [
        {"type": "transcript", "text": "raw fixture", "source": "sys"},
        {"type": "note", "tag": "TASK", "text": "synthetic task"},
    ]
    if segments:
        events += [
            {"type": "segment_boundary"},
            {"type": "transcript", "text": "second", "source": "mic"},
        ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    for name in (
        "audio.wav",
        "summary.md",
        "summary_seg1.md",
        "summary.html",
        "summary.pdf",
    ):
        (session / name).write_bytes(b"legacy synthetic original")
    asset_path = root / "synthetic.gguf"
    asset_path.write_bytes(fixture_bytes())
    asset = inspect_asset(asset_path)
    selection = Selection(
        1, asset, LoadReceipt(ExistingOwner.owner_id, asset.sha256, "fixture", True)
    )
    job = SummaryJob(selection, GenerationSettings(99))
    store = RecordingDocumentStore(root)
    return store, session, job


def fake_pdf(html, pdf):
    pdf.write_bytes(b"PDF:" + html.read_bytes())
    return True


def test_optional_sampling_settings_survive_publication_and_reject_drift(tmp_path):
    store, session, job = synthetic(tmp_path)
    job = replace(
        job, generation=replace(job.generation, presence_penalty=1.0, min_p=0.1)
    )
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="sampling", context_budget=4096
    )
    outcome = generate_summary_version(
        store, admission, owner=ExistingOwner(FakeCompletion()), pdf_adapter=fake_pdf
    )
    assert outcome.version is not None
    records = RequestJournal(session / "summary_requests/sampling.jsonl").read()
    record = next(row for row in records if row["kind"] == "request")
    request = record["request"]
    admitted = request["identity"]["job"]
    request["kwargs"]["presence_penalty"] = True
    record["digest"] = digest(canonical(request))
    with pytest.raises(ValueError, match="call_identity_mismatch"):
        validate_call_evidence(records, job=admitted, context_budget=4096)
    request["kwargs"]["presence_penalty"] = 1.0
    for field in ("presence_penalty", "min_p"):
        original = request["kwargs"].pop(field)
        for override in (None, original / 2):
            if override is not None:
                request["kwargs"][field] = override
            record["digest"] = digest(canonical(request))
            with pytest.raises(ValueError, match="call_identity_mismatch"):
                validate_call_evidence(records, job=admitted, context_budget=4096)
        request["kwargs"][field] = original


def test_initial_retry_exact_kwargs_and_frozen_identity(tmp_path, caplog):
    journal = RequestJournal(tmp_path / "request.jsonl")
    llm = FakeCompletion(journal, ["private reasoning", "retry synthetic output"])
    settings = GenerationSettings(99, 0.7, 0.2, 1.2, 12, 0.8)
    identity = {"asset": "admitted", "settings": {"temperature": 0.7}}
    with (
        caplog.at_level(logging.DEBUG),
        bind_request_journal(journal, identity, "initial"),
    ):
        identity["asset"] = "mutated"
        _generate(
            tmp_path / "synthetic.gguf",
            "private prompt",
            "private user",
            1024,
            llm=llm,
            generation=settings,
        )
    requests = [r["request"] for r in journal.read() if r["kind"] == "request"]
    assert [r["kwargs"] for r in requests] == llm.calls
    assert requests[0]["identity"]["asset"] == "admitted"
    assert requests[0]["kwargs"] == {
        "messages": [
            {"role": "system", "content": "private prompt"},
            {"role": "user", "content": "private user"},
        ],
        "max_tokens": 99,
        "temperature": 0.7,
        "repeat_penalty": 1.2,
        "top_k": 12,
        "top_p": 0.8,
    }
    assert requests[1]["kwargs"]["temperature"] == 0.2
    assert requests[1]["kwargs"]["messages"][-1] == {
        "role": "assistant",
        "content": "## Summary\n\n",
    }
    assert all(
        secret not in caplog.text
        for secret in (
            "private prompt",
            "private user",
            "private reasoning",
            "retry synthetic output",
        )
    )
    request = FrozenRequest(canonical(requests[0]))
    request.to_dict()["kwargs"]["temperature"] = 1
    assert request.to_dict() == requests[0]


def test_failure_scrub_and_journal_capacity(tmp_path, monkeypatch, caplog):
    journal = RequestJournal(tmp_path / "request.jsonl")
    llm = FakeCompletion(journal, [RuntimeError("sensitive exception payload")])
    with (
        caplog.at_level(logging.DEBUG),
        bind_request_journal(journal, {}, "initial"),
        pytest.raises(RuntimeError, match="completion_failed"),
    ):
        _generate(tmp_path / "fake", "secret", "rounds", 1024, llm=llm)
    assert journal.read()[-1]["code"] == "completion_failed"
    assert "sensitive exception payload" not in journal.path.read_text()
    assert "sensitive exception payload" not in caplog.text
    old = journal.path.read_bytes()
    monkeypatch.setattr("scarecrow.summarizer.requests.MAX_JOURNAL_BYTES", len(old))
    with pytest.raises(ValueError, match="capacity"):
        journal.append({"kind": "more"})
    assert journal.path.read_bytes() == old


def test_snapshot_corrections_frozen_and_segment_synthesis_calls(tmp_path, monkeypatch):
    store, session, job = synthetic(tmp_path, segments=True)
    snapshot = store.snapshot_for_job("synthetic", 0)
    entry = snapshot["entries"][0]
    store.apply_edits(
        "synthetic",
        edits=[
            {
                "entry_id": entry["entry_id"],
                "expected_digest": entry["source_digest"],
                "text": "corrected synthetic text",
            }
        ],
        mutation_id="correct",
        expected_revision=0,
        expected_source_sha256=snapshot["source_digest"],
    )
    admission = admit_generation(
        store,
        "synthetic",
        1,
        job,
        admission_id="v1",
        context_budget=4096,
        context="explicit context",
        task_guidance="explicit guidance",
    )
    detached = admission.to_dict()
    detached["snapshot"]["source_digest"] = "outside mutation"
    monkeypatch.setattr("scarecrow.config.SUMMARIZER_OUTPUT_BUDGET", 12345)
    llm = FakeCompletion()
    owner = ExistingOwner(llm)
    outcome = generate_summary_version(
        store, admission, owner=owner, pdf_adapter=fake_pdf
    )
    assert outcome.code == "ok"
    assert len(llm.calls) == 3
    assert "corrected synthetic text" in llm.calls[0]["messages"][1]["content"]
    assert "explicit context" in llm.calls[0]["messages"][0]["content"]
    assert "explicit guidance" in llm.calls[-1]["messages"][0]["content"]
    assert all(call["max_tokens"] == 99 for call in llm.calls)
    records = json.loads((session / "summary_versions/v1/requests.json").read_bytes())
    requests = [r for r in records if r["kind"] == "request"]
    assert [r["request"]["kwargs"] for r in requests] == llm.calls
    assert [r["request"]["phase"] for r in requests] == [
        "segment-0",
        "segment-1",
        "synthesis",
    ]
    assert owner.closed


def test_live_source_drift_rejected_without_model_call(tmp_path):
    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="v1", context_budget=4096
    )
    (session / "transcript.jsonl").write_text("changed source")
    owner = ExistingOwner(FakeCompletion())
    outcome = generate_summary_version(store, admission, owner=owner)
    assert outcome.code == "generation_failed"
    assert owner.jobs == []
    journal = RequestJournal(session / "summary_requests/v1.jsonl")
    assert [r["kind"] for r in journal.read()] == ["admitted", "failed"]


def test_human_names_annotations_visibility_are_frozen(tmp_path):
    store, session, job = synthetic(tmp_path)
    event = {
        "type": "transcript",
        "text": "fixture",
        "source": "sys",
        "speaker": "machine",
        "run_id": "run",
        "segment_id": "1",
        "cluster_label": "A",
        "membership_proven": True,
    }
    notes = [
        {"type": "note", "tag": "TASK", "text": "keep task"},
        {"type": "note", "tag": "NOTE", "text": "hide note"},
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in [event, *notes])
    )
    doc = store.load_document("synthetic")
    store.recording_voice_assign(
        "synthetic",
        run_id="run",
        segment_id="1",
        source="sys",
        cluster_label="A",
        name="Human",
        mutation_id="voice",
        expected_revision=0,
        expected_source_sha256=doc.source_sha256,
    )
    projection = store.snapshot_for_job("synthetic", 1)
    hidden = projection["entries"][-1]
    store.apply_edits(
        "synthetic",
        edits=[
            {
                "entry_id": hidden["entry_id"],
                "expected_digest": hidden["source_digest"],
                "is_deleted": True,
                "text": hidden["text"],
            }
        ],
        mutation_id="hide",
        expected_revision=1,
        expected_source_sha256=doc.source_sha256,
    )
    admission = admit_generation(
        store, "synthetic", 2, job, admission_id="v1", context_budget=4096
    )
    owner = ExistingOwner(FakeCompletion())
    outcome = generate_summary_version(
        store, admission, owner=owner, pdf_adapter=fake_pdf
    )
    assert outcome.code == "ok"
    user = owner.llm.calls[0]["messages"][1]["content"]
    assert "[Human]: fixture" in user and "keep task" in user
    assert "hide note" not in user
    assert len(admission_events(admission.to_dict())) == 2
    assert admission.to_dict()["snapshot"]["visibility"][hidden["entry_id"]] is False


def test_unqualified_selection_and_foreign_owner_fail_before_model_output_io(tmp_path):
    store, session, job = synthetic(tmp_path)
    unverified = SummaryJob(Selection(1, job.selection.asset), job.generation)
    with pytest.raises(ValueError, match="qualified_selection"):
        admit_generation(
            store,
            "synthetic",
            0,
            unverified,
            admission_id="unqualified",
            context_budget=4096,
        )
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="owner", context_budget=4096
    )
    owner = ExistingOwner(FakeCompletion())
    owner.owner_id = "different-owner"
    with pytest.raises(ValueError, match="qualified_existing_owner"):
        generate_summary_version(store, admission, owner=owner)
    assert owner.jobs == [] and owner.llm.calls == []
    assert not (session / "summary_requests").exists()
    assert not (session / "summary_versions").exists()

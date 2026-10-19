"""Summary admission uses current canonical corrections and immutable context."""

import json

import pytest

from scarecrow.native_runtime.summary_versions import (
    load_admission,
    prepare_pipeline_admission,
)
from scarecrow.summarizer.stored_snapshot import admission_events
from tests.test_summary_pipeline_consumers import Session
from tests.test_summary_requests import synthetic


def test_persisted_projection_is_independent_of_future_settings_and_edits(
    tmp_path, monkeypatch
):
    store, session, job = synthetic(tmp_path)
    snap = store.snapshot_for_job(session.name, 0)
    entry = snap["entries"][0]
    store.apply_edits(
        session.name,
        edits=[
            {
                "entry_id": entry["entry_id"],
                "expected_digest": entry["source_digest"],
                "text": "admitted human correction",
            }
        ],
        mutation_id="correct",
        expected_revision=0,
        expected_source_sha256=snap["source_digest"],
    )
    admission = prepare_pipeline_admission(
        store,
        Session(session),
        job,
        context="explicit context",
        task_guidance="explicit guidance",
        context_budget=2048,
    )
    value = admission.to_dict()
    assert admission_events(value)[0]["text"] == "admitted human correction"
    assert value["context"] == "explicit context" and value["context_budget"] == 2048
    ref = json.loads((session / ".native-pipeline.json").read_text())["admission"]
    assert load_admission(store, session.name, ref) == admission

    def forbidden(*a, **k):
        pytest.fail("recovery reread future context or guidance")

    monkeypatch.setattr(
        "scarecrow.summarizer.prompts._load_permanent_context", forbidden
    )
    monkeypatch.setattr(
        "scarecrow.summarizer.prompts._validated_task_guidance", forbidden
    )
    assert prepare_pipeline_admission(store, Session(session), None) == admission
    assert (
        prepare_pipeline_admission(
            store, Session(session), job, context="future context", context_budget=9999
        )
        == admission
    )
    (session / "summary_requests" / f"{ref['admission_id']}.admission.json").write_text(
        "{}"
    )
    with pytest.raises(ValueError):
        load_admission(store, session.name, ref)

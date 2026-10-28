"""Fail-closed guards for successor summary admissions."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from scarecrow.native_runtime.summary_admission import persist_admission
from scarecrow.native_runtime.summary_successor import finalize_speaker_admission
from scarecrow.native_runtime.summary_versions import prepare_pipeline_admission
from scarecrow.recording_document import (
    DocumentRevisionConflictError,
    DocumentSourceConflictError,
)
from scarecrow.summarizer.generation import GenerationAdmission
from scarecrow.summarizer.requests import canonical
from tests.test_summary_requests import synthetic


def _speaker_drift(tmp_path):
    store, session, job = synthetic(tmp_path)
    (session / "speakers_segments.json").write_text(json.dumps({"segments": {}}))
    admission = prepare_pipeline_admission(
        store, SimpleNamespace(session_dir=session), job, context_budget=4096
    )
    checkpoint_path = session / ".native-pipeline.json"
    checkpoint = json.loads(checkpoint_path.read_text())
    checkpoint["completed"] = ["diarize", "speaker_review"]
    checkpoint_path.write_text(json.dumps(checkpoint))
    (session / "speakers_segments.json").write_text(
        json.dumps({"segments": {"1": {"SPEAKER_00": "Reviewed Name"}}})
    )
    return store, session, admission, checkpoint_path, checkpoint


@pytest.mark.parametrize(
    ("field", "error"),
    [
        ("revision", DocumentRevisionConflictError),
        ("source_sha256", DocumentSourceConflictError),
    ],
)
def test_speaker_mapping_drift_does_not_absorb_document_edits(
    tmp_path, monkeypatch, field, error
):
    store, session, admission, *_ = _speaker_drift(tmp_path)
    load_document = store.load_document

    def edited_document(*args, **kwargs):
        document = load_document(*args, **kwargs)
        replacement = document.revision + 1 if field == "revision" else "0" * 64
        return replace(document, **{field: replacement})

    monkeypatch.setattr(store, "load_document", edited_document)
    with pytest.raises(error):
        finalize_speaker_admission(store, session.name, admission)


def test_successor_rejects_mismatched_checkpoint_admission(tmp_path):
    store, session, admission, checkpoint_path, checkpoint = _speaker_drift(tmp_path)
    checkpoint["admission"] = {
        "admission_id": "unrelated-admission",
        "admission_digest": "0" * 64,
    }
    checkpoint_path.write_text(json.dumps(checkpoint))

    with pytest.raises(ValueError, match="summary_admission_checkpoint_changed"):
        finalize_speaker_admission(store, session.name, admission)


def test_successor_fails_closed_for_legacy_connected_source_without_context(
    tmp_path, monkeypatch
):
    store, session, admission, checkpoint_path, checkpoint = _speaker_drift(tmp_path)
    value = admission.to_dict()
    value["admission_id"] = "legacy-connected-source"
    value["rich_transcript"]["connected_sources"] = [{"source_id": "legacy-source"}]
    value.pop("rich_context", None)
    legacy_admission = GenerationAdmission(canonical(value))
    checkpoint["admission"] = persist_admission(store, legacy_admission)
    checkpoint_path.write_text(json.dumps(checkpoint))
    monkeypatch.setattr(
        "scarecrow.native_runtime.summary_successor._admit_generation",
        lambda *_args, **_kwargs: pytest.fail("legacy context must not be rebuilt"),
    )

    with pytest.raises(ValueError, match="frozen_rich_context_unavailable"):
        finalize_speaker_admission(store, session.name, legacy_admission)


def test_successor_requires_matching_session_argument(tmp_path):
    store, _session, admission, *_ = _speaker_drift(tmp_path)

    with pytest.raises(ValueError, match="summary_admission_session_mismatch"):
        finalize_speaker_admission(store, "different-session", admission)

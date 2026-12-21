"""Archive title model binding tests."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow.components.assets import LoadReceipt
from scarecrow.components.settings_store import Selection
from scarecrow.native_runtime import summary_admission
from scarecrow.native_runtime.summary_versions import prepare_pipeline_admission
from scarecrow.recording_document import DocumentReadOnlyError
from scarecrow.session_layout import NATIVE_PIPELINE, SUMMARY_REQUESTS
from scarecrow.summarizer.backends import GenerationSettings, SummaryJob
from scarecrow.summarizer.requests import safe_id
from scarecrow.summarizer.versions import _read_regular
from tests.test_archive_component_jobs import fixture
from tests.test_archive_job_path import (
    FakeLlama,
    model,  # noqa: F401 - fixture used by pytest
    runtime_with_child,
    terminal_job,
)


def make_admission(
    runtime,
    session,
    *,
    owner_id=None,
    asset_sha256=None,
    runtime_name="llama-cpp-python",
    synthetic=False,
    completed=("summarize",),
):
    asset = runtime._component_selection.asset
    oid = (
        owner_id
        if owner_id is not None
        else runtime.component_processing_owner.owner_id
    )
    asha = asset_sha256 if asset_sha256 is not None else asset.sha256
    receipt = LoadReceipt(oid, asha, runtime_name, synthetic)
    selection = Selection(1, asset, receipt)
    # Only the admitted selection is reused; a small budget fits the fixture context.
    job = SummaryJob(selection, GenerationSettings(99))
    admission = prepare_pipeline_admission(
        runtime.document_store,
        SimpleNamespace(session_dir=session),
        job,
        context_budget=4096,
    )
    checkpoint_path = NATIVE_PIPELINE.at(session)
    data = json.loads(_read_regular(checkpoint_path))
    data["completed"] = list(completed)
    checkpoint_path.write_text(json.dumps(data))
    return admission, job


def admit_title(runtime, session, intent="title1"):
    snapshot = runtime.document_store.snapshot_for_job(session.name, 0)
    return runtime.admit_archive_job(
        recording_id=session.name,
        expected_revision=0,
        intent_id=intent,
        kind="title",
        system="Return one descriptive local title.",
        template={"title_contract": 1, "date": "2026-10-18"},
        expected_source_sha256=snapshot["source_digest"],
        expected_projection_digest=snapshot.projection_digest,
    )


def admit_report(runtime, session, intent="report1"):
    return runtime.admit_archive_job(
        recording_id=session.name,
        expected_revision=0,
        intent_id=intent,
        kind="report",
        user_initiated=True,
        system="Produce the requested report.",
        template={"name": "fixture"},
    )


def test_title_job_binds_admitted_summary_model_and_completes(
    tmp_path,
    model,  # noqa: F811
):
    children = []
    runtime, session = runtime_with_child(tmp_path, children)
    try:
        admission, _job = make_admission(runtime, session)
        runtime._component_selection = Selection()
        snapshot = runtime.document_store.snapshot_for_job(session.name, 0)
        model["llm"] = FakeLlama('{"title": "Quarterly Budget Review Plan"}')
        runtime.admit_archive_job(
            recording_id=session.name,
            expected_revision=0,
            intent_id="title1",
            kind="title",
            system="Return one descriptive local title.",
            template={"title_contract": 1, "date": "2026-10-18"},
            expected_source_sha256=snapshot["source_digest"],
            expected_projection_digest=snapshot.projection_digest,
        )
        frozen = json.loads(runtime._archive_jobs["title1"]["raw"])
        admitted_sha256 = admission.to_dict()["job"]["selection"]["asset"]["sha256"]
        assert frozen["job"]["selection"]["asset"]["sha256"] == admitted_sha256
        runtime.start_archive_job("title1")
        status = terminal_job(runtime, "title1")
        assert status["state"] == "completed", status["error"]
        result = json.loads(Path(status["result_path"]).read_text())
        assert result["title"]["display_title"] == (
            "2026-10-18 Quarterly Budget Review Plan"
        )
    finally:
        runtime.shutdown()


def test_empty_selection_no_checkpoint_raises_owner_required(tmp_path):
    runtime, _capture, session = fixture(tmp_path)
    try:
        runtime._component_selection = Selection()
        with pytest.raises(ValueError, match="qualified_existing_local_owner_required"):
            admit_title(runtime, session)
    finally:
        runtime.shutdown()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"owner_id": "other-owner"},
        {"synthetic": True},
    ],
)
def test_unqualified_admission_receipt_refused(tmp_path, kwargs):
    runtime, _capture, session = fixture(tmp_path)
    try:
        make_admission(runtime, session, **kwargs)
        runtime._component_selection = Selection()
        with pytest.raises(ValueError, match="qualified_existing_local_owner_required"):
            admit_title(runtime, session)
    finally:
        runtime.shutdown()


def test_corrupted_admission_digest_refused(tmp_path):
    runtime, _capture, session = fixture(tmp_path)
    try:
        admission, _job = make_admission(runtime, session)
        admission_id = admission.to_dict()["admission_id"]
        admission_path = (
            SUMMARY_REQUESTS.at(session) / f"{safe_id(admission_id)}.admission.json"
        )
        # Still valid JSON, so the refusal comes from the recorded digest.
        admission_path.write_bytes(admission_path.read_bytes() + b"\n")
        runtime._component_selection = Selection()
        with pytest.raises(ValueError, match="qualified_existing_local_owner_required"):
            admit_title(runtime, session)
    finally:
        runtime.shutdown()


def test_invalidated_saved_selection_refused(tmp_path):
    runtime, _capture, session = fixture(tmp_path)
    try:
        make_admission(runtime, session)
        runtime._component_selection = Selection(invalidated=True)
        with pytest.raises(ValueError, match="qualified_existing_local_owner_required"):
            admit_title(runtime, session)
    finally:
        runtime.shutdown()


def test_report_uses_admitted_model_when_nothing_is_saved(tmp_path):
    runtime, _capture, session = fixture(tmp_path)
    try:
        admission, _job = make_admission(runtime, session)
        runtime._component_selection = Selection()
        admit_report(runtime, session)
        frozen = json.loads(runtime._archive_jobs["report1"]["raw"])
        admitted = admission.to_dict()["job"]["selection"]["asset"]["sha256"]
        assert frozen["job"]["selection"]["asset"]["sha256"] == admitted
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("case", ["no_summary", "invalidated"])
def test_report_without_a_usable_model_refused(tmp_path, case):
    runtime, _capture, session = fixture(tmp_path)
    try:
        if case == "invalidated":
            make_admission(runtime, session)
        runtime._component_selection = Selection(invalidated=case == "invalidated")
        with pytest.raises(ValueError, match="qualified_existing_local_owner_required"):
            admit_report(runtime, session)
    finally:
        runtime.shutdown()


def test_verified_selection_saved_before_run_fails_with_model_changed(
    tmp_path,
    model,  # noqa: F811
):
    children = []
    runtime, session = runtime_with_child(tmp_path, children)
    verified = runtime._component_selection
    try:
        make_admission(runtime, session)
        runtime._component_selection = Selection()
        snapshot = runtime.document_store.snapshot_for_job(session.name, 0)
        model["llm"] = FakeLlama('{"title": "Quarterly Budget Review Plan"}')
        runtime.admit_archive_job(
            recording_id=session.name,
            expected_revision=0,
            intent_id="title1",
            kind="title",
            system="Return one descriptive local title.",
            template={"title_contract": 1, "date": "2026-10-18"},
            expected_source_sha256=snapshot["source_digest"],
            expected_projection_digest=snapshot.projection_digest,
        )
        runtime._component_selection = verified
        runtime.start_archive_job("title1")
        status = terminal_job(runtime, "title1")
        assert status["state"] == "failed"
        assert status["error"] == "archive_model_changed"
    finally:
        runtime.shutdown()


def test_unverified_selection_saved_before_run_fails_with_owner_required(
    tmp_path,
    model,  # noqa: F811
):
    children = []
    runtime, session = runtime_with_child(tmp_path, children)
    asset = runtime._component_selection.asset
    try:
        make_admission(runtime, session)
        runtime._component_selection = Selection()
        snapshot = runtime.document_store.snapshot_for_job(session.name, 0)
        model["llm"] = FakeLlama('{"title": "Quarterly Budget Review Plan"}')
        runtime.admit_archive_job(
            recording_id=session.name,
            expected_revision=0,
            intent_id="title1",
            kind="title",
            system="Return one descriptive local title.",
            template={"title_contract": 1, "date": "2026-10-18"},
            expected_source_sha256=snapshot["source_digest"],
            expected_projection_digest=snapshot.projection_digest,
        )
        runtime._component_selection = Selection(asset=asset, receipt=None)
        runtime.start_archive_job("title1")
        status = terminal_job(runtime, "title1")
        assert status["state"] == "failed"
        assert status["error"] == "qualified_existing_local_owner_required"
    finally:
        runtime.shutdown()


def test_admission_removed_before_run_fails_with_owner_required(
    tmp_path,
    model,  # noqa: F811
    caplog,
):
    children = []
    runtime, session = runtime_with_child(tmp_path, children)
    try:
        admission, _job = make_admission(runtime, session)
        runtime._component_selection = Selection()
        model["llm"] = FakeLlama('{"title": "Quarterly Budget Review Plan"}')
        admit_title(runtime, session)
        admission_id = admission.to_dict()["admission_id"]
        (
            SUMMARY_REQUESTS.at(session) / f"{safe_id(admission_id)}.admission.json"
        ).unlink()
        runtime.start_archive_job("title1")
        status = terminal_job(runtime, "title1")
        assert status["state"] == "failed"
        assert status["error"] == "qualified_existing_local_owner_required"
        assert "Summary model fallback unavailable" in caplog.text
        assert not children
    finally:
        runtime.shutdown()


def test_missing_checkpoint_is_a_silent_miss(tmp_path, caplog):
    runtime, _capture, session = fixture(tmp_path)
    try:
        runtime._component_selection = Selection()
        with pytest.raises(ValueError, match="qualified_existing_local_owner_required"):
            admit_title(runtime, session)
        assert "Summary model fallback unavailable" not in caplog.text
    finally:
        runtime.shutdown()


def test_load_admission_read_only_error_refused(tmp_path, monkeypatch):
    runtime, _capture, session = fixture(tmp_path)
    try:
        make_admission(runtime, session)
        runtime._component_selection = Selection()

        def broken_load(*_args, **_kwargs):
            raise DocumentReadOnlyError("read_only")

        monkeypatch.setattr(summary_admission, "load_admission", broken_load)
        with pytest.raises(ValueError, match="qualified_existing_local_owner_required"):
            admit_title(runtime, session)
    finally:
        runtime.shutdown()


def test_admission_checkpoint_without_summarize_refused(tmp_path):
    runtime, _capture, session = fixture(tmp_path)
    try:
        make_admission(runtime, session, completed=())
        runtime._component_selection = Selection()
        with pytest.raises(ValueError, match="qualified_existing_local_owner_required"):
            admit_title(runtime, session)
    finally:
        runtime.shutdown()

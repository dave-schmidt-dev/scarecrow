"""Generation/digest-bound request paging through the same Python services."""

import json
import threading
import time

from scarecrow.components.settings_store import SettingsStore
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import CommandName, RuntimeCommand, RuntimeErrorCode
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.inspection import read_version_requests, request_text
from scarecrow.summarizer.stored_snapshot import admission_prompts
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


def make_version(tmp_path, admission_id="paged", text="\U0001f600é" * 6000):
    store, session, job = synthetic(tmp_path)
    (session / "transcript.jsonl").write_text(
        json.dumps({"type": "transcript", "text": text, "source": "sys"}) + "\n"
    )
    admission = admit_generation(
        store, session.name, 0, job, admission_id=admission_id, context_budget=65536
    )
    version = generate_summary_version(
        store,
        admission,
        owner=ExistingOwner(FakeCompletion()),
        pdf_adapter=fake_pdf,
    ).version
    return store, session, job, version


def make_dispatch(runtime, session):
    def dispatch(name=CommandName.RECORDING_SUMMARY_READ, **payload):
        return runtime.dispatch(
            RuntimeCommand(
                name,
                "paging",
                payload={
                    "recording_id": session.name,
                    "expected_revision": 0,
                    **payload,
                },
            )
        )

    return dispatch


def reference(runtime, session, version_id):
    listing = make_dispatch(runtime, session)(CommandName.RECORDING_SUMMARY_LIST)
    return next(r for r in listing.payload["versions"] if r["version_id"] == version_id)


def test_request_pages_reassemble_exactly_and_bind_identity(tmp_path):
    _store, session, _job, version = make_version(tmp_path)
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        dispatch = make_dispatch(runtime, session)
        row = reference(runtime, session, version.version_id)
        ident = {
            "version_id": row["version_id"],
            "manifest_digest": row["manifest_digest"],
            "summary_digest": row["summary_digest"],
            "view": "request",
        }
        first = dispatch(**ident)
        assert first.ok, first
        digest = first.payload["request_digest"]
        text, payload, pages = "", first.payload, 0
        while True:
            text += payload["request_chunk"]
            pages += 1
            if not payload["has_more"]:
                break
            response = dispatch(
                **ident, request_digest=digest, cursor=payload["next_cursor"]
            )
            assert response.ok, response
            payload = response.payload
        expected = request_text(read_version_requests(session, version.version_id)[0])
        assert pages > 2 and text == expected
        assert "\U0001f600é" * 100 in text
        # cursor identity drift: wrong/missing request digest, wrong manifest
        for drift in ({"request_digest": "0" * 64}, {}):
            response = dispatch(**ident, cursor=10, **drift)
            assert response.error_code == RuntimeErrorCode.STALE
        wrong = dispatch(**{**ident, "manifest_digest": "0" * 64}, cursor=0)
        assert wrong.error_code == RuntimeErrorCode.STALE
        assert not dispatch(**ident, request_digest=digest, cursor=10**9).ok
        assert not dispatch(**ident, request_index=5).ok
        assert not dispatch(**{**ident, "view": "bogus"}).ok
    finally:
        runtime.shutdown()


def test_cursor_from_another_generation_is_rejected(tmp_path):
    store, session, job, first = make_version(tmp_path)
    admission = admit_generation(
        store, session.name, 0, job, admission_id="second", context_budget=65536
    )
    second = generate_summary_version(
        store,
        admission,
        owner=ExistingOwner(FakeCompletion(outputs=["## Summary\n\nother"])),
        pdf_adapter=fake_pdf,
    ).version
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        dispatch = make_dispatch(runtime, session)
        a = reference(runtime, session, first.version_id)
        b = reference(runtime, session, second.version_id)
        page = dispatch(
            version_id=a["version_id"],
            manifest_digest=a["manifest_digest"],
            summary_digest=a["summary_digest"],
            view="request",
        )
        drifted = dispatch(
            version_id=b["version_id"],
            manifest_digest=b["manifest_digest"],
            summary_digest=b["summary_digest"],
            view="request",
            cursor=page.payload["next_cursor"],
            request_digest=page.payload["request_digest"],
        )
        assert drifted.error_code == RuntimeErrorCode.STALE
        stale = dispatch(
            version_id=a["version_id"],
            manifest_digest=a["manifest_digest"],
            summary_digest=a["summary_digest"],
            view="request",
            expected_revision=1,
        )
        assert stale.error_code == RuntimeErrorCode.STALE
    finally:
        runtime.shutdown()


def test_malformed_request_view_payloads_return_bounded_codes(tmp_path):
    _store, session, _job, version = make_version(tmp_path)
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        dispatch = make_dispatch(runtime, session)
        row = reference(runtime, session, version.version_id)
        base = {
            "version_id": row["version_id"],
            "manifest_digest": row["manifest_digest"],
            "summary_digest": row["summary_digest"],
        }
        for extra in (
            {"view": 7},
            {"view": "request", "request_index": "0"},
            {"view": "request", "request_index": True},
            {"view": "request", "request_index": -1},
            {"view": "request", "request_digest": "x" * 1_000_000},
            {"view": "request", "cursor": -1},
            {"view": "request", "byte_budget": 256},
            {"view": "x" * 1_000_000},
        ):
            response = dispatch(**base, **extra)
            assert not response.ok, extra.keys()
            assert response.error_code in {
                RuntimeErrorCode.INVALID_COMMAND,
                RuntimeErrorCode.DOCUMENT_CAPACITY,
                RuntimeErrorCode.DOCUMENT_VALIDATION,
                RuntimeErrorCode.STALE,
            }
            assert len(response.error or "") < 200
    finally:
        runtime.shutdown()


def test_slow_request_page_never_blocks_capture_status_or_stop(tmp_path):
    _store, session, _job, version = make_version(tmp_path, text="short")
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    release, entered = threading.Event(), threading.Event()
    original = runtime.document_store.snapshot_for_job

    def slow(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=10)
        return original(*args, **kwargs)

    runtime.document_store.snapshot_for_job = slow
    try:
        handle = runtime.dispatch_operation(
            RuntimeCommand(
                CommandName.RECORDING_SUMMARY_READ,
                "slow-request-page",
                payload={
                    "recording_id": session.name,
                    "expected_revision": 0,
                    "version_id": version.version_id,
                    "view": "request",
                },
            )
        )
        assert entered.wait(timeout=2) and not handle.done
        for name in (CommandName.STATUS, CommandName.STOP):
            started = time.monotonic()
            response = runtime.dispatch_operation(
                RuntimeCommand(name, f"live-{name.value}"), deadline=1.0
            ).wait(timeout=1.0)
            assert time.monotonic() - started < 1.0
            assert response.result.request_id == f"live-{name.value}"
        assert not handle.done
    finally:
        release.set()
        handle.wait(timeout=5)
        runtime.shutdown()


def test_saved_template_is_frozen_into_runtime_admission(tmp_path):
    from scarecrow.native_runtime.summary_versions import load_admission

    _store, session, job = synthetic(tmp_path)
    settings = SettingsStore(project_root=tmp_path, state_root=tmp_path / "state")
    template = "SAVED {summary_guidance} :: {key_points_guidance}"
    settings.save_template(template, expected_revision=0)
    owner = ExistingOwner(FakeCompletion())
    runtime = RuntimeCoordinator(
        recordings_root=tmp_path,
        component_processing_owner=owner,
        component_settings_store=settings,
    )
    try:
        runtime._component_selection = job.selection
        response = make_dispatch(runtime, session)(
            CommandName.RECORDING_SUMMARY_ADMIT, admission_id="templated"
        )
        assert response.ok, response
        settings.save_template(None, expected_revision=1)
        admission = load_admission(
            runtime.document_store,
            session.name,
            {k: response.payload[k] for k in ("admission_id", "admission_digest")},
        )
        value = admission.to_dict()
        assert value["template"] == template
        assert admission_prompts(value)[0]["system"].startswith("SAVED ")
        assert owner.llm.calls == []
    finally:
        runtime.shutdown()

"""CR-7: Production archive request roundtrip, bridge snapshot, and admission tests.

Tests actual Mac title snapshot bridge request/reply before admission,
real production Swift request fed to Python admission, and inspects saved intent.
Includes:
- Report explicitly selected model
- No saved eligible model rejection
- Short recording, hour-long recording, near/over byte limit
- Realistic token capacity
- No model/network dependencies
- Fixture assertions observe source identities, reply bounds, and persisted job.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path
from types import SimpleNamespace

SOURCE_ROOT = Path(__file__).resolve().parents[1]
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))
if sys.flags.no_site:
    installed_site = (
        Path(sys.executable).absolute().parent.parent
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    if not installed_site.is_dir():
        raise RuntimeError("production uv site-packages is unavailable")
    if str(installed_site) not in sys.path:
        sys.path.append(str(installed_site))


def _load_test_dependencies():
    """Import repository modules after isolated-script path bootstrapping."""
    from scarecrow.components.assets import LoadReceipt, inspect_asset
    from scarecrow.components.settings_store import Selection
    from scarecrow.native_runtime import RuntimeCoordinator, archive_requests
    from scarecrow.native_runtime.summary_versions import prepare_pipeline_admission
    from scarecrow.runtime_protocol import CommandName, RuntimeCommand
    from scarecrow.session_layout import NATIVE_PIPELINE
    from scarecrow.summarizer.backends import GenerationSettings, SummaryJob
    from scarecrow.summarizer.versions import _read_regular
    from tests.test_archive_component_jobs import Capture, fixture
    from tests.test_archive_job_path import recording_sized
    from tests.test_component_job_snapshots import fixture_bytes
    from tests.test_report_jobs import command
    from tests.test_report_jobs import request as report_request
    from tests.test_summary_requests import ExistingOwner, FakeCompletion

    return (
        LoadReceipt,
        inspect_asset,
        Selection,
        RuntimeCoordinator,
        archive_requests,
        prepare_pipeline_admission,
        CommandName,
        RuntimeCommand,
        NATIVE_PIPELINE,
        GenerationSettings,
        SummaryJob,
        _read_regular,
        Capture,
        fixture,
        recording_sized,
        fixture_bytes,
        command,
        report_request,
        ExistingOwner,
        FakeCompletion,
    )


(
    LoadReceipt,
    inspect_asset,
    Selection,
    RuntimeCoordinator,
    archive_requests,
    prepare_pipeline_admission,
    CommandName,
    RuntimeCommand,
    NATIVE_PIPELINE,
    GenerationSettings,
    SummaryJob,
    _read_regular,
    Capture,
    fixture,
    recording_sized,
    fixture_bytes,
    command,
    report_request,
    ExistingOwner,
    FakeCompletion,
) = _load_test_dependencies()

TEST_DATE = "2025-02-03"


def make_production_admission(
    runtime,
    session,
    *,
    owner_id=None,
    asset_sha256=None,
    runtime_name="llama-cpp-python",
    synthetic=False,
    completed=("summarize",),
):
    """Write a pipeline admission matching production post-session summarize."""
    asset = runtime._component_selection.asset
    oid = (
        owner_id
        if owner_id is not None
        else runtime.component_processing_owner.owner_id
    )
    asha = asset_sha256 if asset_sha256 is not None else asset.sha256
    receipt = LoadReceipt(oid, asha, runtime_name, synthetic)
    selection = Selection(1, asset, receipt)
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


def test_mac_title_snapshot_bridge_request_reply_before_admission(tmp_path):
    """Check the recording snapshot exchange used by the Mac client."""
    runtime, _capture, session = fixture(tmp_path)
    try:
        # Client queries snapshot with address and expected revision
        cmd = RuntimeCommand(
            name=CommandName.RECORDING_SNAPSHOT,
            request_id="snap-req-1",
            payload={"recording_id": session.name, "expected_revision": 0},
        )
        response = runtime.dispatch(cmd)

        assert response.ok
        assert response.command == "recording_snapshot"
        assert response.request_id == "snap-req-1"

        payload = response.payload
        assert payload["recording_id"] == session.name
        assert payload["revision"] == 0

        source_digest = payload["source_digest"]
        projection_digest = payload["projection_digest"]
        assert len(source_digest) == 64
        assert len(projection_digest) == 64
        assert all(c in "0123456789abcdef" for c in source_digest)
        assert all(c in "0123456789abcdef" for c in projection_digest)
    finally:
        runtime.shutdown()


def test_report_explicitly_selected_model_in_persisted_job(tmp_path):
    """Check report admission persists the explicitly selected model."""
    runtime, _capture, session = fixture(tmp_path)
    try:
        snapshot = runtime.document_store.snapshot_for_job(session.name, 0)
        intent_id = "report-explicit-model-1"

        # Swift report request from ScarecrowRecordingReportViewModel.generate
        swift_report_payload = {
            "recording_id": session.name,
            "expected_revision": 0,
            "expected_source_sha256": snapshot["source_digest"],
            "expected_projection_digest": snapshot.projection_digest,
            "intent_id": intent_id,
            "template_id": "meeting-report",
            "goal": "Project architecture review",
            "cadence": None,
            "user_initiated": True,
        }

        response = command(runtime, "recording_report_submit", swift_report_payload)
        assert response.ok
        reply = response.payload
        assert reply["intent_id"] == intent_id
        assert reply["kind"] == "report"

        intent_file = session / "archive_jobs" / intent_id / "intent.json"
        assert intent_file.exists()
        persisted = json.loads(intent_file.read_text())

        assert persisted["kind"] == "report"
        assert persisted["user_initiated"] is True
        # Verify explicitly selected model identity is frozen in the job
        selected_asset = runtime._component_selection.asset
        assert persisted["job"]["selection"]["asset"]["sha256"] == selected_asset.sha256
        assert persisted["job"]["selection"]["receipt"]["owner_id"] == (
            runtime.component_processing_owner.owner_id
        )
        assert persisted["job"]["selection"]["receipt"]["runtime"] == "llama-cpp-python"
    finally:
        runtime.shutdown()


def test_no_saved_eligible_model_rejection_for_title(tmp_path):
    """Refuse title admission without an active model or eligible checkpoint."""
    runtime, _capture, session = fixture(tmp_path)
    try:
        # Clear component selection so there is no currently loaded model
        runtime._component_selection = Selection()
        snapshot = runtime.document_store.snapshot_for_job(session.name, 0)

        swift_payload = {
            "recording_id": session.name,
            "expected_revision": 0,
            "expected_source_sha256": snapshot["source_digest"],
            "expected_projection_digest": snapshot.projection_digest,
            "intent_id": "title-no-model",
            "kind": "title",
            "system": "Return one descriptive local title.",
            "template": {"title_contract": 1, "date": TEST_DATE},
        }
        cmd = RuntimeCommand(
            name=CommandName.ARCHIVE_JOB_ADMIT,
            request_id="admit-no-model",
            payload=swift_payload,
        )
        response = runtime.dispatch_archive_job(cmd)

        assert not response.ok
        assert response.error == "qualified_existing_local_owner_required"
        # Nothing should be persisted
        assert not (session / "archive_jobs" / "title-no-model").exists()
    finally:
        runtime.shutdown()


def test_title_admitted_from_saved_eligible_summary_checkpoint(tmp_path):
    """Recover and bind the admitted summary model from its checkpoint."""
    runtime, _capture, session = fixture(tmp_path)
    try:
        # Save a valid completed summary admission checkpoint
        admission, _ = make_production_admission(runtime, session)
        admitted_sha = admission.to_dict()["job"]["selection"]["asset"]["sha256"]

        # Clear in-memory selection
        runtime._component_selection = Selection()

        snapshot = runtime.document_store.snapshot_for_job(session.name, 0)
        swift_payload = {
            "recording_id": session.name,
            "expected_revision": 0,
            "expected_source_sha256": snapshot["source_digest"],
            "expected_projection_digest": snapshot.projection_digest,
            "intent_id": "title-saved-checkpoint",
            "kind": "title",
            "system": "Return one descriptive local title.",
            "template": {"title_contract": 1, "date": TEST_DATE},
        }
        cmd = RuntimeCommand(
            name=CommandName.ARCHIVE_JOB_ADMIT,
            request_id="admit-saved-cp",
            payload=swift_payload,
        )
        response = runtime.dispatch_archive_job(cmd)

        assert response.ok
        assert response.payload["state"] == "admitted"

        intent_file = (
            session / "archive_jobs" / "title-saved-checkpoint" / "intent.json"
        )
        assert intent_file.exists()
        persisted = json.loads(intent_file.read_text())
        assert persisted["job"]["selection"]["asset"]["sha256"] == admitted_sha

        report_intent = "report-saved-checkpoint"
        report = command(
            runtime,
            "recording_report_submit",
            report_request(runtime, session, intent=report_intent),
        )
        assert report.ok, report.error
        report_file = session / "archive_jobs" / report_intent / "intent.json"
        report_job = json.loads(report_file.read_text())["job"]
        assert report_job["selection"]["asset"]["sha256"] == admitted_sha
    finally:
        runtime.shutdown()


def test_short_recording_token_capacity_and_reply_bounds(tmp_path):
    """Check compact prompts and realistic token capacity for a short recording."""
    runtime, _capture, session = fixture(tmp_path)
    try:
        # Fixture recording has a single short transcript line
        snapshot = runtime.document_store.snapshot_for_job(session.name, 0)
        swift_payload = {
            "recording_id": session.name,
            "expected_revision": 0,
            "expected_source_sha256": snapshot["source_digest"],
            "expected_projection_digest": snapshot.projection_digest,
            "intent_id": "title-short",
            "kind": "title",
            "system": "Return one descriptive local title.",
            "template": {"title_contract": 1, "date": TEST_DATE},
        }
        cmd = RuntimeCommand(
            name=CommandName.ARCHIVE_JOB_ADMIT,
            request_id="admit-short",
            payload=swift_payload,
        )
        response = runtime.dispatch_archive_job(cmd)
        assert response.ok

        persisted = json.loads(
            (session / "archive_jobs" / "title-short" / "intent.json").read_text()
        )
        # Context size rounds input + output budget up to 1024, with a 2048 minimum.
        assert 2048 <= persisted["context_size"] <= 8192
        system, prompt = archive_requests.model_request(persisted)
        assert len(system) > 0
        assert len(prompt) > 0
        assert len(prompt) < 1000
    finally:
        runtime.shutdown()


def test_hour_long_recording_token_capacity_and_reply_bounds(tmp_path):
    """Hour-long recording builds a realistic prompt within token capacity bounds."""
    runtime, _capture, session = fixture(tmp_path)
    try:
        # Ten events per minute create an hour-long recording with word timings.
        recording_sized(session, events=600)

        snapshot = runtime.document_store.snapshot_for_job(session.name, 0)
        assert len(snapshot.canonical_json) > 500_000

        swift_payload = {
            "recording_id": session.name,
            "expected_revision": 0,
            "expected_source_sha256": snapshot["source_digest"],
            "expected_projection_digest": snapshot.projection_digest,
            "intent_id": "title-hour-long",
            "kind": "title",
            "system": "Return one descriptive local title.",
            "template": {"title_contract": 1, "date": TEST_DATE},
        }
        cmd = RuntimeCommand(
            name=CommandName.ARCHIVE_JOB_ADMIT,
            request_id="admit-hour",
            payload=swift_payload,
        )
        response = runtime.dispatch_archive_job(cmd)
        assert response.ok

        persisted = json.loads(
            (session / "archive_jobs" / "title-hour-long" / "intent.json").read_text()
        )
        # Sized realistically between 16k and MAX_ARCHIVE_CONTEXT (128k)
        assert 16384 < persisted["context_size"] <= archive_requests.MAX_ARCHIVE_CONTEXT
        _, prompt = archive_requests.model_request(persisted)
        assert "quarterly" in prompt or "budget" in prompt
    finally:
        runtime.shutdown()


def test_real_archive_input_limit_near_and_over(tmp_path):
    """Exercise the configured cap with hidden context outside the model prompt."""
    runtime, _capture, session = fixture(tmp_path)
    try:
        cap = archive_requests.MAX_ARCHIVE_INPUT_BYTES
        assert cap == 6 * 1024 * 1024
        notes = 45
        for _ in range(4):
            transcript = [
                {"type": "transcript", "text": "raw fixture", "source": "sys"}
            ]
            transcript.extend(
                {
                    "type": "note",
                    "tag": "CONTEXT",
                    "text": f"synthetic context {index} " + "x" * (60 * 1024),
                }
                for index in range(notes)
            )
            (session / "transcript.jsonl").write_text(
                "".join(json.dumps(line) + "\n" for line in transcript)
            )
            near = runtime.document_store.snapshot_for_job(session.name, 0)
            size = len(near.canonical_json)
            if int(cap * 0.9) <= size < cap:
                break
            notes = max(1, round(notes * cap * 0.92 / size))
        assert int(cap * 0.9) <= size < cap

        def submit(snapshot, intent):
            payload = {
                "recording_id": session.name,
                "expected_revision": snapshot["revision"],
                "expected_source_sha256": snapshot["source_digest"],
                "expected_projection_digest": snapshot.projection_digest,
                "intent_id": intent,
                "kind": "title",
                "system": "Return one descriptive local title.",
                "template": {"title_contract": 1, "date": TEST_DATE},
            }
            return runtime.dispatch_archive_job(
                RuntimeCommand(CommandName.ARCHIVE_JOB_ADMIT, intent, payload)
            )

        admitted = submit(near, "title-near-real-limit")
        assert admitted.ok and admitted.payload["state"] == "admitted"
        frozen = json.loads(
            (
                session / "archive_jobs" / "title-near-real-limit" / "intent.json"
            ).read_text()
        )
        system, prompt = archive_requests.model_request(frozen)
        assert 2048 <= frozen["context_size"] <= 8192
        assert (
            len(system) < 1000
            and len(prompt) < 1000
            and "synthetic context" not in prompt
        )

        transcript = [{"type": "transcript", "text": "raw fixture", "source": "sys"}]
        transcript.extend(
            {
                "type": "note",
                "tag": "CONTEXT",
                "text": f"synthetic context {index} " + "x" * (60 * 1024),
            }
            for index in range(notes + max(6, notes // 8))
        )
        (session / "transcript.jsonl").write_text(
            "".join(json.dumps(line) + "\n" for line in transcript)
        )
        over = runtime.document_store.snapshot_for_job(session.name, 0)
        assert len(over.canonical_json) > cap
        refused = submit(over, "title-over-real-limit")
        assert not refused.ok and refused.error == "archive_input_capacity"
        assert not (session / "archive_jobs" / "title-over-real-limit").exists()
    finally:
        runtime.shutdown()


def test_start_payload_wire_automatic_report_defaults_and_opt_in():
    """Wire roundtrip tests for START payload automatic report fields."""
    import json

    # Explicit opt-in and template
    payload = json.loads(
        json.dumps(
            {
                "automatic_report": True,
                "automatic_report_template": "meeting-report",
            }
        )
    )
    cmd = RuntimeCommand.from_message(
        {"command": "start", "request_id": "req-1", "payload": payload}
    )
    assert cmd.payload["automatic_report"] is True
    assert type(cmd.payload["automatic_report"]) is bool

    # Legacy start payload with neither field
    empty_payload = {}
    cmd_empty = RuntimeCommand(CommandName.START, "req-2", empty_payload)
    assert "automatic_report" not in cmd_empty.payload

    # Invalid types rejected
    bad_payload = {"automatic_report": "yes"}
    try:
        RuntimeCommand(CommandName.START, "req-3", bad_payload)
        raise AssertionError("should have rejected invalid automatic_report type")
    except ValueError:
        pass

    bad_template = {
        "automatic_report": True,
        "automatic_report_template": "",
    }
    try:
        RuntimeCommand(CommandName.START, "req-4", bad_template)
        raise AssertionError("should have rejected empty automatic_report_template")
    except ValueError:
        pass


def test_start_receiver_persists_only_valid_automatic_report_opt_in(tmp_path):
    import json
    from types import SimpleNamespace

    from scarecrow.capture_executor.monitoring import MonitoringMixin
    from scarecrow.session import Session

    class Receiver(MonitoringMixin):
        def _default_cfg(self):
            return SimpleNamespace(DEFAULT_RECORDINGS_DIR=tmp_path)

        def _session_factory(self, **kwargs):
            return kwargs

    receiver = Receiver()
    accepted = receiver._make_session(
        {
            "recordings_dir": str(tmp_path),
            "automatic_report": True,
            "automatic_report_template": "meeting-report",
        }
    )
    assert accepted["automatic_report"] is True
    assert accepted["automatic_report_template"] == "meeting-report"

    try:
        receiver._make_session({"recordings_dir": str(tmp_path), "automatic_report": 1})
        raise AssertionError("non-boolean Start opt-in was accepted")
    except ValueError as exc:
        assert "automatic_report must be a boolean" in str(exc)

    session = Session(
        base_dir=tmp_path,
        name="auto-report-receiver",
        automatic_report=True,
        automatic_report_template="meeting-report",
    )
    try:
        start = json.loads(
            (session.session_dir / "transcript.jsonl").read_text().splitlines()[0]
        )
        assert start["automatic_report"] is True
        assert start["automatic_report_template"] == "meeting-report"
    finally:
        session.finalize()


def test_recording_report_status_wire_roundtrip(tmp_path):
    """Wire roundtrip tests for recording_report_status query by recording_id."""
    runtime, _, session = fixture(tmp_path)
    try:
        # Status query with recording_id
        cmd = RuntimeCommand(
            name=CommandName.RECORDING_REPORT_STATUS,
            request_id="status-req-1",
            payload={"recording_id": session.name},
        )
        response = runtime.dispatch(cmd)
        assert response.ok
        assert response.payload["recording_id"] == session.name
        assert response.payload["schema_version"] == 1
        assert response.payload["kind"] == "report"

        # Missing both intent_id and recording_id rejected
        bad_cmd = RuntimeCommand(
            name=CommandName.RECORDING_REPORT_STATUS,
            request_id="status-req-2",
            payload={},
        )
        bad_response = runtime.dispatch(bad_cmd)
        assert not bad_response.ok
    finally:
        runtime.shutdown()


def _roundtrip_runtime(recordings_root: Path):
    """Build a synthetic selected-model runtime for one native bridge command."""
    model_path = recordings_root / ".archive-roundtrip.gguf"
    if not model_path.exists():
        model_path.write_bytes(fixture_bytes())
    asset = inspect_asset(model_path)
    owner = ExistingOwner(FakeCompletion())
    runtime = RuntimeCoordinator(
        capture=Capture(),
        recordings_root=recordings_root,
        component_processing_owner=owner,
    )
    runtime._component_selection = Selection(
        1,
        asset,
        LoadReceipt(owner.owner_id, asset.sha256, "llama-cpp-python", True),
    )
    return runtime


def _run_roundtrip_probe() -> int:
    """Dispatch the actual Mac bridge envelope through the production router."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--roundtrip-probe", action="store_true", required=True)
    parser.add_argument("--recordings-root", required=True, type=Path)
    parser.add_argument("--request-base64", required=True)
    args = parser.parse_args()
    envelope = json.loads(base64.b64decode(args.request_base64, validate=True))
    name = CommandName(envelope["name"])
    runtime = _roundtrip_runtime(args.recordings_root)
    try:
        request = RuntimeCommand(
            name=name,
            request_id=envelope["request_id"],
            payload=envelope["payload"],
        )
        if name is CommandName.ARCHIVE_JOB_ADMIT:
            response = runtime.dispatch_archive_job(request)
        else:
            if name is CommandName.RECORDING_REPORT_SUBMIT:
                # Keep production report admission, stopping before inference.
                runtime.start_archive_job = lambda intent: runtime.archive_job_status(
                    intent
                )
            response = runtime.dispatch(request)
        print(json.dumps(response.to_message(), ensure_ascii=False, sort_keys=True))
    finally:
        runtime.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_roundtrip_probe())

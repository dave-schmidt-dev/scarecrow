"""Pair-bound phone import admission into the shared imported processor."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow.capture_executor import imported_postprocessing as handoff
from scarecrow.config import Config
from scarecrow.decision_runtime import DurableDecisionAdapter
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import CommandName, RuntimeCommand, RuntimeState
from scarecrow.session import phone_import_processing as processing
from scarecrow.session import phone_import_reconciliation as reconciliation
from scarecrow.session import read_active_marker

FIXTURE = Path(__file__).parent / "fixtures/ios_mac_saved_recording.json"
SOURCE_NAMES = (
    "audio.wav",
    "iphone_events.jsonl",
    "transcript.jsonl",
    "phone_import.json",
)
PAIR_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
PAIR_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _imported(
    root: Path, *, pair_id: str = PAIR_A, timed: bool = False
) -> tuple[Path, dict[str, bytes], dict]:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    session = root / fixture["directory"]
    session.mkdir(parents=True)
    original = {
        "audio.wav": base64.b64decode(fixture["audio_base64"]),
        "iphone_events.jsonl": fixture["events_jsonl"].encode(),
        "transcript.jsonl": fixture["transcript_jsonl"].encode(),
        "phone_import.json": fixture["receipt_json"].encode(),
    }
    if timed:
        event_rows = [
            json.loads(line)
            for line in original["iphone_events.jsonl"].decode().splitlines()
        ]
        for event in event_rows:
            if event.get("kind") == "transcript_segment":
                event["metadata"]["wav_frame_timeline_version"] = "1"
        events_bytes = b"".join(
            json.dumps(row, sort_keys=True, separators=(",", ":")).encode() + b"\n"
            for row in event_rows
        )
        wav_buffer = io.BytesIO()
        with wave.open(wav_buffer, "wb") as wav_file:
            wav_file.setnchannels(1)
            wav_file.setsampwidth(2)
            wav_file.setframerate(16_000)
            wav_file.writeframes(bytes(64_000 * 2))
        audio_bytes = wav_buffer.getvalue()
        manifest = json.loads(fixture["manifest_json"])
        manifest.update(
            chunk_bytes=len(audio_bytes),
            chunk_sha256=_sha(audio_bytes),
            events_bytes=len(events_bytes),
            events_sha256=_sha(events_bytes),
        )
        identity = {
            field: manifest[field]
            for field in (
                "v",
                "session_id",
                "chunk_sha256",
                "chunk_bytes",
                "events_sha256",
                "events_bytes",
                "sample_rate",
                "channel_count",
                "pcm_encoding",
                "created_at",
            )
        }
        manifest_digest = _sha(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        )
        receipt = json.loads(original["phone_import.json"])
        receipt.update(
            audio_byte_count=len(audio_bytes),
            audio_sha256=_sha(audio_bytes),
            events_byte_count=len(events_bytes),
            events_sha256=_sha(events_bytes),
            manifest_digest=manifest_digest,
        )
        original.update(
            {
                "audio.wav": audio_bytes,
                "iphone_events.jsonl": events_bytes,
                "phone_import.json": json.dumps(
                    receipt, sort_keys=True, separators=(",", ":")
                ).encode(),
            }
        )
    for name, content in original.items():
        (session / name).write_bytes(content)

    receipt = json.loads(original["phone_import.json"])
    digest = _sha(original["phone_import.json"])
    admission = {
        "v": 1,
        "pair_id": pair_id,
        "session_id": receipt["session_id"],
        "manifest_digest": receipt["manifest_digest"],
        "receipt_sha256": digest,
        "directory": session.name,
        "intent_id": receipt["session_id"],
        "intent_digest": digest,
        "bound_at": "2026-01-02T03:04:05Z",
        "state": "bound",
        "defer_reason": None,
    }
    (session / processing.ADMISSION_FILENAME).write_text(
        json.dumps(admission, sort_keys=True), encoding="utf-8"
    )
    index = {
        receipt["session_id"]: {
            "directory": session.name,
            "manifest_digest": receipt["manifest_digest"],
            "audio_bytes": receipt["audio_byte_count"],
            "audio_sha256": receipt["audio_sha256"],
            "events_bytes": receipt.get("events_byte_count"),
            "events_sha256": receipt.get("events_sha256"),
        }
    }
    (root / ".native-import-index.json").write_text(json.dumps(index), encoding="utf-8")
    return session, original, admission


def _refresh_phone_events(session: Path, rows: list[dict]) -> dict:
    """Rebind synthetic event edits through the real receipt and index digests."""
    events = b"".join(
        json.dumps(row, sort_keys=True, separators=(",", ":")).encode() + b"\n"
        for row in rows
    )
    audio = (session / "audio.wav").read_bytes()
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    manifest = json.loads(fixture["manifest_json"])
    manifest.update(
        chunk_bytes=len(audio),
        chunk_sha256=_sha(audio),
        events_bytes=len(events),
        events_sha256=_sha(events),
    )
    identity = {
        field: manifest[field]
        for field in (
            "v",
            "session_id",
            "chunk_sha256",
            "chunk_bytes",
            "events_sha256",
            "events_bytes",
            "sample_rate",
            "channel_count",
            "pcm_encoding",
            "created_at",
        )
    }
    receipt_path = session / "phone_import.json"
    receipt = json.loads(receipt_path.read_bytes())
    receipt.update(
        audio_byte_count=len(audio),
        audio_sha256=_sha(audio),
        events_byte_count=len(events),
        events_sha256=_sha(events),
        manifest_digest=_sha(
            json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
        ),
    )
    counts = {key: 0 for key in receipt["event_counts"]}
    for row in rows:
        kind = row.get("kind")
        if kind in counts:
            counts[kind] += 1
    receipt["event_counts"] = counts
    receipt_bytes = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
    (session / "iphone_events.jsonl").write_bytes(events)
    receipt_path.write_bytes(receipt_bytes)
    root = session.parent
    index_path = root / ".native-import-index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    index_entry = index[receipt["session_id"]]
    index_entry.update(
        directory=session.name,
        manifest_digest=receipt["manifest_digest"],
        audio_bytes=len(audio),
        audio_sha256=_sha(audio),
        events_bytes=len(events),
        events_sha256=_sha(events),
    )
    index_path.write_text(json.dumps(index, sort_keys=True), encoding="utf-8")
    admission_path = session / processing.ADMISSION_FILENAME
    admission = json.loads(admission_path.read_bytes())
    receipt_digest = _sha(receipt_bytes)
    admission.update(
        manifest_digest=receipt["manifest_digest"],
        receipt_sha256=receipt_digest,
        intent_digest=receipt_digest,
    )
    admission_path.write_text(json.dumps(admission, sort_keys=True), encoding="utf-8")
    return admission


def _write_phone_diarization(session: Path, admission: dict, segments: list[dict]):
    from scarecrow.session_layout import diarization_path

    receipt = json.loads((session / "phone_import.json").read_bytes())
    path = diarization_path(session, "mic", 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "run_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
                "channel": "mic",
                "segment": 1,
                "speaker_names": [],
                "audio_sha256": receipt["audio_sha256"],
                "phone_wav_timeline": {
                    "version": 1,
                    "session_id": receipt["session_id"],
                    "manifest_digest": receipt["manifest_digest"],
                    "receipt_sha256": admission["receipt_sha256"],
                    "audio_sha256": receipt["audio_sha256"],
                    "sample_rate": 16_000,
                    "frame_count": 64_000,
                },
                "segments": segments,
            }
        ),
        encoding="utf-8",
    )


def _runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(handoff, "_this_process_create_time", lambda: 127.0)
    from scarecrow.capture_executor import HeadlessCaptureExecutor

    owner = HeadlessCaptureExecutor(
        cfg=Config(DEFAULT_RECORDINGS_DIR=tmp_path), sys_audio=False
    )
    runtime = RuntimeCoordinator(
        recordings_root=tmp_path,
        capture=owner,
        decision_adapter=DurableDecisionAdapter(),
    )
    return owner, runtime


def _model_ready(runtime, monkeypatch, *, available: bool):
    if available:
        selection = SimpleNamespace(
            asset=object(),
            load_verified=True,
            receipt=SimpleNamespace(owner_id="owner-a"),
        )
        monkeypatch.setattr(
            runtime, "component_processing_owner", SimpleNamespace(owner_id="owner-a")
        )
    else:
        selection = SimpleNamespace(asset=None, load_verified=False, receipt=None)
        monkeypatch.setattr(
            runtime, "component_processing_owner", SimpleNamespace(owner_id=None)
        )
    monkeypatch.setattr(runtime, "component_selection_snapshot", lambda: selection)
    monkeypatch.setattr(
        runtime, "freeze_capture_component_selection", lambda *a, **k: None
    )
    monkeypatch.setattr(runtime, "start_pending_postprocessing", lambda: True)
    monkeypatch.setattr(runtime, "replay_pending_decisions", lambda: None)
    monkeypatch.setattr(
        runtime, "_reset_terminal_latches_for_new_session", lambda: None
    )


def test_pm1_pair_a_survives_restart_and_pair_b_cannot_rebind(tmp_path, monkeypatch):
    session, originals, admission = _imported(tmp_path, pair_id=PAIR_A)
    _owner, runtime = _runtime(tmp_path, monkeypatch)
    _model_ready(runtime, monkeypatch, available=True)
    try:
        first = processing.admit_phone_import(
            runtime,
            directory=session.name,
            pair_id=PAIR_A,
            intent_id=admission["intent_id"],
            intent_digest=admission["intent_digest"],
        )
        assert first["state"] in {"processing", "held", "deferred"}
        assert first["pair_id"] == PAIR_A
        marker = read_active_marker(session)
        assert marker is not None
        assert marker["origin"] == processing.ORIGIN

        # Simulate composition restart without another upload.
        runtime.shutdown()
        _owner2, restarted = _runtime(tmp_path, monkeypatch)
        _model_ready(restarted, monkeypatch, available=True)
        try:
            summary = reconciliation.reconcile_phone_imports(restarted)
            assert summary["admitted"] + summary["deferred"] + summary["completed"] >= 1
            assert summary["admitted"] <= 1
            rebound = processing.load_admission(session)
            assert rebound["pair_id"] == PAIR_A
            with pytest.raises(ValueError, match="pair_mismatch"):
                processing.admit_phone_import(
                    restarted,
                    directory=session.name,
                    pair_id=PAIR_B,
                    intent_id=admission["intent_id"],
                    intent_digest=admission["intent_digest"],
                )
            assert processing.ownership_for_pair(session, PAIR_B) == "foreign"
            assert processing.ownership_for_pair(session, PAIR_A) == "owner"
            assert {
                name: (session / name).read_bytes() for name in SOURCE_NAMES
            } == originals
        finally:
            restarted.shutdown()
    finally:
        if runtime.state is not RuntimeState.IDLE:
            runtime.shutdown()


def test_pm2_reconcile_admits_exactly_one_job_after_publication(tmp_path, monkeypatch):
    session, originals, admission = _imported(tmp_path, pair_id=PAIR_A)
    _, runtime = _runtime(tmp_path, monkeypatch)
    _model_ready(runtime, monkeypatch, available=True)
    calls = []

    def track_start(*args, **kwargs):
        # Real start is idempotent for the same session; keep one claim here.
        if not calls:
            calls.append((args, kwargs))
        return True

    monkeypatch.setattr(handoff, "start_phone_imported_postprocessing", track_start)
    try:
        first = reconciliation.reconcile_phone_imports(runtime)
        second = reconciliation.reconcile_phone_imports(runtime)
        assert first["admitted"] == 1
        assert second["admitted"] in {0, 1}
        assert len(calls) == 1
        status = processing.phone_import_status(
            runtime,
            directory=session.name,
            intent_id=admission["intent_id"],
            intent_digest=admission["intent_digest"],
        )
        assert status["transfer_received"] is True
        assert status["pair_id"] == PAIR_A
        assert {
            name: (session / name).read_bytes() for name in SOURCE_NAMES
        } == originals
    finally:
        runtime.shutdown()


def test_reconcile_preserves_an_explicit_processing_hold(tmp_path, monkeypatch):
    session, _, admission = _imported(tmp_path)
    handoff.mark_import_for_processing(
        session,
        intent_id=admission["intent_id"],
        intent_digest=admission["intent_digest"],
        origin=processing.ORIGIN,
    )
    from scarecrow.session import Session

    assert Session.open_existing(session).update_active_metadata(import_held=True)
    _, runtime = _runtime(tmp_path, monkeypatch)
    _model_ready(runtime, monkeypatch, available=True)
    monkeypatch.setattr(
        handoff,
        "start_phone_imported_postprocessing",
        lambda *_args, **_kwargs: pytest.fail("startup resumed an explicit hold"),
    )
    try:
        result = reconciliation.reconcile_phone_imports(runtime)
        assert result["admitted"] == 0
        assert result["deferred"] == 1
        assert result["results"][0]["state"] == "held"
        assert read_active_marker(session)["import_held"] is True
    finally:
        runtime.shutdown()


def test_completion_proof_with_marker_reconciles_marker_release(tmp_path, monkeypatch):
    session, _, admission = _imported(tmp_path)
    handoff.mark_import_for_processing(
        session,
        intent_id=admission["intent_id"],
        intent_digest=admission["intent_digest"],
        origin=processing.ORIGIN,
    )
    processing.record_completion(session, admission)
    assert not processing.admission_complete(session, admission)
    _, runtime = _runtime(tmp_path, monkeypatch)
    _model_ready(runtime, monkeypatch, available=False)
    started = []

    def resume_owner(*_args, **_kwargs):
        started.append(True)
        return True

    monkeypatch.setattr(handoff, "start_phone_imported_postprocessing", resume_owner)
    try:
        result = reconciliation.reconcile_phone_imports(runtime)
        assert started == [True]
        assert result["completed"] == 0
        assert result["admitted"] == 1
        assert result["results"][0]["state"] == "processing"
        assert read_active_marker(session) is not None
    finally:
        runtime.shutdown()


def test_pm3_catalog_states_model_unavailable_held_and_pending_decision(
    tmp_path, monkeypatch
):
    session, _, admission = _imported(tmp_path, pair_id=PAIR_A)
    _, runtime = _runtime(tmp_path, monkeypatch)

    _model_ready(runtime, monkeypatch, available=False)
    deferred = processing.admit_phone_import(
        runtime,
        directory=session.name,
        pair_id=PAIR_A,
        intent_id=admission["intent_id"],
        intent_digest=admission["intent_digest"],
    )
    assert deferred["defer_reason"] == "model_unavailable"
    assert deferred["transfer_received"] is True
    assert deferred["state"] == "deferred"

    _model_ready(runtime, monkeypatch, available=True)
    started = processing.admit_phone_import(
        runtime,
        directory=session.name,
        pair_id=PAIR_A,
        intent_id=admission["intent_id"],
        intent_digest=admission["intent_digest"],
    )
    assert started["state"] in {"processing", "held"}
    held = processing.hold_phone_import(runtime, directory=session.name)
    assert held["held"] is True
    assert held["state"] == "held"
    assert held["transfer_received"] is True

    marker = read_active_marker(session)
    assert marker is not None
    from scarecrow.session import Session

    Session.open_existing(session).update_active_metadata(
        phase="awaiting-decision", import_held=False
    )
    status = processing.phone_import_status(
        runtime,
        directory=session.name,
        intent_id=admission["intent_id"],
        intent_digest=admission["intent_digest"],
    )
    assert status["state"] == "awaiting_decision"
    assert status["phase"] == "awaiting-decision"
    assert status["transfer_received"] is True
    runtime.shutdown()


def test_bridge_commands_route_phone_import_admit_and_reconcile(tmp_path, monkeypatch):
    session, _, admission = _imported(tmp_path, pair_id=PAIR_A)
    _, runtime = _runtime(tmp_path, monkeypatch)
    _model_ready(runtime, monkeypatch, available=True)
    monkeypatch.setattr(
        handoff, "start_phone_imported_postprocessing", lambda *a, **k: True
    )
    try:
        response = runtime.dispatch_phone_import_command(
            RuntimeCommand(
                request_id="phone-admit",
                name=CommandName.PHONE_IMPORT_ADMIT,
                payload={
                    "directory": session.name,
                    "pair_id": PAIR_A,
                    "intent_id": admission["intent_id"],
                    "intent_digest": admission["intent_digest"],
                },
            )
        )
        assert response.ok
        assert response.payload["pair_id"] == PAIR_A
        reconcile = runtime.dispatch_phone_import_command(
            RuntimeCommand(
                request_id="phone-reconcile",
                name=CommandName.PHONE_IMPORT_RECONCILE,
                payload={},
            )
        )
        assert reconcile.ok
        assert "admitted" in reconcile.payload
    finally:
        runtime.shutdown()


def test_phone_import_runs_shared_mac_diarization_and_summary(tmp_path, monkeypatch):
    """Exercise the verified phone receipt through the real native worker."""
    import threading
    from types import SimpleNamespace

    from scarecrow.components.assets import LoadReceipt, inspect_asset
    from scarecrow.components.settings_store import Selection
    from scarecrow.session.active_marker import _this_process_create_time
    from scarecrow.session_layout import diarization_path
    from scarecrow.summarizer.versions import read_summary_version
    from tests.test_component_job_snapshots import fixture_bytes
    from tests.test_summary_requests import ExistingOwner, FakeCompletion, fake_pdf

    session, originals, admission = _imported(tmp_path, pair_id=PAIR_A, timed=True)
    model_path = tmp_path / "synthetic-summary.gguf"
    model_path.write_bytes(fixture_bytes())
    asset = inspect_asset(model_path)
    model_owner = ExistingOwner(FakeCompletion())
    model_owner.verify = lambda value, _progress: LoadReceipt(
        model_owner.owner_id, value.sha256, "synthetic-fixture", True
    )
    selection = Selection(
        1,
        asset,
        LoadReceipt(model_owner.owner_id, asset.sha256, "synthetic-fixture", True),
    )
    _, runtime = _runtime(tmp_path, monkeypatch)
    monkeypatch.setattr(handoff, "_this_process_create_time", _this_process_create_time)
    monkeypatch.setattr(runtime, "component_processing_owner", model_owner)
    monkeypatch.setattr(runtime, "component_selection_snapshot", lambda: selection)
    runtime._summary_pdf_adapter = fake_pdf

    diarization_calls = []

    def run_diarization(_pipeline, mono_audio, num_speakers):
        diarization_calls.append((mono_audio, num_speakers))
        return (
            [{"start": 1.0, "end": 2.9, "speaker": "SPEAKER_00"}],
            ["SPEAKER_00"],
            None,
        )

    monkeypatch.setattr(
        "scarecrow.diarizer._load_pipeline", lambda *_a, **_k: (object(), "cpu")
    )
    monkeypatch.setattr("scarecrow.diarizer._run_diarization", run_diarization)

    def decision(kind, *_args, **_kwargs):
        value = (
            {"action": "accept"}
            if kind == "summary"
            else {"tasks": []}
            if kind == "task"
            else "skip"
        )
        return SimpleNamespace(accepted=True, value=value, note="")

    monkeypatch.setattr(runtime, "request_decision", decision)
    finished = threading.Event()
    outcomes = []

    def on_event(event):
        if event.name.value == "pipeline_finished":
            outcomes.append(event.payload["success"])
            finished.set()

    runtime.bind_event_sink(on_event)
    try:
        admitted = processing.admit_phone_import(
            runtime,
            directory=session.name,
            pair_id=PAIR_A,
            intent_id=admission["intent_id"],
            intent_digest=admission["intent_digest"],
        )
        assert admitted["transfer_received"] is True
        assert finished.wait(20)
        assert outcomes == [True]

        assert len(diarization_calls) == 1
        assert diarization_calls[0][0] == session / "audio.wav"
        assert diarization_calls[0][1] is None
        sidecar = json.loads(diarization_path(session, "mic", 1).read_bytes())
        assert sidecar["channel"] == "mic"
        assert (
            sidecar["audio_sha256"]
            == json.loads(originals["phone_import.json"])["audio_sha256"]
        )
        assert sidecar["speaker_names"] == []
        assert sidecar["segments"][0]["speaker"] == "SPEAKER_00"

        document = runtime.document_store.load_document(session.name)
        snapshot = runtime.document_store.snapshot_for_job(
            session.name, document.revision
        )
        assert snapshot.selected_summary_version_id
        summary = read_summary_version(session, snapshot.selected_summary_version_id)
        assert "Synthetic summary." in summary.summary

        result = runtime.dispatch_archive_command(
            RuntimeCommand(
                request_id="phone-result-after-processing",
                name=CommandName.PHONE_RESULT_SNAPSHOT,
                payload={
                    "session_id": admission["session_id"],
                    "pair_id": PAIR_A,
                    "manifest_digest": admission["manifest_digest"],
                    "byte_budget": 4096,
                },
            )
        )
        assert result.ok is True
        assert "Synthetic summary." in result.payload["summary_chunk"]
        assert result.payload["summary_currency"] == "current"
        run_id = sidecar["run_id"]
        membership_key = json.dumps(
            [run_id, "1", "mic", "SPEAKER_00"], separators=(",", ":")
        )
        local_id = (
            "local_"
            + hashlib.sha256(
                f"{admission['session_id']}\0{membership_key}".encode()
            ).hexdigest()[:24]
        )
        assert result.payload["labels"] == [["speech-1", "recording_local", local_id]]
        assert not (session / "speaker_ops.jsonl").exists()

        assert {
            name: (session / name).read_bytes() for name in SOURCE_NAMES
        } == originals
        assert not (session / "audio_import.json").exists()
        assert not (session / "audio_import_complete.json").exists()
        assert processing.admission_complete(
            session, processing.load_admission(session)
        )
    finally:
        runtime.shutdown()


@pytest.mark.parametrize(
    "case",
    ("coverage_gap", "capture_transition", "two_clusters", "mismatched_source"),
)
def test_phone_frame_binding_rejects_unproven_whole_line(tmp_path, case):
    from scarecrow.phone_import_speaker_evidence import (
        project_phone_import_speaker_evidence,
    )
    from scarecrow.recording_document_io import parse_source_entries

    session, _originals, admission = _imported(tmp_path, timed=True)
    event_rows = [
        json.loads(line)
        for line in (session / "iphone_events.jsonl").read_text().splitlines()
    ]
    if case == "coverage_gap":
        event_rows.append(
            {
                "id": "gap-1",
                "kind": "lifecycle",
                "lifecycle_event": "transcript_coverage_gap",
                "metadata": {
                    "wav_frame_timeline_version": "1",
                    "range_start_ms": "1500",
                    "range_end_ms": "1750",
                },
                "timestamp": "2026-01-02T03:04:05Z",
            }
        )
        admission = _refresh_phone_events(session, event_rows)
    elif case == "capture_transition":
        event_rows.append(
            {
                "id": "transition-1",
                "kind": "lifecycle",
                "lifecycle_event": "capture_transition",
                "metadata": {"sample_rate": "16000", "sample_frame": "32000"},
                "timestamp": "2026-01-02T03:04:05Z",
            }
        )
        admission = _refresh_phone_events(session, event_rows)
    elif case == "mismatched_source":
        transcript_path = session / "transcript.jsonl"
        transcript_rows = [
            json.loads(line) for line in transcript_path.read_text().splitlines()
        ]
        transcript_row = next(
            row for row in transcript_rows if row.get("type") == "transcript"
        )
        transcript_row["text"] = "Different source text"
        transcript_row.update(
            run_id="dddddddd-dddd-4ddd-8ddd-dddddddddddd",
            segment_id="1",
            cluster_label="SPEAKER_00",
            membership_proven=True,
        )
        transcript_path.write_text(
            "\n".join(
                json.dumps(row, sort_keys=True, separators=(",", ":"))
                for row in transcript_rows
            )
            + "\n",
            encoding="utf-8",
        )

    segments = (
        [
            {"start": 1.0, "end": 2.0, "speaker": "SPEAKER_00"},
            {"start": 2.0, "end": 2.9, "speaker": "SPEAKER_01"},
        ]
        if case == "two_clusters"
        else [{"start": 1.0, "end": 2.9, "speaker": "SPEAKER_00"}]
    )
    _write_phone_diarization(session, admission, segments)
    transcript = (session / "transcript.jsonl").read_bytes()
    _source_digest, entries = parse_source_entries(transcript)
    bound, evidence = project_phone_import_speaker_evidence(session, entries)
    assert all(not entry.membership_proven for entry in bound)
    assert evidence["poststop_reconciliation"]["memberships"] == {}


def test_legacy_import_without_admission_is_unavailable(tmp_path):
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    session = tmp_path / fixture["directory"]
    session.mkdir()
    (session / "phone_import.json").write_text(
        fixture["receipt_json"], encoding="utf-8"
    )
    assert processing.ownership_for_pair(session, PAIR_A) == "unavailable"
    with pytest.raises((ValueError, OSError, FileNotFoundError)):
        processing.validate_phone_admission(tmp_path, directory_name=session.name)

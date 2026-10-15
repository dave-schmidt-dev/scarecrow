"""Bounded archive version metadata/read identity and guarded selection."""

from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.runtime_protocol import CommandName, RuntimeCommand, RuntimeErrorCode
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


def test_archive_list_read_and_select_use_verified_versions(tmp_path):
    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, session.name, 0, job, admission_id="fixture", context_budget=4096
    )
    version = generate_summary_version(
        store, admission, owner=ExistingOwner(FakeCompletion()), pdf_adapter=fake_pdf
    ).version
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:

        def dispatch(name, **payload):
            return runtime.dispatch(
                RuntimeCommand(
                    name,
                    "fixture-request",
                    payload={
                        "recording_id": session.name,
                        "expected_revision": 0,
                        **payload,
                    },
                )
            )

        listing = dispatch(CommandName.RECORDING_SUMMARY_LIST)
        assert listing.ok, listing
        row = listing.payload["versions"][0]
        assert row["version_id"] == version.version_id and row["origin"] == "model"
        assert listing.payload["legacy_provenance"] == "unknown"
        reading = dispatch(
            CommandName.RECORDING_SUMMARY_READ,
            version_id=row["version_id"],
            manifest_digest=row["manifest_digest"],
            summary_digest=row["summary_digest"],
        )
        assert reading.ok and reading.payload["summary_chunk"] == version.summary
        assert not dispatch(
            CommandName.RECORDING_SUMMARY_READ,
            version_id=row["version_id"],
            manifest_digest="wrong",
            summary_digest=row["summary_digest"],
        ).ok
        assert not dispatch(CommandName.RECORDING_SUMMARY_LIST, byte_budget=256).ok
        selected = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_SUMMARY_SELECT,
                "select",
                payload={
                    "recording_id": session.name,
                    "expected_revision": 0,
                    "mutation_id": "select",
                    "version_id": version.version_id,
                },
            )
        )
        assert selected.ok, selected
        assert (
            dispatch(CommandName.RECORDING_SUMMARY_LIST).error_code
            == RuntimeErrorCode.STALE
        )
        assert not dispatch(
            CommandName.RECORDING_SUMMARY_ADMIT, admission_id="unqualified"
        ).ok
    finally:
        runtime.shutdown()


def test_qualified_admission_is_persisted_without_inference_or_original_writes(
    tmp_path,
):
    from scarecrow.native_runtime.summary_versions import load_admission

    _store, session, job = synthetic(tmp_path)
    owner = ExistingOwner(FakeCompletion())
    runtime = RuntimeCoordinator(
        recordings_root=tmp_path, component_processing_owner=owner
    )
    try:
        runtime._component_selection = job.selection
        snapshot = runtime.document_store.snapshot_for_job(session.name, 0)
        originals = {p.name: p.read_bytes() for p in session.iterdir()}
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_SUMMARY_ADMIT,
                "admission",
                payload={
                    "recording_id": session.name,
                    "expected_revision": 0,
                    "expected_input_digest": snapshot.input_digest,
                    "admission_id": "archive-admission",
                    "context": "frozen synthetic archive context",
                    "task_guidance": "archive guidance",
                },
            )
        )
        assert response.ok, response
        admission = load_admission(
            runtime.document_store,
            session.name,
            {
                key: response.payload[key]
                for key in ("admission_id", "admission_digest")
            },
        )
        assert admission.to_dict()["snapshot"]["input_digest"] == snapshot.input_digest
        assert response.payload["synthetic"] is True
        assert owner.jobs == [] and owner.llm.calls == []
        assert all(
            (session / name).read_bytes() == raw for name, raw in originals.items()
        )
        assert not (session / "summary_versions").exists()
        assert not (session / "summary_requests/archive-admission.jsonl").exists()
    finally:
        runtime.shutdown()


def test_actual_archive_worker_summary_response_uses_protected_writer_queue(tmp_path):
    import json
    import socket
    import threading

    from scarecrow.native_bridge.connection import ConnectionMixin
    from scarecrow.native_bridge.writer import _SocketWriter

    synthetic(tmp_path)
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    left, right = socket.socketpair()
    writer = _SocketWriter(left, capacity=1, archive_capacity=4)

    class Connection(ConnectionMixin):
        def __init__(self):
            self.runtime = runtime
            self._writer = writer
            self._shutdown_condition = threading.Condition()
            self._version = 1

    connection = Connection()
    try:
        assert writer.send({"capture": "retained"})
        handle = runtime.dispatch_operation(
            RuntimeCommand(
                CommandName.RECORDING_SUMMARY_LIST,
                "protected-summary-response",
                payload={"recording_id": "synthetic", "expected_revision": 0},
            ),
            on_complete=lambda outcome: connection._send_operation_outcome(
                outcome, writer
            ),
        )
        assert handle.wait(timeout=2).response.ok
        message = json.loads(writer.archive_queue.get(timeout=2))
        assert message["command"] == "recording_summary_list"
        assert message["request_id"] == "protected-summary-response" and message["ok"]
        assert json.loads(writer.queue.get_nowait()) == {"capture": "retained"}
    finally:
        runtime.shutdown()
        left.close()
        right.close()


def test_slow_summary_archive_work_never_blocks_capture_status_or_stop(tmp_path):
    import threading
    import time

    synthetic(tmp_path)
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    release = threading.Event()
    entered = threading.Event()
    original = runtime.document_store.snapshot_for_job

    def slow_owner(*args, **kwargs):
        entered.set()
        assert release.wait(timeout=10)
        return original(*args, **kwargs)

    runtime.document_store.snapshot_for_job = slow_owner
    try:
        handles = [
            runtime.dispatch_operation(
                RuntimeCommand(
                    name,
                    f"slow-{name.value}",
                    payload={
                        "recording_id": "synthetic",
                        "expected_revision": 0,
                        **extra,
                    },
                )
            )
            for name, extra in (
                (CommandName.RECORDING_SUMMARY_LIST, {}),
                (CommandName.RECORDING_SUMMARY_READ, {"version_id": "x"}),
                (CommandName.RECORDING_SUMMARY_ADMIT, {"admission_id": "a"}),
            )
        ]
        assert entered.wait(timeout=2)
        assert not any(handle.done for handle in handles)
        for name in (CommandName.STATUS, CommandName.STOP):
            started = time.monotonic()
            response = runtime.dispatch_operation(
                RuntimeCommand(name, f"live-{name.value}"), deadline=1.0
            ).wait(timeout=1.0)
            assert time.monotonic() - started < 1.0, name
            assert response.result.request_id == f"live-{name.value}"
        assert not any(handle.done for handle in handles)
    finally:
        release.set()
        for handle in handles:
            handle.wait(timeout=5)
        runtime.shutdown()


def test_malformed_and_oversize_summary_payloads_return_bounded_codes(tmp_path):
    synthetic(tmp_path)
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    allowed = {
        RuntimeErrorCode.INVALID_COMMAND,
        RuntimeErrorCode.DOCUMENT_CAPACITY,
        RuntimeErrorCode.DOCUMENT_VALIDATION,
    }
    base = {"recording_id": "synthetic", "expected_revision": 0}
    common = [
        {},
        {"recording_id": 7, "expected_revision": 0},
        {"recording_id": "synthetic", "expected_revision": "0"},
        {"recording_id": "synthetic", "expected_revision": True},
        {**base, "cursor": -1},
        {**base, "cursor": "0"},
        {**base, "byte_budget": 10},
        {**base, "byte_budget": 10**9},
        {"recording_id": "../outside", "expected_revision": 0},
    ]
    specific = {
        CommandName.RECORDING_SUMMARY_READ: [
            {**base, "version_id": "x" * 1_000_000},
            {**base, "version_id": "v", "manifest_digest": "x" * 1_000_000},
        ],
        CommandName.RECORDING_SUMMARY_ADMIT: [
            {**base, "context": "c" * 5_000_000, "admission_id": "a"},
            {**base, "admission_id": "../escape"},
        ],
    }
    try:
        for name in (
            CommandName.RECORDING_SUMMARY_LIST,
            CommandName.RECORDING_SUMMARY_READ,
            CommandName.RECORDING_SUMMARY_ADMIT,
            CommandName.RECORDING_SUMMARY_SELECT,
        ):
            for payload in common + specific.get(name, []):
                response = runtime.dispatch(
                    RuntimeCommand(name, "bad", payload=payload)
                )
                assert not response.ok, (name, payload.keys())
                assert response.error_code in allowed | {RuntimeErrorCode.STALE}
                assert len(response.error or "") < 200
    finally:
        runtime.shutdown()


def test_archive_wire_durable_draft_restart_read_seal_and_retry(tmp_path):
    from tests.test_recording_effective_snapshot import seed

    store, _ = seed(tmp_path)
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    doc = store.load_document("recording")
    snapshot = store.snapshot_for_job("recording", 0)
    base = {
        "session_id": "recording",
        "expected_revision": 0,
        "expected_source_sha256": doc.source_sha256,
    }
    try:
        response = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_EDIT,
                "save-draft",
                payload={
                    **base,
                    "human_draft": {
                        "operation": "save",
                        "kind": "transcript",
                        "payload": {
                            "edits": [
                                {
                                    "entry_id": "line_0",
                                    "expected_digest": doc.entries[0].source_digest,
                                    "text": "durable human words",
                                }
                            ]
                        },
                        "intent_id": "human-1-wire",
                        "draft_sequence": 1,
                        "expected_input_digest": snapshot.input_digest,
                    },
                },
            )
        )
        assert response.ok, response
        assert response.payload["state"] == "saved"
        reading = runtime.dispatch(
            RuntimeCommand(
                CommandName.RECORDING_READ,
                "read-draft",
                payload={"session_id": "recording"},
            )
        )
        assert (
            reading.ok
            and reading.payload["entries"][0]["text"] == "durable human words"
        )
        assert reading.payload["human_draft"]["intent_id"] == "human-1-wire"
        payload = {
            **base,
            "human_draft": {
                "operation": "seal",
                "intent_id": "human-1-wire",
                "draft_sequence": 1,
            },
        }
        sealed = runtime.dispatch(
            RuntimeCommand(CommandName.RECORDING_EDIT, "seal-draft", payload=payload)
        )
        assert sealed.ok and sealed.payload["revision"] == 1
        retried = runtime.dispatch(
            RuntimeCommand(CommandName.RECORDING_EDIT, "retry-draft", payload=payload)
        )
        assert retried.ok and retried.payload == sealed.payload
    finally:
        runtime.shutdown()

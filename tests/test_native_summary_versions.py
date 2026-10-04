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

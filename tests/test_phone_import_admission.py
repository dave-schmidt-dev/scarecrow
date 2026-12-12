"""Command-bound phone-import hold and recovery regression tests."""

import threading

from scarecrow.capture_executor import imported_postprocessing as handoff
from scarecrow.runtime_protocol import CommandName, RuntimeCommand, RuntimeErrorCode
from scarecrow.session import Session, read_active_marker
from scarecrow.session import phone_import_processing as processing
from scarecrow.session import phone_import_reconciliation as reconciliation
from tests.test_phone_import_processing import (
    PAIR_A,
    _imported,
    _model_ready,
    _runtime,
)


def _command(runtime, name, directory, admission, **extra):
    payload = {
        "directory": directory,
        "pair_id": PAIR_A,
        "intent_id": admission["intent_id"],
        "intent_digest": admission["intent_digest"],
        **extra,
    }
    return runtime.dispatch_phone_import_command(
        RuntimeCommand(
            request_id=f"{name.value}-{extra.get('resume', 'absent')}",
            name=name,
            payload=payload,
        )
    )


def test_only_explicit_resume_releases_a_phone_import_hold(tmp_path, monkeypatch):
    session, _, admission = _imported(tmp_path, pair_id=PAIR_A)
    _, runtime = _runtime(tmp_path, monkeypatch)
    handoff.mark_import_for_processing(
        session,
        intent_id=admission["intent_id"],
        intent_digest=admission["intent_digest"],
        origin=processing.ORIGIN,
    )
    assert Session.open_existing(session).update_active_metadata(import_held=True)
    _model_ready(runtime, monkeypatch, available=True)
    starts = []
    monkeypatch.setattr(
        runtime,
        "start_pending_postprocessing",
        lambda: starts.append(1) or True,
    )

    try:
        for flag in ({}, {"resume": False}, {"resume": True}):
            response = _command(
                runtime,
                CommandName.PHONE_IMPORT_ADMIT,
                session.name,
                admission,
                **flag,
            )
            assert response.ok
            assert response.payload["held"] is True
            assert read_active_marker(session)["import_held"] is True
            assert starts == []

        invalid = _command(
            runtime,
            CommandName.PHONE_IMPORT_ADMIT,
            session.name,
            admission,
            resume="true",
        )
        assert not invalid.ok
        assert read_active_marker(session)["import_held"] is True

        resumed = _command(
            runtime,
            CommandName.PHONE_IMPORT_RESUME,
            session.name,
            admission,
            resume=False,
        )
        assert resumed.ok
        assert resumed.payload["held"] is False
        assert read_active_marker(session)["import_held"] is False
        assert len(starts) == 1
    finally:
        runtime.shutdown()


def test_admission_rechecks_a_hold_arriving_before_the_processor_lock(
    tmp_path, monkeypatch
):
    session, _, admission = _imported(tmp_path, pair_id=PAIR_A)
    _, runtime = _runtime(tmp_path, monkeypatch)
    _model_ready(runtime, monkeypatch, available=True)
    select = runtime.component_selection_snapshot
    selections = []
    starts = []

    def select_after_hold_race():
        selections.append(None)
        if len(selections) == 2:
            assert Session.open_existing(session).update_active_metadata(
                import_held=True
            )
        return select()

    monkeypatch.setattr(runtime, "component_selection_snapshot", select_after_hold_race)
    monkeypatch.setattr(
        runtime,
        "start_pending_postprocessing",
        lambda: starts.append(1) or True,
    )
    try:
        response = _command(
            runtime,
            CommandName.PHONE_IMPORT_ADMIT,
            session.name,
            admission,
            resume=True,
        )
        assert response.ok
        assert response.payload["held"] is True
        assert read_active_marker(session)["import_held"] is True
        assert starts == []
    finally:
        runtime.shutdown()


def test_reconcile_returns_busy_on_index_change_and_reuses_running_processor(
    tmp_path, monkeypatch
):
    session, _, _ = _imported(tmp_path, pair_id=PAIR_A)
    _, runtime = _runtime(tmp_path, monkeypatch)
    _model_ready(runtime, monkeypatch, available=True)
    starts = []
    monkeypatch.setattr(
        runtime, "start_pending_postprocessing", lambda: starts.append(1) or True
    )
    admit = reconciliation.admit_phone_import

    def change_index_after_admission(*args, **kwargs):
        result = admit(*args, **kwargs)
        assert result["state"] == "processing"
        # A new index generation arrived after the processor claimed this row.
        index = tmp_path / ".native-import-index.json"
        index.write_bytes(index.read_bytes() + b" ")
        return result

    monkeypatch.setattr(
        reconciliation, "admit_phone_import", change_index_after_admission
    )
    try:
        command = RuntimeCommand(
            name=CommandName.PHONE_IMPORT_RECONCILE, request_id="scan-1", payload={}
        )
        response = runtime.dispatch_operation(command).wait(timeout=5).response
        assert response.request_id == "scan-1"
        assert response.command == command.name.value
        assert not response.ok
        assert response.error_code is RuntimeErrorCode.BUSY
        assert response.error == "phone_import_busy"
        assert not response.payload
        assert starts == [1]
        assert read_active_marker(session) is not None
        assert not runtime.document_store._import_cache.proofs

        # Model the already-running worker when the Mac retries the scan.
        with monkeypatch.context() as retry:
            retry.setattr(reconciliation, "admit_phone_import", admit)
            retry.setattr(
                runtime.capture, "_pipeline_thread", threading.current_thread()
            )
            again = runtime.dispatch(
                RuntimeCommand(name=command.name, request_id="scan-2", payload={})
            )
            assert again.ok and again.payload["results"][0]["state"] == "processing"
            assert starts == [1]
    finally:
        runtime.shutdown()


def test_completion_recovery_uses_the_locked_phone_start(tmp_path, monkeypatch):
    session, _, admission = _imported(tmp_path, pair_id=PAIR_A)
    _, runtime = _runtime(tmp_path, monkeypatch)
    _model_ready(runtime, monkeypatch, available=False)
    handoff.mark_import_for_processing(
        session,
        intent_id=admission["intent_id"],
        intent_digest=admission["intent_digest"],
        origin=processing.ORIGIN,
    )
    processing.record_completion(session, admission)
    starts = []
    monkeypatch.setattr(
        runtime,
        "start_pending_postprocessing",
        lambda: starts.append(1) or True,
    )
    try:
        result = reconciliation.reconcile_phone_imports(runtime)
        assert result["admitted"] == 1
        assert result["results"][0]["state"] == "processing"
        assert result["results"][0]["completed"] is False
        assert read_active_marker(session) is not None
        assert starts == [1]
    finally:
        runtime.shutdown()


def test_failed_start_stays_held_until_resume_and_resets_stop_latch(
    tmp_path, monkeypatch
):
    session, _, admission = _imported(tmp_path, pair_id=PAIR_A)
    _, runtime = _runtime(tmp_path, monkeypatch)
    reset_latches = runtime._reset_terminal_latches_for_new_session
    _model_ready(runtime, monkeypatch, available=True)
    monkeypatch.setattr(
        runtime, "_reset_terminal_latches_for_new_session", reset_latches
    )
    starts = []

    def start_processing():
        starts.append(1)
        if len(starts) == 1:
            raise RuntimeError("synthetic failed start")
        return True

    monkeypatch.setattr(runtime, "start_pending_postprocessing", start_processing)
    try:
        failed = _command(
            runtime,
            CommandName.PHONE_IMPORT_ADMIT,
            session.name,
            admission,
        )
        assert not failed.ok
        assert read_active_marker(session)["import_held"] is True

        automatic_retry = _command(
            runtime,
            CommandName.PHONE_IMPORT_ADMIT,
            session.name,
            admission,
            resume=True,
        )
        assert automatic_retry.ok
        assert automatic_retry.payload["held"] is True
        assert read_active_marker(session)["import_held"] is True
        assert len(starts) == 1

        runtime.capture._terminal_action = "stop"
        runtime.capture._terminal_result = "stopped"
        runtime.capture._terminal_done = True
        resumed = _command(
            runtime,
            CommandName.PHONE_IMPORT_RESUME,
            session.name,
            admission,
        )
        assert resumed.ok
        assert resumed.payload["held"] is False
        assert read_active_marker(session)["import_held"] is False
        assert len(starts) == 2
        assert runtime.capture._terminal_action is None
        assert runtime.capture._terminal_result is None
        assert runtime.capture._terminal_done is False
    finally:
        runtime.shutdown()

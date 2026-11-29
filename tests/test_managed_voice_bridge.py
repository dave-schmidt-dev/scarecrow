"""Wire adapter tests use synthetic owner stubs and no recording data."""

import threading
from types import SimpleNamespace

import pytest

from scarecrow.native_runtime.managed_voice import (
    _active_recording,
    manage_managed_voice,
)


class _Evidence:
    def recordings(self, cursor=None):
        return {"schema": "managed_recordings_v1", "cursor": cursor}

    def person_evidence(self, person_id):
        return {"schema": "managed_person_evidence_v1", "person_id": person_id}


class _Lifecycle:
    def references(self, person_id):
        return {"schema": "managed_references_v1", "person_id": person_id}

    def deleted_people(self):
        return []


class _Runtime:
    def __init__(self):
        self._voice_clip_owners_lock = threading.RLock()
        self.document_store = object()
        self._evidence = _Evidence()
        self._lifecycle = _Lifecycle()

    def _get_reference_lifecycle(self):
        return self._lifecycle

    def _get_managed_voice_evidence(self):
        return self._evidence


def test_paginated_recordings_routes_cursor_to_shared_evidence_owner():
    assert manage_managed_voice(
        _Runtime(), {"action": "managed_recordings", "cursor": "opaque"}
    ) == {"schema": "managed_recordings_v1", "cursor": "opaque"}


def test_cursor_can_be_omitted_on_first_page():
    assert manage_managed_voice(_Runtime(), {"action": "managed_recordings"}) == {
        "schema": "managed_recordings_v1",
        "cursor": None,
    }


def test_person_evidence_requires_only_the_saved_person_id():
    assert manage_managed_voice(
        _Runtime(), {"action": "managed_person_evidence", "person_id": "p1"}
    ) == {"schema": "managed_person_evidence_v1", "person_id": "p1"}
    with pytest.raises(ValueError, match="exactly"):
        manage_managed_voice(
            _Runtime(),
            {
                "action": "managed_person_evidence",
                "person_id": "p1",
                "recording_id": "r1",
            },
        )


def test_deleted_people_preserves_swift_collection_key():
    assert manage_managed_voice(_Runtime(), {"action": "managed_deleted_people"}) == {
        "schema": "managed_deleted_people_v1",
        "deleted_people": [],
    }


def test_managed_actions_reject_extra_fields_before_owner_call():
    with pytest.raises(ValueError, match="exactly"):
        manage_managed_voice(
            _Runtime(),
            {"action": "managed_references", "person_id": "p1", "path": "/tmp/x"},
        )


def test_managed_action_rejects_untyped_cursor():
    with pytest.raises(ValueError, match="cursor"):
        manage_managed_voice(_Runtime(), {"action": "managed_recordings", "cursor": 17})


def test_runtime_routes_through_real_empty_local_owners(tmp_path):
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.runtime_protocol import CommandName

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    command = type(
        "Command",
        (),
        {
            "payload": {"action": "managed_recordings"},
            "name": CommandName.RECORDING_VOICE_REFERENCE,
        },
    )()
    try:
        result = runtime._vi_reference(command)
        assert result["schema"] == "managed_recordings_v1"
        assert result["recordings"] == []
        assert result["next_cursor"] is None
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("state", ["stopped", "discarded"])
def test_finalized_capture_with_retained_session_is_not_active(tmp_path, state):
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.runtime_protocol import RuntimeState

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        with runtime._lock:
            runtime._state = RuntimeState(state)
            runtime._active_payload = {"stale": "historical"}
        runtime.capture = SimpleNamespace(
            _lock=threading.RLock(),
            _recording=False,
            _post_processing_pending=False,
            _session=object(),  # retained for status/recovery
            _pipeline_thread=None,
        )
        assert not _active_recording(runtime, "recording-1")
    finally:
        runtime.shutdown()


def test_pending_start_lifecycle_lease_is_active_even_while_idle(tmp_path):
    import threading

    from scarecrow.capture_lifecycle import OperationKind
    from scarecrow.native_runtime import RuntimeCoordinator

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    entered, release = threading.Event(), threading.Event()
    try:
        runtime.lifecycle.dispatch_operation(
            OperationKind.START,
            lambda _token: (entered.set(), release.wait(2)),
        )
        assert entered.wait(1)
        assert _active_recording(runtime, "recording-1")
    finally:
        release.set()
        runtime.shutdown()

"""Strict runtime wire adapter for local managed voice references."""

from __future__ import annotations

from scarecrow.voice_reference_store import ReferenceError

_FIELDS = {
    "managed_recordings": set(),
    "managed_passages": {"recording_id"},
    "managed_bind_passage": {
        "recording_id",
        "entry_id",
        "person_id",
        "expected_revision",
        "confirmed",
    },
    "managed_references": {"person_id"},
    "managed_person_evidence": {"person_id"},
    "managed_deleted_people": set(),
    "managed_change_preview": {"person_id", "operation", "reference_id"},
    "managed_change_apply": {
        "person_id",
        "operation",
        "preview_digest",
        "confirmed",
        "reference_id",
    },
    "managed_enrollment_preview": {"person_id", "enrollment", "holdouts"},
    "managed_enrollment_apply": {
        "person_id",
        "enrollment",
        "holdouts",
        "preview_digest",
        "confirmed",
    },
}
_OPTIONAL_FIELDS = {
    "managed_recordings": {"cursor"},
    "managed_passages": {"cursor"},
    "managed_change_preview": {"reference_id"},
    "managed_change_apply": {"reference_id"},
}


def _text(payload: dict, key: str, *, optional: bool = False):
    value = payload.get(key)
    if optional and value is None:
        return None
    if not isinstance(value, str) or not 0 < len(value.encode("utf-8")) <= 256:
        raise ReferenceError(f"{key} must be bounded non-empty text")
    return value


def _binding(value, key):
    if not isinstance(value, dict) or set(value) != {"recording_id", "entry_id"}:
        raise ReferenceError(f"{key} must contain recording_id and entry_id")
    return {
        "recording_id": _text(value, "recording_id"),
        "entry_id": _text(value, "entry_id"),
    }


def _active_recording(runtime, _recording_id: str) -> bool:
    """Fail closed unless the coordinator and capture owner are unequivocally idle."""
    try:
        # This is the same admission gate used by audio import. It covers
        # coordinator recording/processing states and pending archive starts.
        runtime._import_capture_admitted()
        # A start has an idle coordinator state until the capture call returns,
        # so inspect the lifecycle lease as well. Other active leases also make
        # ownership uncertain and therefore refuse enrollment.
        if runtime.lifecycle.active is not None:
            return True
        capture = runtime.capture
        if capture is None:
            return True
        lock = getattr(capture, "_lock", None)
        if lock is None:
            return True
        with lock:
            if bool(capture._recording) or bool(capture._post_processing_pending):
                return True
            pipeline = getattr(capture, "_pipeline_thread", None)
            if pipeline is not None and pipeline.is_alive():
                return True
        # CaptureExecutor retains its last finalized ``session`` for status and
        # recovery. Session existence alone does not mean capture is active.
        return False
    except Exception:
        return True


def _enrollment_owner(runtime):
    with runtime._voice_clip_owners_lock:
        owner = getattr(runtime, "_managed_voice_enrollment", None)
        if owner is None:
            from scarecrow.managed_voice_enrollment import ManagedVoiceEnrollment

            owner = ManagedVoiceEnrollment(
                runtime.document_store,
                evidence=runtime._get_managed_voice_evidence(),
                lifecycle=runtime._get_reference_lifecycle(),
                active_recording=lambda recording_id: _active_recording(
                    runtime, recording_id
                ),
            )
            runtime._managed_voice_enrollment = owner
        return owner


def manage_managed_voice(runtime, payload: dict) -> dict:
    """Validate one allowlisted action and call the canonical local owner."""
    action = payload.get("action")
    if not isinstance(action, str) or action not in _FIELDS:
        raise ReferenceError("unknown managed voice action")
    required = {"action"} | _FIELDS[action]
    allowed = required | _OPTIONAL_FIELDS.get(action, set())
    if not required <= set(payload) or not set(payload) <= allowed:
        expected = sorted(required)
        raise ReferenceError(f"{action} requires exactly {sorted(expected)}")
    lifecycle = runtime._get_reference_lifecycle()
    evidence = runtime._get_managed_voice_evidence()

    if action == "managed_recordings":
        return evidence.recordings(_text(payload, "cursor", optional=True))
    if action == "managed_passages":
        return evidence.passages(
            _text(payload, "recording_id"), _text(payload, "cursor", optional=True)
        )
    if action == "managed_bind_passage":
        revision, confirmed = payload["expected_revision"], payload["confirmed"]
        if type(revision) is not int or revision < 0 or type(confirmed) is not bool:
            raise ReferenceError("invalid passage binding confirmation")
        recording_id = _text(payload, "recording_id")
        result = evidence.bind_passage(
            recording_id,
            _text(payload, "entry_id"),
            _text(payload, "person_id"),
            revision,
            confirmed,
        )
        enrollment_owner = getattr(runtime, "_managed_voice_enrollment", None)
        if result.get("bound") and enrollment_owner is not None:
            enrollment_owner.invalidate(recording_ids=[recording_id])
        return result
    if action == "managed_references":
        return lifecycle.references(_text(payload, "person_id"))
    if action == "managed_person_evidence":
        return evidence.person_evidence(_text(payload, "person_id"))
    if action == "managed_deleted_people":
        return {
            "schema": "managed_deleted_people_v1",
            "deleted_people": lifecycle.deleted_people(),
        }
    if action == "managed_change_preview":
        return lifecycle.preview(
            _text(payload, "person_id"),
            _text(payload, "operation"),
            _text(payload, "reference_id", optional=True),
        )
    if action == "managed_change_apply":
        if type(payload["confirmed"]) is not bool:
            raise ReferenceError("confirmed must be a boolean")
        person_id = _text(payload, "person_id")
        result = lifecycle.apply(
            person_id,
            _text(payload, "operation"),
            _text(payload, "preview_digest"),
            payload["confirmed"],
            _text(payload, "reference_id", optional=True),
        )
        enrollment_owner = getattr(runtime, "_managed_voice_enrollment", None)
        if result.get("applied") and enrollment_owner is not None:
            enrollment_owner.invalidate(person_id=person_id)
        return result

    person_id = _text(payload, "person_id")
    enrollment = _binding(payload["enrollment"], "enrollment")
    holdouts = payload["holdouts"]
    if not isinstance(holdouts, list) or len(holdouts) > 16:
        raise ReferenceError("holdouts must be a bounded list")
    holdouts = [_binding(item, "holdout") for item in holdouts]
    owner = _enrollment_owner(runtime)
    if action == "managed_enrollment_preview":
        return owner.preview(person_id, enrollment, holdouts)
    if type(payload["confirmed"]) is not bool:
        raise ReferenceError("confirmed must be a boolean")
    return owner.apply(
        person_id,
        enrollment,
        holdouts,
        _text(payload, "preview_digest"),
        payload["confirmed"],
    )

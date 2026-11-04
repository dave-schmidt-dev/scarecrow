"""Archive-lane command handler for connected earlier recordings."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from scarecrow.diarizer.speakers_note import speakers_note_homes
from scarecrow.prior_context import commands as prior_context_commands
from scarecrow.prior_context import library
from scarecrow.prior_context.commands import PriorContextCommandError as _CommandError
from scarecrow.prior_context.identity import recording_key
from scarecrow.prior_context.series_registry import SeriesStoreError
from scarecrow.prior_context.signature import (
    compute as compute_signature,
)
from scarecrow.prior_context.signature import (
    from_snapshot,
    read_cached,
)
from scarecrow.prior_context.store import (
    CONFIRMED,
    DENIED,
    REMOVED,
    Link,
    PriorContextStoreError,
    read_links,
    record_decision,
    undo_inherited_remove,
)
from scarecrow.prior_context.title import read_events, recording_date, recording_title
from scarecrow.recording_document import (
    MAX_FRAME_BYTES,
    DocumentCapacityError,
    DocumentConflictError,
    DocumentNotFoundError,
    DocumentReadOnlyError,
    DocumentValidationError,
)
from scarecrow.runtime_protocol import (
    CommandName,
    RuntimeErrorCode,
    RuntimeResponse,
    RuntimeState,
)

_LIVE_STATES = frozenset({RuntimeState.RECORDING, RuntimeState.PAUSED})
PRIOR_CONTEXT_LIST_SAFE_BYTES = 60 * 1024


@dataclass(frozen=True)
class _Target:
    session_dir: Path
    recording_key: str
    live_snapshot: Mapping | None


def dispatch_prior_context_command(runtime, command) -> RuntimeResponse:
    """Validate and execute one command without blocking bridge I/O threads.

    ``RuntimeCoordinator.dispatch_operation`` places archive commands on the
    bounded archive worker. This handler owns a trash permit for live targets;
    explicit-address commands already carry the usual archive/trash fences.
    """
    try:
        payload = prior_context_commands.validate_payload(command.payload)
        store = getattr(runtime, "document_store", None)
        if store is None:
            raise _CommandError(RuntimeErrorCode.UNAVAILABLE, "unavailable")
        if payload["action"] in prior_context_commands.LIBRARY_ACTIONS:
            result = prior_context_commands.run_library_action(store, payload)
            return RuntimeResponse(
                command.request_id,
                True,
                runtime.state,
                payload=result,
                command=CommandName.PRIOR_CONTEXT.value,
            )
        with _target(runtime, store, payload) as target:
            expected = payload.get("expected_recording_key")
            if expected is not None and expected != target.recording_key:
                raise _CommandError(
                    RuntimeErrorCode.INVALID_STATE,
                    "recording_changed",
                    "the recording identity changed before the mutation",
                )
            links = read_links(target.session_dir)
            if links.recording_key is None:
                raise _CommandError(
                    RuntimeErrorCode.INVALID_STATE,
                    "no_recording_identity",
                    "recording has no session_start identity",
                )
            if links.recording_key != target.recording_key:
                raise _CommandError(
                    RuntimeErrorCode.UNAVAILABLE, "unavailable", "recording changed"
                )
            result = (
                prior_context_commands.run_live_action(store, target, links, payload)
                if payload["action"] in prior_context_commands.LIVE_ACTIONS
                else _run_action(runtime, store, target, links, payload)
            )
        if (
            len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
            > MAX_FRAME_BYTES
        ):
            raise _CommandError(
                RuntimeErrorCode.DOCUMENT_CAPACITY,
                "capacity",
                "response exceeds bridge frame capacity",
            )
        return RuntimeResponse(
            command.request_id,
            True,
            runtime.state,
            payload=result,
            command=CommandName.PRIOR_CONTEXT.value,
        )
    except _CommandError as exc:
        return _failure(runtime, command, exc.code, str(exc))
    except PriorContextStoreError as exc:
        reason = str(exc)
        code = (
            RuntimeErrorCode.STALE
            if reason == "stale"
            else RuntimeErrorCode.DOCUMENT_VALIDATION
            if reason == "unknown_schema"
            else RuntimeErrorCode.DOCUMENT_CAPACITY
            if reason == "capacity"
            else RuntimeErrorCode.INVALID_STATE
            if reason in {"no_recording_identity", "recording_changed"}
            else RuntimeErrorCode.INVALID_COMMAND
        )
        return _failure(
            runtime, command, code, f"[{reason}] prior-context write refused"
        )
    except SeriesStoreError as exc:
        reason = str(exc)
        code = (
            RuntimeErrorCode.STALE
            if reason == "revision_conflict"
            else RuntimeErrorCode.DOCUMENT_VALIDATION
            if reason in {"unknown_schema", "invalid_start_settings", "invalid_name"}
            else RuntimeErrorCode.UNAVAILABLE
        )
        return _failure(runtime, command, code, f"[{reason}] series request refused")
    except DocumentCapacityError as exc:
        message = str(exc)
        code = (
            RuntimeErrorCode.BUSY
            if "timed out waiting" in message
            else RuntimeErrorCode.DOCUMENT_CAPACITY
        )
        reason = "busy" if code is RuntimeErrorCode.BUSY else "capacity"
        return _failure(runtime, command, code, f"[{reason}] {message}")
    except (DocumentNotFoundError, DocumentReadOnlyError) as exc:
        return _failure(
            runtime, command, RuntimeErrorCode.UNAVAILABLE, f"[unavailable] {exc}"
        )
    except (DocumentValidationError, DocumentConflictError, OSError) as exc:
        return _failure(
            runtime, command, RuntimeErrorCode.UNAVAILABLE, f"[unavailable] {exc}"
        )
    except Exception:
        # The archive boundary must not mutate capture state for a failed scan.
        from scarecrow.native_runtime.primitives import log

        log.exception("prior-context command failed")
        return _failure(
            runtime,
            command,
            RuntimeErrorCode.UNAVAILABLE,
            "[unavailable] prior-context data could not be read",
        )


def _failure(runtime, command, code: RuntimeErrorCode, message: str):
    return RuntimeResponse(
        command.request_id,
        False,
        runtime.state,
        error_code=code,
        error=message,
        command=CommandName.PRIOR_CONTEXT.value,
    )


@contextmanager
def _target(runtime, store, payload):
    """Resolve a completed address or freeze the current live annotation view."""
    address = payload.get("address")
    if address is not None:
        try:
            session = store.validate_address(address)
        except (DocumentNotFoundError, DocumentReadOnlyError, DocumentValidationError):
            raise _CommandError(RuntimeErrorCode.UNAVAILABLE, "unavailable") from None
        if not library.is_available(store, session):
            raise _CommandError(RuntimeErrorCode.UNAVAILABLE, "unavailable")
        try:
            with store.trash_fence.acquire(session.name):
                session = store.validate_address(session.name)
                if not library.is_available(store, session):
                    raise _CommandError(RuntimeErrorCode.UNAVAILABLE, "unavailable")
                key = recording_key(session)
                if key is None:
                    raise _CommandError(
                        RuntimeErrorCode.INVALID_STATE, "no_recording_identity"
                    )
                yield _Target(session, key, None)
        except (DocumentNotFoundError, DocumentReadOnlyError, DocumentValidationError):
            raise _CommandError(RuntimeErrorCode.UNAVAILABLE, "unavailable") from None
        return

    if runtime.state not in _LIVE_STATES:
        raise _CommandError(RuntimeErrorCode.INVALID_STATE, "invalid_state")
    capture = getattr(runtime, "capture", None)
    snapshotter = getattr(capture, "annotation_snapshot", None)
    if not callable(snapshotter):
        raise _CommandError(RuntimeErrorCode.INVALID_STATE, "invalid_state")
    try:
        snapshot = snapshotter()
    except (RuntimeError, OSError):
        raise _CommandError(RuntimeErrorCode.INVALID_STATE, "invalid_state") from None
    if not isinstance(snapshot, Mapping):
        raise _CommandError(RuntimeErrorCode.INVALID_STATE, "invalid_state")
    raw_session_id = snapshot.get("session_id")
    if type(raw_session_id) is not str or not raw_session_id:
        raise _CommandError(RuntimeErrorCode.INVALID_STATE, "invalid_state")
    try:
        live_path = Path(raw_session_id).resolve(strict=True)
        root = Path(store.recordings_root).resolve(strict=True)
        if live_path.parent != root or live_path.name.startswith("."):
            raise ValueError("live session is outside the recordings root")
        address = live_path.name
        with store.trash_fence.acquire(address):
            if runtime.state not in _LIVE_STATES:
                raise _CommandError(RuntimeErrorCode.INVALID_STATE, "invalid_state")
            current = snapshotter()
            if (
                not isinstance(current, Mapping)
                or current.get("session_id") != raw_session_id
            ):
                raise _CommandError(RuntimeErrorCode.INVALID_STATE, "invalid_state")
            session = store.validate_address(address)
            if session != live_path:
                raise _CommandError(RuntimeErrorCode.UNAVAILABLE, "unavailable")
            key = recording_key(session)
            if key is None:
                raise _CommandError(
                    RuntimeErrorCode.INVALID_STATE, "no_recording_identity"
                )
            yield _Target(session, key, current)
    except _CommandError:
        raise
    except (
        OSError,
        ValueError,
        DocumentNotFoundError,
        DocumentReadOnlyError,
        DocumentValidationError,
    ):
        raise _CommandError(RuntimeErrorCode.UNAVAILABLE, "unavailable") from None


def _run_action(runtime, store, target, links, payload) -> dict:
    action = payload["action"]
    if action == "suggest":
        from scarecrow.prior_context.connections import resolve_effective_connections

        deadline = time.monotonic() + library.SCAN_DEADLINE
        effective = resolve_effective_connections(
            store, target.session_dir, deadline=deadline
        )
        if not effective.complete:
            return {
                "recording_key": target.recording_key,
                "suggestions": [],
                "complete": False,
                "diagnostics": {
                    "reason": "incomplete_traversal",
                    "examined": 0,
                    "pool_examined": 0,
                    "eligible": 0,
                    "exclusions": {
                        name: 0
                        for name in (
                            "active",
                            "discarded",
                            "moving",
                            "incomplete",
                            "unavailable",
                        )
                    },
                    "missing_identity": 0,
                    "no_signature": 0,
                    "low_score": 0,
                    "best_score": 0.0,
                    "best_families": [],
                },
            }
        if target.live_snapshot is not None:
            query = _live_signature(target).profile
        else:
            cached = read_cached(target.session_dir)
            query_signature = cached or compute_signature(
                store, target.session_dir, lock_timeout=1.0
            )
            if query_signature is None:
                raise _CommandError(
                    RuntimeErrorCode.INVALID_STATE, "no_recording_identity"
                )
            query = query_signature.profile
        result = library.suggest(
            store,
            target.session_dir,
            query,
            exclude=effective.decided_keys(),
            limit=payload.get("limit", 3),
            deadline=deadline,
        )
        return {
            "recording_key": target.recording_key,
            "suggestions": [
                {
                    "target_key": suggestion.key,
                    "title": suggestion.signature.title,
                    "date": suggestion.signature.date,
                    "address": suggestion.address,
                    "score": suggestion.match.score,
                    "families": list(suggestion.match.families),
                }
                for suggestion in result.suggestions
            ],
            "complete": result.complete,
            "diagnostics": result.diagnostics,
        }

    if action == "list":
        if payload.get("include_inherited_metadata", False):
            from scarecrow.prior_context.connections import (
                resolve_effective_connections,
            )

            effective = resolve_effective_connections(store, target.session_dir)
            rows = []
            complete = effective.complete
            for link in effective.all_links:
                candidate_rows = [*rows, _effective_link_row(link)]
                candidate = {
                    "recording_key": target.recording_key,
                    "links": candidate_rows,
                    "complete": complete,
                }
                # Foundation reserializes payloads with escaped forward slashes.
                native_json = json.dumps(candidate, ensure_ascii=False).replace(
                    "/", "\\/"
                )
                if len(native_json.encode("utf-8")) > PRIOR_CONTEXT_LIST_SAFE_BYTES:
                    complete = False
                    break
                rows.append(candidate_rows[-1])
            return {
                "recording_key": target.recording_key,
                "links": rows,
                "complete": complete,
            }
        indexed = list(enumerate(links.links))
        indexed.sort(
            key=lambda item: (
                0
                if item[1].state == CONFIRMED
                else 1
                if item[1].state == DENIED
                else 2,
                item[0],
            )
        )
        return {
            "recording_key": target.recording_key,
            "links": [_link_row(store, link) for _, link in indexed],
        }

    key = payload["target_key"]
    if key == target.recording_key:
        raise _CommandError(RuntimeErrorCode.INVALID_COMMAND, "self_link")
    if action == "undo_inherited_remove":
        expected_recording_key = payload["expected_recording_key"]
        expected_decided_at = payload["expected_decided_at"]
        if target.live_snapshot is not None:
            undo_inherited_remove(
                target.session_dir,
                expected_recording_key=expected_recording_key,
                target_key=key,
                expected_decided_at=expected_decided_at,
            )
        else:
            try:
                with store._lock_session(target.session_dir, timeout=1.0):
                    undo_inherited_remove(
                        target.session_dir,
                        expected_recording_key=expected_recording_key,
                        target_key=key,
                        expected_decided_at=expected_decided_at,
                    )
            except DocumentCapacityError as exc:
                if "timed out waiting" in str(exc):
                    raise _CommandError(RuntimeErrorCode.BUSY, "busy") from None
                raise
        return {
            "recording_key": target.recording_key,
            "restored": True,
        }
    if action == "remove":
        previous = links.get(key)
        if previous is None:
            from scarecrow.prior_context.connections import (
                resolve_effective_connections,
            )

            effective = resolve_effective_connections(store, target.session_dir)
            inherited_link = next(
                (x for x in effective.inherited_confirmed if x.target_key == key), None
            )
            if inherited_link is None:
                raise _CommandError(RuntimeErrorCode.INVALID_COMMAND, "remove_no_link")
            link = Link(
                key,
                REMOVED,
                address=inherited_link.address,
                title=inherited_link.title,
                date=inherited_link.date,
                decided_at=_now(),
                score=0.0,
                signals=(),
            )
        else:
            refreshed = _link_hints(store, previous)
            link = Link(
                key,
                REMOVED,
                address=refreshed[0],
                title=refreshed[1],
                date=refreshed[2],
                decided_at=_now(),
                score=previous.score,
                signals=previous.signals,
            )
    else:
        candidate = library.resolve(
            store, key, deadline=time.monotonic() + library.SCAN_DEADLINE
        )
        if (
            candidate is None
            or not library.is_available(store, candidate)
            or not library.is_earlier(candidate, target.session_dir)
        ):
            raise _CommandError(RuntimeErrorCode.UNAVAILABLE, "unavailable")
        link = Link(
            key,
            payload["state"],
            address=candidate.name,
            title=recording_title(candidate),
            date=recording_date(candidate),
            decided_at=_now(),
            score=float(payload.get("score", 0.0)),
            signals=tuple(payload.get("families", ())),
        )

    if target.live_snapshot is not None:
        saved = record_decision(target.session_dir, link)
    else:
        try:
            with store._lock_session(target.session_dir, timeout=1.0):
                saved = record_decision(target.session_dir, link)
        except DocumentCapacityError as exc:
            if "timed out waiting" in str(exc):
                raise _CommandError(RuntimeErrorCode.BUSY, "busy") from None
            raise
    saved_link = saved.get(key)
    assert saved_link is not None
    return {
        "recording_key": target.recording_key,
        "link": _link_row(store, saved_link),
    }


def _live_signature(target):
    """Build a comparable profile from live annotations and transcript events."""
    snapshot = target.live_snapshot
    assert isinstance(snapshot, Mapping)
    events = read_events(target.session_dir)
    annotations = snapshot.get("annotations")
    annotations = (
        [dict(item) for item in annotations if isinstance(item, Mapping)]
        if isinstance(annotations, list)
        else []
    )
    participants = []
    for note in annotations:
        if str(note.get("tag", "")).upper() == "SPEAKERS":
            participants = [
                {"name": name, "member_id": ""}
                for name, _home in speakers_note_homes(str(note.get("text") or ""))
            ]
    transcript = [
        {
            key: event[key]
            for key in ("text", "speaker")
            if isinstance(event.get(key), str)
        }
        for event in events
        if event.get("type") == "transcript"
    ]
    projected = {
        "annotations": annotations,
        "participant_metadata": {"participants": participants},
        "effective_transcript": transcript,
    }
    return from_snapshot(projected, target.session_dir, events, target.recording_key)


def _effective_link_row(link) -> dict:
    row = {
        "target_key": link.target_key,
        "state": link.state,
        "title": link.title,
        "date": link.date,
        "address": link.address,
        "available": link.available,
        "decided_at": link.decided_at,
    }
    if link.inherited:
        row["inherited"] = True
        row["via_title"] = link.via_title
    return row


def _link_row(store, link) -> dict:
    target = library.resolve(store, link.target_key, link.address)
    available = target is not None and library.is_available(store, target)
    if available:
        events = read_events(target)
        address = target.name
        title = recording_title(target, events)
        day = recording_date(target, events)
    else:
        address, title, day = link.address, link.title, link.date
    return {
        "target_key": link.target_key,
        "state": link.state,
        "title": title,
        "date": day,
        "address": address,
        "available": available,
        "decided_at": link.decided_at,
    }


def _link_hints(store, link) -> tuple[str, str, str]:
    path = library.resolve(store, link.target_key, link.address)
    if path is None or not library.is_available(store, path):
        return link.address, link.title, link.date
    events = read_events(path)
    return (
        path.name,
        recording_title(path, events),
        recording_date(path, events),
    )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")

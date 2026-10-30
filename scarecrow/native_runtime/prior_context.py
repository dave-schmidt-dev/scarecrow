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
from scarecrow.prior_context import library, series_materialization
from scarecrow.prior_context import series as series_store
from scarecrow.prior_context.identity import MAX_START_LINE_BYTES, recording_key
from scarecrow.prior_context.series_registry import (
    SeriesStoreError,
    create_series,
    read_registry,
    set_default,
    set_enabled,
)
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

from .prior_context_validation import PriorContextCommandError as _CommandError
from .prior_context_validation import validate_payload as _validate_payload

_LIVE_STATES = frozenset({RuntimeState.RECORDING, RuntimeState.PAUSED})
MAX_SESSION_START_EVENT_BYTES = MAX_START_LINE_BYTES


def _session_start_event(session_dir: Path) -> dict | None:
    """Read only the bounded first session-start line for frozen settings."""
    path = Path(session_dir) / "transcript.jsonl"
    try:
        if path.is_symlink():
            return None
        with path.open("rb") as handle:
            raw = handle.readline(MAX_SESSION_START_EVENT_BYTES + 1)
        if len(raw) > MAX_SESSION_START_EVENT_BYTES:
            return None
        event = json.loads(raw)
    except (OSError, ValueError):
        return None
    return (
        event
        if isinstance(event, dict) and event.get("type") == "session_start"
        else None
    )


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
        payload = _validate_series_payload(command.payload)
        store = getattr(runtime, "document_store", None)
        if store is None:
            raise _CommandError(RuntimeErrorCode.UNAVAILABLE, "unavailable")
        if payload["action"] in {
            "series_list",
            "series_create",
            "series_default",
            "series_enable",
            "series_stage",
        }:
            result = _run_series_library_action(store, payload)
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
                _run_series_live_action(runtime, store, target, links, payload)
                if payload["action"] in {"series_browse", "series_materialize"}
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
            RuntimeErrorCode.DOCUMENT_VALIDATION
            if reason == "unknown_schema"
            else RuntimeErrorCode.DOCUMENT_CAPACITY
            if reason == "capacity"
            else RuntimeErrorCode.INVALID_STATE
            if reason == "no_recording_identity"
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


_SERIES_ACTIONS = frozenset(
    {
        "series_list",
        "series_create",
        "series_default",
        "series_enable",
        "series_stage",
        "series_browse",
        "series_materialize",
    }
)


def _validate_series_payload(payload: object) -> dict:
    """Validate series and manual-browse requests without relaxing old actions."""
    if isinstance(payload, dict) and payload.get("action") in _SERIES_ACTIONS:
        action = payload["action"]
        fields = {
            "series_list": {"action"},
            "series_create": {"action", "name", "expected_revision"},
            "series_default": {"action", "series_id", "expected_revision"},
            "series_enable": {"action", "series_id", "enabled", "expected_revision"},
            "series_stage": {"action", "series_id", "expected_revision"},
            "series_browse": {"action", "address", "limit"},
            "series_materialize": {"action", "start_token"},
        }[action]
        optional = {"address", "limit"} if action == "series_browse" else set()
        if set(payload) - fields or fields - optional - set(payload):
            raise _CommandError(RuntimeErrorCode.INVALID_COMMAND, "invalid_request")
        if action in {
            "series_create",
            "series_default",
            "series_enable",
            "series_stage",
        }:
            revision = payload.get("expected_revision")
            if type(revision) is not int or revision < 0:
                raise _CommandError(
                    RuntimeErrorCode.INVALID_COMMAND, "invalid_revision"
                )
        if action == "series_create" and (
            not isinstance(payload.get("name"), str) or len(payload["name"]) > 80
        ):
            raise _CommandError(RuntimeErrorCode.INVALID_COMMAND, "invalid_name")
        if action in {"series_default", "series_enable", "series_stage"}:
            series_id = payload.get("series_id")
            if action == "series_default" and series_id is None:
                pass
            elif not series_store.valid_series_id(series_id):
                raise _CommandError(
                    RuntimeErrorCode.INVALID_COMMAND, "invalid_series_id"
                )
        if action == "series_enable" and type(payload.get("enabled")) is not bool:
            raise _CommandError(RuntimeErrorCode.INVALID_COMMAND, "invalid_enabled")
        if action == "series_browse":
            if (
                type(payload.get("limit", 20)) is not int
                or not 1 <= payload.get("limit", 20) <= library.MANUAL_LIMIT
            ):
                raise _CommandError(RuntimeErrorCode.INVALID_COMMAND, "invalid_limit")
            if "address" in payload and (
                type(payload["address"]) is not str or not payload["address"]
            ):
                raise _CommandError(RuntimeErrorCode.INVALID_COMMAND, "invalid_address")
        if action == "series_materialize" and (
            not isinstance(payload.get("start_token"), str)
            or len(payload["start_token"]) != 32
            or any(char not in "0123456789abcdef" for char in payload["start_token"])
        ):
            raise _CommandError(RuntimeErrorCode.INVALID_COMMAND, "invalid_start_token")
        return dict(payload)
    return _validate_payload(payload)


def _registry_payload(registry) -> dict:
    """Project registry state without member paths or transcript content."""
    return {
        "status": registry.status,
        "revision": registry.revision,
        "default_series_id": registry.default_series_id,
        "series": [
            {
                "series_id": item.series_id,
                "name": item.name,
                "enabled": item.enabled,
                "member_count": len(item.members),
            }
            for item in registry.series
        ],
    }


def _run_series_library_action(store, payload: Mapping[str, object]) -> dict:
    """Serve lock-checked library settings and bounded pre-Start staging."""
    action = payload["action"]
    root = Path(store.recordings_root)
    if action == "series_list":
        return _registry_payload(read_registry(root))
    if action == "series_create":
        registry = create_series(root, payload["name"], payload["expected_revision"])
        return _registry_payload(registry)
    if action == "series_default":
        registry = set_default(root, payload["series_id"], payload["expected_revision"])
        return _registry_payload(registry)
    if action == "series_enable":
        registry = set_enabled(
            root, payload["series_id"], payload["enabled"], payload["expected_revision"]
        )
        return _registry_payload(registry)
    if action == "series_stage":
        result = series_store.stage(
            root,
            payload["series_id"],
            payload["expected_revision"],
            store=store,
        )
        return {
            "series_id": payload["series_id"],
            "revision": result.registry_revision,
            "members": [item.to_dict() for item in result.members],
            "complete": result.complete,
            "pending": result.pending,
            "ineligible": result.ineligible,
        }
    raise _CommandError(RuntimeErrorCode.INVALID_COMMAND, "invalid_action")


def _run_series_live_action(runtime, store, target, links, payload) -> dict:
    """Resolve a frozen Start snapshot on the archive lane and rebase prompts."""
    if payload["action"] == "series_browse":
        result = library.browse(
            store,
            target.session_dir,
            exclude=links.decided_keys(),
            limit=payload.get("limit", 20),
        )
        return {
            "recording_key": target.recording_key,
            "candidates": [
                {
                    "target_key": item.key,
                    "title": item.signature.title,
                    "date": item.signature.date,
                    "address": item.address,
                    "score": 0.0,
                    "families": [],
                }
                for item in result.suggestions
            ],
            "complete": result.complete,
            "diagnostics": result.diagnostics,
        }
    start = _session_start_event(target.session_dir) or {}
    frozen = start.get("prior_context_series")
    if not isinstance(frozen, Mapping) or frozen.get("start_token") != payload.get(
        "start_token"
    ):
        raise _CommandError(RuntimeErrorCode.STALE, "start_selection_changed")
    result = series_materialization.resolve_frozen_members(
        store, target.session_dir, frozen
    )
    return {"recording_key": target.recording_key, **result}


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
            exclude=links.decided_keys(),
            limit=payload.get("limit", 3),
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
    if action == "remove":
        previous = links.get(key)
        if previous is None:
            raise _CommandError(RuntimeErrorCode.INVALID_COMMAND, "remove_no_link")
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
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")

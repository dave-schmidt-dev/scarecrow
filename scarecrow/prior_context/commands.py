"""Prior-context bridge command contracts and series action adapters."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path

from scarecrow.prior_context.identity import MAX_START_LINE_BYTES, is_recording_key
from scarecrow.prior_context.scoring import WEIGHTS
from scarecrow.prior_context.store import CONFIRMED, DENIED
from scarecrow.runtime_protocol import RuntimeErrorCode

from . import library, series_materialization
from . import series as series_store
from .series_registry import create_series, read_registry, set_default, set_enabled

MAX_SESSION_START_EVENT_BYTES = MAX_START_LINE_BYTES
PRIOR_CONTEXT_LIST_SAFE_BYTES = 60 * 1024
LIBRARY_ACTIONS = frozenset(
    {"series_list", "series_create", "series_default", "series_enable", "series_stage"}
)
LIVE_ACTIONS = frozenset({"series_browse", "series_materialize"})
_SERIES_ACTIONS = LIBRARY_ACTIONS | LIVE_ACTIONS
_ACTIONS = frozenset({"suggest", "decide", "list", "remove", "undo_inherited_remove"})


class PriorContextCommandError(Exception):
    """Expected command rejection with a stable bridge error category."""

    def __init__(self, code: RuntimeErrorCode, reason: str, detail: str = ""):
        self.code = code
        self.reason = reason
        super().__init__(f"[{reason}] {detail}".rstrip())


def validate_standard_payload(payload: object) -> dict:
    """Validate the established suggest/decide/list/remove request shapes."""
    if not isinstance(payload, dict):
        raise PriorContextCommandError(
            RuntimeErrorCode.INVALID_COMMAND,
            "invalid_request",
            "payload must be an object",
        )
    action = payload.get("action")
    if type(action) is not str or action not in _ACTIONS:
        raise PriorContextCommandError(
            RuntimeErrorCode.INVALID_COMMAND, "invalid_action", "unknown action"
        )
    action_fields = {
        "suggest": {"action", "address", "limit"},
        "decide": {
            "action",
            "address",
            "expected_recording_key",
            "target_key",
            "state",
            "score",
            "families",
        },
        "list": {"action", "address", "include_inherited_metadata"},
        "remove": {"action", "address", "expected_recording_key", "target_key"},
        "undo_inherited_remove": {
            "action",
            "address",
            "expected_recording_key",
            "target_key",
            "expected_decided_at",
        },
    }[action]
    if set(payload) - action_fields:
        raise PriorContextCommandError(
            RuntimeErrorCode.INVALID_COMMAND,
            "invalid_request",
            "unexpected action field",
        )
    if "address" in payload and (
        type(payload["address"]) is not str or not payload["address"]
    ):
        raise PriorContextCommandError(
            RuntimeErrorCode.INVALID_COMMAND,
            "invalid_address",
            "address must be non-empty",
        )
    if (
        "include_inherited_metadata" in payload
        and type(payload["include_inherited_metadata"]) is not bool
    ):
        raise PriorContextCommandError(
            RuntimeErrorCode.INVALID_COMMAND, "invalid_include_inherited_metadata"
        )
    if "limit" in payload and type(payload["limit"]) is not int:
        raise PriorContextCommandError(
            RuntimeErrorCode.INVALID_COMMAND, "invalid_limit"
        )
    if "score" in payload:
        score = payload["score"]
        if (
            type(score) not in (int, float)
            or not math.isfinite(score)
            or not 0.0 <= score <= 1.0
        ):
            raise PriorContextCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "invalid_score"
            )
    if "families" in payload:
        families = payload["families"]
        if (
            type(families) is not list
            or len(families) > len(WEIGHTS)
            or any(type(item) is not str or item not in WEIGHTS for item in families)
            or len(set(families)) != len(families)
        ):
            raise PriorContextCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "invalid_families"
            )
    if action == "suggest":
        limit = payload.get("limit", 3)
        if not 1 <= limit <= 3:
            raise PriorContextCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "invalid_limit"
            )
    elif action == "decide":
        require_key(payload)
        if payload.get("state") not in {CONFIRMED, DENIED}:
            raise PriorContextCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "invalid_state"
            )
    elif action == "remove":
        require_key(payload)
    elif action == "undo_inherited_remove":
        require_key(payload)
        expected_decided_at = payload.get("expected_decided_at")
        if type(expected_decided_at) is not str or not expected_decided_at:
            raise PriorContextCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "invalid_decided_at"
            )
    if action in {"decide", "remove", "undo_inherited_remove"}:
        _validate_expected_recording_key(payload)
    return dict(payload)


def require_key(payload: Mapping) -> str:
    """Return a well-formed target recording key from a mutation payload."""
    key = payload.get("target_key")
    if not is_recording_key(key):
        raise PriorContextCommandError(RuntimeErrorCode.INVALID_COMMAND, "invalid_key")
    return key


def _validate_expected_recording_key(payload: Mapping) -> None:
    expected = payload.get("expected_recording_key")
    if expected is None:
        if "expected_recording_key" in payload or "address" not in payload:
            raise PriorContextCommandError(
                RuntimeErrorCode.INVALID_COMMAND,
                "invalid_request",
                "expected_recording_key is required for live mutations",
            )
        return
    if not is_recording_key(expected):
        raise PriorContextCommandError(
            RuntimeErrorCode.INVALID_COMMAND, "invalid_recording_key"
        )


def validate_payload(payload: object) -> dict:
    """Validate standard and series commands while preserving old actions."""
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
            raise PriorContextCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "invalid_request"
            )
        if action in {
            "series_create",
            "series_default",
            "series_enable",
            "series_stage",
        }:
            revision = payload.get("expected_revision")
            if type(revision) is not int or revision < 0:
                raise PriorContextCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, "invalid_revision"
                )
        if action == "series_create" and (
            not isinstance(payload.get("name"), str) or len(payload["name"]) > 80
        ):
            raise PriorContextCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "invalid_name"
            )
        if action in {"series_default", "series_enable", "series_stage"}:
            series_id = payload.get("series_id")
            if (action != "series_default" or series_id is not None) and not (
                series_store.valid_series_id(series_id)
            ):
                raise PriorContextCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, "invalid_series_id"
                )
        if action == "series_enable" and type(payload.get("enabled")) is not bool:
            raise PriorContextCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "invalid_enabled"
            )
        if action == "series_browse":
            if (
                type(payload.get("limit", 20)) is not int
                or not 1 <= payload.get("limit", 20) <= library.MANUAL_LIMIT
            ):
                raise PriorContextCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, "invalid_limit"
                )
            if "address" in payload and (
                type(payload["address"]) is not str or not payload["address"]
            ):
                raise PriorContextCommandError(
                    RuntimeErrorCode.INVALID_COMMAND, "invalid_address"
                )
        if action == "series_materialize" and (
            not isinstance(payload.get("start_token"), str)
            or len(payload["start_token"]) != 32
            or any(char not in "0123456789abcdef" for char in payload["start_token"])
        ):
            raise PriorContextCommandError(
                RuntimeErrorCode.INVALID_COMMAND, "invalid_start_token"
            )
        return dict(payload)
    return validate_standard_payload(payload)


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


def run_library_action(store, payload: Mapping[str, object]) -> dict:
    """Serve lock-checked series settings and bounded pre-Start staging."""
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
            root, payload["series_id"], payload["expected_revision"], store=store
        )
        return {
            "series_id": payload["series_id"],
            "revision": result.registry_revision,
            "members": [item.to_dict() for item in result.members],
            "complete": result.complete,
            "pending": result.pending,
            "ineligible": result.ineligible,
        }
    raise PriorContextCommandError(RuntimeErrorCode.INVALID_COMMAND, "invalid_action")


def run_live_action(store, target, links, payload: Mapping[str, object]) -> dict:
    """Browse candidates or materialize a frozen series Start snapshot."""
    if payload["action"] == "series_browse":
        import time

        from scarecrow.prior_context.connections import resolve_effective_connections

        deadline = time.monotonic() + library.SCAN_DEADLINE
        effective = resolve_effective_connections(
            store, target.session_dir, deadline=deadline
        )
        result = library.browse(
            store,
            target.session_dir,
            exclude=effective.decided_keys(),
            limit=payload.get("limit", 20),
            deadline=deadline,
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
            "complete": effective.complete and result.complete,
            "diagnostics": result.diagnostics,
        }
    start = _session_start_event(target.session_dir) or {}
    frozen = start.get("prior_context_series")
    if not isinstance(frozen, Mapping) or frozen.get("start_token") != payload.get(
        "start_token"
    ):
        raise PriorContextCommandError(
            RuntimeErrorCode.STALE, "start_selection_changed"
        )
    result = series_materialization.resolve_frozen_members(
        store, target.session_dir, frozen
    )
    return {"recording_key": target.recording_key, **result}


def effective_list_payload(store, session_dir: Path, recording_key: str) -> dict:
    """Serialize the inherited list within the native client's byte budget."""
    from scarecrow.prior_context.connections import resolve_effective_connections

    effective = resolve_effective_connections(store, session_dir)
    rows = []
    complete = effective.complete
    for link in effective.all_links:
        candidate_rows = [*rows, _effective_link_row(link)]
        candidate = {
            "recording_key": recording_key,
            "links": candidate_rows,
            "complete": complete,
        }
        # Foundation reserializes payloads with escaped forward slashes.
        native_json = json.dumps(candidate, ensure_ascii=False).replace("/", "\\/")
        if len(native_json.encode("utf-8")) > PRIOR_CONTEXT_LIST_SAFE_BYTES:
            complete = False
            break
        rows.append(candidate_rows[-1])
    return {"recording_key": recording_key, "links": rows, "complete": complete}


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

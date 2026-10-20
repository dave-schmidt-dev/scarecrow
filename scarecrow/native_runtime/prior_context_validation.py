"""Strict request validation for the prior-context archive command."""

from __future__ import annotations

import math
from collections.abc import Mapping

from scarecrow.prior_context.identity import is_recording_key
from scarecrow.prior_context.scoring import WEIGHTS
from scarecrow.prior_context.store import CONFIRMED, DENIED
from scarecrow.runtime_protocol import RuntimeErrorCode

_ACTIONS = frozenset({"suggest", "decide", "list", "remove"})


class PriorContextCommandError(Exception):
    """Expected command rejection with a stable bridge error category."""

    def __init__(self, code: RuntimeErrorCode, reason: str, detail: str = ""):
        self.code = code
        self.reason = reason
        super().__init__(f"[{reason}] {detail}".rstrip())


def validate_payload(payload: object) -> dict:
    """Validate exact fields and mutation identity binding for one action."""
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
        "list": {"action", "address"},
        "remove": {"action", "address", "expected_recording_key", "target_key"},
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
    if action in {"decide", "remove"}:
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

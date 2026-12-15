"""Optional loopback service connection read/save/probe over component settings.

Rides the existing ``component_settings`` command (``connection_action``), so it
inherits generation fencing, deadlines and the single settings slot. A probe
issues model-list GETs only; saving never contacts a service and never changes
the embedded default unless the owner explicitly saves a connection.
"""

from __future__ import annotations

import time

from scarecrow.components import connections
from scarecrow.components.endpoint_policy import ServiceError
from scarecrow.runtime_protocol import CommandName

_FIELDS = {"connection_action", "connection", "expected_connection_revision"}


def connection_request_fields(command) -> set[str]:
    """Validate a connection request and return its extra allowed payload fields."""
    payload = command.payload
    if command.name is not CommandName.COMPONENT_SETTINGS or (
        "connection_action" not in payload
    ):
        return set()
    action = payload["connection_action"]
    revision = payload.get("expected_connection_revision")
    value = payload.get("connection")
    try:
        if value is not None:
            connections.parse_connection(value)
    except ServiceError as exc:
        raise ValueError("invalid connection request") from exc
    if (
        action not in ("read", "save", "probe")
        or "template_action" in payload
        or "transcription_action" in payload
        or (
            action == "save"
            and (type(revision) is not int or not 0 <= revision < 2**53)
        )
    ):
        raise ValueError("invalid connection request")
    return set(_FIELDS)


def service_connection_work(runtime, command, store, token) -> dict[str, object]:
    """Read, save or probe; outcomes are reported with a stable ``code``."""
    payload, status, code, found = command.payload, "unchanged", None, None
    action = payload["connection_action"]
    if action == "save":
        try:
            before = store.connection_snapshot()
            revision = store.save_connection(
                payload.get("connection"),
                expected_revision=payload["expected_connection_revision"],
            )
            status = "saved" if revision != before[0] else "unchanged"
        except ValueError as exc:
            if str(exc) != "Stale settings revision":
                raise
            status = "stale"
    revision, saved = store.connection_snapshot()
    if action == "probe":
        candidate = payload.get("connection") or saved
        try:
            if candidate is None:
                raise ServiceError("no_connection", "no connection to probe")
            remaining = token.deadline - time.monotonic() - 0.05
            found = connections.probe(
                connections.parse_connection(candidate),
                timeout=max(0.1, min(connections.PROBE_TIMEOUT, remaining)),
            ).to_payload()
            status = "probed"
        except ServiceError as exc:
            status, code = "failed", exc.code
    result = runtime._dispatch_components(command)
    result.pop("request_id", None)
    result.pop("generation", None)
    result["service_connection"] = {
        "status": status,
        "code": code,
        "revision": revision,
        "connection": saved,
        "probe": found,
    }
    return result

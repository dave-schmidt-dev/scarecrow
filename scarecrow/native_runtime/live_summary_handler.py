"""Runtime handler for live summary snapshot commands crossing the bridge.

This module reads the persisted ``live_summary.json`` sidecar for the active
(or explicitly named) session and re-emits it as a bounded ``live_summary``
event so a reconnecting client can render the latest running summary.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from pathlib import Path

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.runtime_protocol import EventName, RuntimeErrorCode

log = logging.getLogger(__name__)

SIDECAR_FILENAME = "live_summary.json"


def handle_live_summary_snapshot(
    coordinator, payload: Mapping[str, object] | None
) -> dict[str, object]:
    """Re-emit the persisted live summary sidecar for a session.

    Args:
        coordinator: The active RuntimeCoordinator or CommandRouter instance.
        payload: Command payload; an optional ``session_id`` must name the
            active capture session, which is used when it is omitted.

    Returns:
        ``{ok: True, revision: <int>}``. An absent sidecar returns revision 0
        and emits nothing.

    Raises:
        RuntimeCommandError: If no session can be resolved or the sidecar is
            unreadable or malformed.
    """
    session_id = ""
    if isinstance(payload, Mapping):
        raw = payload.get("session_id")
        if isinstance(raw, str) and raw.strip():
            session_id = raw.strip()
    active = str(coordinator._capture_session_id() or "")
    if not active:
        raise RuntimeCommandError(
            RuntimeErrorCode.INVALID_STATE,
            "no active capture session for live summary snapshot",
        )
    # Only the live session's sidecar is served; a caller-named path must not
    # turn the snapshot into a read of an arbitrary directory.
    if session_id and session_id != active:
        raise RuntimeCommandError(
            RuntimeErrorCode.INVALID_STATE,
            "live summary snapshot names a session that is not live",
        )
    session_id = active
    path = Path(session_id) / SIDECAR_FILENAME
    if not path.exists():
        return {"ok": True, "revision": 0}
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            f"live summary snapshot unavailable: {exc}",
        ) from exc
    if not isinstance(data, dict):
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE, "live summary sidecar is malformed"
        )
    revision = data.get("revision", 0)
    if isinstance(revision, bool) or not isinstance(revision, int):
        log.warning("Live summary sidecar revision is malformed; using 0")
        revision = 0
    sections = data.get("sections")
    coordinator._emit(
        EventName.LIVE_SUMMARY,
        session_id=session_id,
        revision=revision,
        updated_at=data.get("updated_at"),
        status=data.get("status"),
        sections=sections if isinstance(sections, dict) else {},
    )
    return {"ok": True, "revision": revision}


class LiveSummaryMixin:
    """Mixin adding live summary snapshot handling to native runtime."""

    def handle_live_summary_snapshot(
        self, payload: Mapping[str, object] | None
    ) -> dict[str, object]:
        """Dispatch a live summary snapshot command."""
        return handle_live_summary_snapshot(self, payload)

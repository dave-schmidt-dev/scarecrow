"""Runtime handler for live summary snapshot commands crossing the bridge.

This module reads the persisted ``live_summary.json`` sidecar for the active
(or explicitly named) session and re-emits it as a bounded ``live_summary``
event so a reconnecting client can render the latest running summary.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping

from scarecrow import session_layout as layout
from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.live_summary_transport import capacity_error_payload, snapshot_parts
from scarecrow.runtime_protocol import EventName, RuntimeErrorCode

log = logging.getLogger(__name__)

# Name alias kept for test imports; source code routes the path through
# session_layout so a state-directory move needs no change here.
SIDECAR_FILENAME = layout.LIVE_SUMMARY.name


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
    _emit_format_snapshot(coordinator, session_id)
    path = layout.LIVE_SUMMARY.at(session_id)
    if not path.exists():
        _emit_current_activity(coordinator, session_id, 0, 0)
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
    sections = _resolve_raw_markers(coordinator, sections)
    event = {
        "session_id": session_id,
        "schema": data.get("schema", 1),
        "revision": revision,
        "updated_at": data.get("updated_at"),
        "status": data.get("status"),
        "sections": sections if isinstance(sections, dict) else {},
        "warnings": data.get("warnings", []),
        "summary_gaps": data.get("summary_gaps", []),
        "annotation_status": data.get("annotation_status", []),
        # Persisted content may have been written mid-inference. Only the live
        # scheduler can truthfully restore activity; stopped snapshots are idle.
        "activity": None,
    }
    try:
        parts = snapshot_parts(event)
    except ValueError as exc:
        coordinator._emit(EventName.LIVE_SUMMARY, **capacity_error_payload(event))
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "live summary snapshot exceeds transport capacity",
        ) from exc
    for part in parts:
        coordinator._emit(EventName.LIVE_SUMMARY, **part)
    _emit_current_activity(coordinator, session_id, revision, data.get("updated_at"))
    return {"ok": True, "revision": revision}


class LiveSummaryMixin:
    """Mixin adding live summary snapshot handling to native runtime."""

    def handle_live_summary_snapshot(
        self, payload: Mapping[str, object] | None
    ) -> dict[str, object]:
        """Dispatch a live summary snapshot command."""
        return handle_live_summary_snapshot(self, payload)


def _resolve_raw_markers(coordinator, sections):
    """Render ``[S:id]`` markers an older sidecar may still carry.

    Current sidecars hold rendered text and pass through unchanged. A value
    that still holds a marker is rendered exactly as live publication renders
    it (``_substitute_names`` with attribution and content-first labels), with
    names from the live scheduler's current fold, or with no names (every
    marker dropped) when none is available. A reconnect never shows a raw
    marker.
    """
    from scarecrow.live_summary_sections import (
        _PLACEHOLDER,
        _replace_placeholders,
        _substitute_names,
    )

    def has_marker(value) -> bool:
        return bool(_PLACEHOLDER.search(json.dumps(value, ensure_ascii=False)))

    if not isinstance(sections, dict) or not has_marker(sections):
        return sections
    names, canonical = {}, lambda speaker_id: speaker_id
    scheduler = getattr(
        getattr(coordinator, "capture", None), "live_summary_scheduler", None
    )
    name_index = getattr(scheduler, "_name_index", None)
    if callable(name_index):
        try:
            names, canonical = name_index()
        except Exception:
            log.warning("Live summary names unavailable; dropping raw markers")

    def render(key, value):
        if not has_marker(value):
            return value
        wrapped = value if isinstance(value, str) else [value]
        [rendered] = _substitute_names(
            {key: wrapped},
            names,
            canonical,
            include_attribution=True,
            content_first=True,
        ).values()
        rendered = rendered if isinstance(value, str) else rendered[0]
        if isinstance(rendered, dict) and isinstance(rendered.get("attribution"), dict):
            # A marker left only in a stored attribution is dropped or named.
            rendered["attribution"] = {
                field: _replace_placeholders(part, names, canonical).strip()
                if isinstance(part, str)
                else part
                for field, part in rendered["attribution"].items()
            }
        return rendered

    return {
        key: [render(key, item) for item in value]
        if isinstance(value, list)
        else render(key, value)
        for key, value in sections.items()
    }


def _emit_format_snapshot(coordinator, session_id):
    """Serve a separately bounded display cache via the existing read command."""
    from scarecrow.live_transcript_format import MAX_CACHE_BYTES, MAX_CACHE_WINDOWS

    path = layout.LIVE_TRANSCRIPT_FORMAT.at(session_id)
    if not path.exists():
        return
    try:
        with path.open("rb") as handle:
            encoded = handle.read(MAX_CACHE_BYTES + 8193)
        if len(encoded) > MAX_CACHE_BYTES + 8192:
            raise ValueError("format cache capacity")
        data = json.loads(encoded)
        if (
            not isinstance(data, dict)
            or data.get("session_id") != session_id
            or data.get("snapshot") is not True
            or not isinstance(data.get("windows"), list)
            or len(data["windows"]) > MAX_CACHE_WINDOWS
        ):
            raise ValueError("format cache shape")
        coordinator._emit(EventName.TRANSCRIPT_FORMAT, **data)
    except (OSError, ValueError, TypeError):
        log.warning("Transcript format reconnect cache unavailable")


def _emit_current_activity(coordinator, session_id, revision, updated_at):
    """Overlay scheduler status only on the exact persisted content identity."""
    scheduler = getattr(
        getattr(coordinator, "capture", None), "live_summary_scheduler", None
    )
    snapshot = getattr(scheduler, "activity_snapshot", None)
    if not callable(snapshot):
        return
    activity = snapshot(session_id)
    if (
        activity is not None
        and activity["revision"] == revision
        and activity["updated_at"] == updated_at
    ):
        coordinator._emit(EventName.LIVE_SUMMARY, **activity)

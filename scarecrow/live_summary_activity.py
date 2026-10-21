"""Transition-only activity and atomic live-summary snapshots (no timer polling)."""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Mapping

from scarecrow.live_summary_child import completion_metadata
from scarecrow.live_summary_publication import (
    SIDECAR_SCHEMA,
    LiveSummaryPublicationMixin,
)
from scarecrow.live_summary_requests import bounded_seed
from scarecrow.live_summary_sections import _substitute_names

log = logging.getLogger(__name__)


class LiveSummaryActivityMixin(LiveSummaryPublicationMixin):
    """Serialize activity beside content without changing its revision or recency."""

    def _prepare_inference(self, child, generation: int) -> None:
        """Actual spawn children announce model readiness before active inference."""

        def ready():
            with self._lock:
                if self._valid_generation(generation):
                    self._set_activity(
                        "yielding" if self._child_stopped else "inference"
                    )
                    if self._child_stopped:
                        self._activity_resume_phase = "inference"

        if hasattr(child, "on_ready"):
            child.on_ready = ready
        else:
            ready()

    def _log_invalid_output(self, pass_name, raw, child, *, append) -> None:
        """Record shape/truncation evidence without recording generated content."""
        category = "non_string"
        if isinstance(raw, str):
            text = raw.strip()
            start, end = text.find("{"), text.rfind("}")
            category = "missing_json_object"
            if start >= 0 and end > start:
                try:
                    data = json.loads(text[start : end + 1])
                    category = "invalid_section_shape"
                    if isinstance(data, dict):
                        keys = {
                            "key_points",
                            "decisions",
                            "action_items",
                            "open_questions",
                        }
                        if not append:
                            keys.add("overview")
                        if not keys.issubset(data):
                            category = "missing_section_keys"
                except ValueError:
                    category = "malformed_json"
        log.warning(
            "Live summary pass %s invalid output: category=%s "
            "output_length=%s metadata=%s",
            pass_name,
            category,
            len(raw) if isinstance(raw, str) else 0,
            completion_metadata(
                {
                    "choices": [
                        {
                            "finish_reason": getattr(
                                child, "last_completion_metadata", {}
                            ).get("finish_reason")
                        }
                    ],
                    "usage": getattr(child, "last_completion_metadata", {}),
                }
            ),
        )

    def _valid_generation(self, generation: int) -> bool:
        return (
            self._generation == generation
            and self._session_dir is not None
            and not self._stop_event.is_set()
            and self._abandoned_generation != generation
        )

    def _set_activity(self, phase: str | None, *, reason: str | None = None) -> None:
        """Bank active time; clients advance it locally between transition events."""
        with self._lock:
            now = self._clock()
            now = now if math.isfinite(now) and now >= 0 else self._activity_clock
            previous = self._activity
            elapsed = previous["elapsed_seconds"] if previous else 0.0
            if previous and previous["phase"] != "yielding":
                elapsed += max(0.0, now - self._activity_clock)
            if phase == "yielding" and previous and previous["phase"] != "yielding":
                self._activity_resume_phase = previous["phase"]
            if phase is None:
                self._activity = None
            else:
                self._activity = {
                    "phase": phase,
                    "reason": reason
                    or (previous["reason"] if previous else "new_conversation"),
                    "elapsed_seconds": min(359999.0, elapsed),
                    "sampled_at": max(0.0, min(time.time(), 253402300799.0)),
                }
            self._activity_clock = now
            self._publish_locked(
                self._display_source, self._stored_state, self._status, content=False
            )
        self._drain_publications()  # a rig's plain lock does not drain itself

    def activity_snapshot(self, session_id=None):
        """Return bounded current status, never content, for matching reconnects."""
        with self._lock:
            if self._session_dir is None or (
                session_id is not None and str(self._session_dir) != session_id
            ):
                return None
            statuses = {
                record["status"] for record in getattr(self, "_overlays", {}).values()
            }
            if getattr(self, "_context_rebase_job", None) is not None:
                statuses.add("running")
            return {
                "session_id": str(self._session_dir),
                "schema": SIDECAR_SCHEMA,
                "revision": self._revision,
                "updated_at": self._content_updated_at,
                "activity_only": True,
                "status": self._status,
                "activity": dict(self._activity) if self._activity else None,
                "warnings": sorted(getattr(self, "_warnings", set()))[:8],
                "annotation_status": [
                    {"status": status}
                    for status in sorted(
                        statuses.intersection({"pending", "running", "failed"})
                    )
                ],
            }

    def _publish(
        self,
        sections: Mapping[str, object] | None,
        stored: Mapping[str, object] | None,
        status: str,
    ) -> None:
        with self._lock:
            self._publish_locked(sections, stored, status)
        self._drain_publications()  # a rig's plain lock does not drain itself

    def _publish_locked(self, sections, stored, status, *, content=True) -> None:
        """Advance the revision and queue its publication under ``self._lock``.

        The write (fsync) and the emit run once the outermost hold of the
        lock is released (see ``live_summary_publication``).
        """
        session_dir = self._session_dir
        if session_dir is None:
            return
        if not content:
            if self._emit_callback is not None:
                self._queue_publication(
                    "activity",
                    session_dir,
                    self.activity_snapshot(),
                    self._emit_callback,
                )
            return
        names, canonical = self._name_index()
        display = _substitute_names(
            sections, names, canonical, include_attribution=True, content_first=True
        )
        self._display_source = dict(sections) if sections is not None else None
        self._status = status
        self._last_refresh = self._clock()
        self._revision += 1
        self._content_updated_at = time.time()
        revision, updated_at = self._revision, self._content_updated_at
        document = {
            "schema": SIDECAR_SCHEMA,
            "revision": revision,
            "updated_at": updated_at,
            "status": status,
            "sections": display,
            "stored_state": stored if stored is not None else {},
            # Running clocks are transient; reconnect gets current status only
            # from the matching resident scheduler, never from persisted history.
            "activity": None,
            "warnings": sorted(getattr(self, "_warnings", set())),
            "summary_gaps": list(getattr(self, "_summary_gaps", [])),
            "annotation_status": [
                {
                    "annotation_id": identity,
                    "revision": record["revision"],
                    "status": record["status"],
                }
                for identity, record in getattr(self, "_overlays", {}).items()
            ],
            "seed_sections": bounded_seed(display),
        }
        payload = {
            "session_id": str(session_dir),
            "schema": SIDECAR_SCHEMA,
            "revision": revision,
            "updated_at": updated_at,
            "status": status,
            "sections": display,
            "activity": dict(self._activity) if self._activity else None,
            "warnings": document["warnings"],
            "summary_gaps": document["summary_gaps"],
            "annotation_status": document["annotation_status"],
        }
        self._queue_publication(
            "content", session_dir, (document, payload), self._emit_callback
        )

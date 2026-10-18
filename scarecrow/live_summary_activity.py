"""Transition-only activity and atomic live-summary snapshots (no timer polling)."""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import tempfile
import time
from collections.abc import Mapping

from scarecrow.live_summary_child import completion_metadata
from scarecrow.live_summary_requests import SEED_FILENAME, bounded_seed
from scarecrow.live_summary_sections import _substitute_names
from scarecrow.live_summary_transport import (
    SummaryTransportCapacityError,
    capacity_error_payload,
    snapshot_parts,
)

log = logging.getLogger(__name__)
SIDECAR_SCHEMA = 2
SIDECAR_FILENAME = "live_summary.json"


class LiveSummaryActivityMixin:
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
            job = self._publish_locked(sections, stored, status)
        self._write_publication(job)

    def _publish_locked(self, sections, stored, status, *, content=True):
        """Advance the revision and build its publication under ``self._lock``.

        Returns the job for :meth:`_write_publication`, which the caller runs
        after releasing the lock: the fsyncs and the emit must not hold the
        lock that ``end()`` (and so Stop) needs.
        """
        session_dir = self._session_dir
        if session_dir is None:
            return None
        if not content:
            if self._emit_callback is not None:
                try:
                    self._emit_callback(self.activity_snapshot())
                except Exception:
                    log.warning("Live summary activity emit failed", exc_info=True)
            return None
        names, canonical = self._name_index()
        display = _substitute_names(
            sections, names, canonical, include_attribution=True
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
        return session_dir, document, payload, self._emit_callback

    def _write_publication(self, job) -> None:
        """Write and emit one built publication, outside ``self._lock``.

        Writers are serialized and in revision order: a publication built
        before a newer one that already landed is dropped, never written over
        it. One built before ``end()`` and not yet written is dropped too, so
        nothing lands in or is emitted for an ended session. Never takes
        ``self._lock`` (callers may hold it; the order is lock, then I/O).
        """
        if job is None:
            return
        io_lock = getattr(self, "_publish_io_lock", None)
        if io_lock is None:  # a rig that skipped __init__
            self._write_publication_serialized(job)
            return
        with io_lock:
            self._write_publication_serialized(job)

    def _write_publication_serialized(self, job) -> None:
        session_dir, document, payload, emit = job
        if getattr(self, "_session_dir", session_dir) != session_dir:
            return
        revision = document["revision"]
        last = getattr(self, "_written_publication", None)
        if last is not None and last[0] == session_dir and revision <= last[1]:
            return
        self._written_publication = (session_dir, revision)
        try:
            _write_sidecars(session_dir, document)
        except Exception:
            log.warning("Live summary sidecar write failed", exc_info=True)
            return
        if emit is None:
            return
        try:
            try:
                parts = snapshot_parts(payload)
            except SummaryTransportCapacityError:
                self._warnings.add("summary_transport_unavailable")
                log.warning("Live summary transport capacity exceeded")
                parts = [capacity_error_payload(payload)]
            for part in parts:
                emit(part)
        except Exception:
            log.warning("Live summary emit failed", exc_info=True)


def _write_sidecars(session_dir, document) -> None:
    """Atomically replace the sidecar, then its bounded seed hint."""
    fd, temporary = tempfile.mkstemp(
        dir=session_dir, prefix=".live_summary-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, session_dir / SIDECAR_FILENAME)
        # The full history may exceed the draft reader's legacy byte cap.
        # This independent bounded hint never replaces that history.
        seed_fd, seed_temp = tempfile.mkstemp(
            dir=session_dir, prefix=".live_seed-", suffix=".tmp"
        )
        try:
            with os.fdopen(seed_fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "schema": SIDECAR_SCHEMA,
                        "revision": document["revision"],
                        "sections": document["seed_sections"],
                    },
                    handle,
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(seed_temp, session_dir / SEED_FILENAME)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(seed_temp)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise

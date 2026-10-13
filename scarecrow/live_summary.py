"""Running, Notion-like live summary while a recording is in progress.

The capture executor owns one :class:`LiveSummaryScheduler` per runtime. It
tails ``transcript.jsonl`` on a timer thread, runs a transcript-only summary
(pass A, stored) and an annotation-aware rendering (pass B, displayed only) in
a low-priority spawn child, and atomically publishes the displayed sections to
``<session>/live_summary.json`` plus a ``live_summary`` bridge event. The
post-stop summary stays authoritative: no ``summary.md`` or summary versions,
and the child is SIGSTOPped whenever STT or detection is busy.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import signal
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from scarecrow.live_speaker_changes import active_ops, canonicalizer
from scarecrow.live_speaker_labels import LiveSpeakerState, fold, read_ops
from scarecrow.live_summary_activity import LiveSummaryActivityMixin
from scarecrow.live_summary_annotations import LiveSummaryAnnotationMixin
from scarecrow.live_summary_child import SpawnedChild
from scarecrow.live_summary_lifecycle import (
    DROP_RESUME_FAILED,
    DROP_SUSPEND_ABANDONED,
    LiveSummaryLifecycleMixin,
)
from scarecrow.live_summary_requests import LiveSummaryRequestMixin
from scarecrow.live_summary_roster import ATTRIBUTION_MAY_LAG, LiveSummaryRosterMixin
from scarecrow.live_summary_sections import (
    PASS_A_SYSTEM as PASS_A_SYSTEM,
)
from scarecrow.live_summary_sections import (
    PASS_A_SYSTEM_UNATTRIBUTED as PASS_A_SYSTEM_UNATTRIBUTED,
)
from scarecrow.live_summary_sections import (
    PASS_B_SYSTEM as PASS_B_SYSTEM,
)
from scarecrow.live_summary_sections import (
    _Line,
)
from scarecrow.live_summary_sections import (
    parse_sections as parse_sections,
)
from scarecrow.live_transcript_format import LiveTranscriptFormatMixin
from scarecrow.live_transcript_projection import project_document

log = logging.getLogger(__name__)

SIDECAR_FILENAME = "live_summary.json"
TRANSCRIPT_FILENAME = "transcript.jsonl"
SPEAKER_OPS_FILENAME = "speaker_ops.jsonl"

REFRESH_INTERVAL_SECONDS = 30.0
WORD_TRIGGER = 75
POLL_INTERVAL_SECONDS = 0.1
SUSPEND_ABANDON_SECONDS = 60.0
CHILD_JOB_TIMEOUT = 600.0
# The next pass waits twice the last pass's active (unsuspended) duration.
DUTY_FACTOR = 2.0
SIDECAR_SCHEMA = 2

STATUS_OK = "ok"
STATUS_INVALID_OUTPUT = "invalid_output"
STATUS_ANNOTATIONS_UNAVAILABLE = "annotations_unavailable"
STATUS_ATTRIBUTION_MAY_LAG = ATTRIBUTION_MAY_LAG
# Journal ops that can rename a speaker or move a summarized line to another one.
_NAME_OPS = frozenset({"label", "merge", "undo", "roster", "bind", "exclude"})
_REEMIT_OPS = _NAME_OPS | {"assign", "unsplit"}
_ANNOTATION_TYPES = frozenset({"note", "annotation_update", "annotation_delete"})
EmitCallback = Callable[[dict[str, object]], object]


def _is_automatic_library_name(info: Mapping) -> bool:
    """True for a roster name that came only from a high-tier voice-library match.

    The detector writes a ``detect`` op ``name`` only for a ``high`` tier library
    match of a cluster centroid, so a non-default, non-human, non-provisional
    speaker carries exactly that evidence. Human labels are handled separately and
    always override this name in the fold.
    """
    return (
        info.get("human") is not True
        and info.get("default") is False
        and bool(str(info.get("name", "")).strip())
    )


def _finite_elapsed(value: object) -> float:
    """Return a transcript event's elapsed seconds, or 0.0 when it is not a
    finite non-negative number (JSON allows NaN and Infinity; bool is an int)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    stamp = float(value)
    return stamp if math.isfinite(stamp) and stamp >= 0 else 0.0


class LiveSummaryScheduler(
    LiveSummaryLifecycleMixin,
    LiveSummaryRequestMixin,
    LiveSummaryAnnotationMixin,
    LiveSummaryActivityMixin,
    LiveTranscriptFormatMixin,
    LiveSummaryRosterMixin,
):
    """Own the live summary timer thread and its generation child.

    It tails the transcript, polls admission signals, and runs stored and
    annotation-aware summary passes in a low-priority child.
    """

    def __init__(
        self,
        *,
        gguf_path: Path | str,
        detector: object | None = None,
        transcriber: object | None = None,
        spawn_fn: Callable[[Path], object] | None = None,
        signal_fn: Callable[[int, int], object] | None = None,
        clock: Callable[[], float] = time.monotonic,
        refresh_interval: float = REFRESH_INTERVAL_SECONDS,
        word_trigger: int = WORD_TRIGGER,
        poll_interval: float = POLL_INTERVAL_SECONDS,
        suspend_limit: float = SUSPEND_ABANDON_SECONDS,
        child_timeout: float = CHILD_JOB_TIMEOUT,
        document_provider: Callable[[Path], object] | None = None,
        format_emit: EmitCallback | None = None,
    ) -> None:
        self._format_emit = format_emit
        self._document_provider = document_provider
        self._gguf_path = Path(gguf_path)
        self._detector = detector
        self._transcriber = transcriber
        self._spawn_fn = spawn_fn or SpawnedChild
        self._signal_fn = signal_fn or os.kill
        self._clock = clock
        self._refresh_interval = float(refresh_interval)
        self._word_trigger = int(word_trigger)
        self._poll_interval = float(poll_interval)
        self._suspend_limit = float(suspend_limit)
        self._child_timeout = float(child_timeout)
        self._lock = threading.RLock()
        self._reset_state()

    def _reset_state(self) -> None:
        """Clear every per-session field; a fresh object per recording."""
        self._reset_format()
        self.abandoned = self._abandoned_generation = 0
        self._generation = getattr(self, "_generation", 0) + 1
        self._activity = None
        self._activity_resume_phase = "inference"
        self._activity_clock = self._content_updated_at = 0.0
        self._revision = self._offset = self._line_index = 0
        self._pending_words = self._total_words = self._seen_ops = 0
        self._child_failed = self._child_stopped = self._in_flight = False
        self._abandoned_current = self._annotation_dirty = False
        self._session_dir = self._emit_callback = self._thread = self._worker = None
        self._child = self._stopped_since = None
        self._stored_state = self._display_source = self._annotated = None
        self._speaker_signature = None
        self._pending_lines, self._all_lines, self._entries = [], [], []
        self._annotation_events, self._speaker_ops = [], []
        self._included_entries = set()
        self._unavailable_kinds: set[str] = set()  # kinds the child rejected
        self._stop_event = threading.Event()
        self._status = STATUS_OK
        self._last_refresh = self._next_allowed = self._suspended_total = 0.0
        self._overlays = {}
        self._context_applied_signature = None
        self._context_applied_evidence_ids = ()
        self._context_applied_evidence_signature = None
        self._context_applied_speaker_map = {}
        self._context_failed_signature = None
        self._context_failed_evidence_signature = None
        self._context_failed_evidence_ids = ()
        self._context_rebase_job = None
        self._last_pass_a_name_map = None
        self._warnings = set()
        self._summary_gaps = []
        self._content_failures = 0
        self._reset_lifecycle()
        self._failure_anchor = None
        self._last_rejection, self._rejection_streak = None, 0
        self._projection_signature = None
        self._projection_speakers = {}
        self._projection_parents = {}
        self._projection_ready = True
        self._projection_retry_at = 0.0

    @property
    def revision(self) -> int:
        """Revision of the last published sidecar (0 before the first)."""
        with self._lock:
            return self._revision

    def begin(self, session_dir: Path | str, emit: EmitCallback | None = None) -> None:
        """Start tailing ``session_dir``; ``emit`` gets each published payload."""
        self.end()
        directory = Path(session_dir)
        with self._lock:
            self._reset_state()
            self._session_dir = directory
            self._emit_callback = emit
            self._last_refresh = self._clock()
            self._seed_speaker_ops(directory)
            self._begin_format_cache()
            thread = threading.Thread(
                target=self._run, name="live-summary", daemon=True
            )
            self._thread = thread
        thread.start()

    def end(self) -> None:
        """Kill the child and stop the timer; stop and discard both call it.

        Never writes ``summary.md`` or summary versions, and never raises.
        """
        try:
            self._stop_event.set()
            with self._lock:
                self._set_activity(None)
                self._generation += 1
                self._session_epoch += 1
                self._job_id += 1
                self._job_kind = None
                child, self._child = self._child, None
                thread, worker = self._thread, self._worker
                self._thread = self._worker = None
                self._session_dir = None
                self._display_source = None
                self._stored_state = None
                self._in_flight = False
                self._abandoned_current = False
                self._abandoned_generation = 0
            if child is not None:
                with contextlib.suppress(Exception):
                    self._signal_fn(child.pid, signal.SIGKILL)  # works while stopped
                with contextlib.suppress(Exception):
                    child.close()
            for handle in (thread, worker):
                if handle is not None and handle is not threading.current_thread():
                    handle.join(2.0)
        except Exception:
            log.warning("Live summary teardown failed", exc_info=True)

    def _seed_speaker_ops(self, session_dir: Path) -> None:
        ops, _ = read_ops(session_dir)
        try:
            stat = (session_dir / SPEAKER_OPS_FILENAME).stat()
            signature: tuple[int, int] | None = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            signature = None
        self._speaker_ops, self._seen_ops = ops, len(ops)
        self._speaker_signature = signature

    def _run(self) -> None:
        while not self._stop_event.wait(self._poll_interval):
            for step in (
                self._read_transcript,
                self._poll_speaker_ops,
                self._poll_effective_document,
                self._poll_admission,
                self._maybe_start_refresh,
            ):
                try:
                    step()
                except Exception:
                    log.warning("Live summary poll step failed", exc_info=True)

    def _read_transcript(self) -> None:
        with self._lock:
            session_dir, offset = self._session_dir, self._offset
            generation = self._generation
        if session_dir is None:
            return
        try:
            with open(session_dir / TRANSCRIPT_FILENAME, "rb") as handle:
                handle.seek(offset)
                data = handle.read()
        except OSError:
            return
        if (end := data.rfind(b"\n") + 1) == 0:
            return
        with self._lock:
            if self._session_dir != session_dir or self._generation != generation:
                return
            self._offset = offset + end
            line_index = self._line_index
            for raw_line in data[:end].splitlines():
                index = line_index
                line_index += 1
                try:
                    event = json.loads(raw_line.strip() or "null")
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(event, dict):
                    continue
                event_type = event.get("type")
                if event_type == "transcript" and isinstance(event.get("text"), str):
                    text = event["text"]
                    source = str(event.get("source", "mic"))
                    entry_id = f"line_{index}"
                    elapsed = event.get("elapsed")
                    stamp = _finite_elapsed(elapsed)
                    line = _Line(entry_id, source, text, stamp)
                    self._entries.append((entry_id, source))
                    self._all_lines.append(line)
                    self._invalidate_format_windows()
                    if text.strip() and self._document_provider is None:
                        self._pending_lines.append(line)
                        count = len(text.split())
                        self._pending_words += count
                        self._total_words += count
                elif event_type in _ANNOTATION_TYPES:
                    self._annotation_events.append(event)
                    self._annotation_dirty = True
            self._line_index = line_index

    def _poll_speaker_ops(self) -> None:
        with self._lock:
            session_dir = self._session_dir
        if session_dir is None:
            return
        path = session_dir / SPEAKER_OPS_FILENAME
        try:
            stat = path.stat()
            signature: tuple[int, int] | None = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            signature = None
        with self._lock:
            if signature == self._speaker_signature:
                return
            self._speaker_signature = signature
        ops, _ = read_ops(session_dir)
        with self._lock:
            new_ops, self._seen_ops = ops[self._seen_ops :], len(ops)
            self._note_roster_history(new_ops, ops)  # against the journal still held
            self._speaker_ops = ops
            if any(op.get("op") in {"exclude", "undo"} for op in new_ops):
                self._refilter_pending(ops)
            self._invalidate_format_windows()
            included = set(self._included_entries)
            # History keeps its original evidence. Reassignment is a persistent
            # warning until the authoritative post-stop summary replaces it.
            reassigned_history = any(
                op.get("op") in {"assign", "unsplit"}
                and (
                    str(op.get("entry_id")) in included
                    or any(
                        self._projection_parents.get(eid) == str(op.get("entry_id"))
                        for eid in included
                    )
                )
                for op in new_ops
            )
            if reassigned_history:
                self._warnings.add(STATUS_ATTRIBUTION_MAY_LAG)
                if self._stored_state is not None:
                    self._annotation_dirty = True
            if self._stored_state is not None and any(
                op.get("op") in _NAME_OPS
                or (op.get("op") == "detect" and op.get("name"))
                for op in new_ops
            ):
                self._annotation_dirty = True
        if any(op.get("op") in _REEMIT_OPS for op in new_ops):
            self._reemit_with_names()

    def _reemit_with_names(self) -> None:
        with self._lock:
            source, stored = self._display_source, self._stored_state
        if source is not None and stored is not None:
            self._publish(source, stored, self._composed_status())

    def _busy(self) -> bool:
        if self._detector is not None:
            try:
                if self._detector.busy():
                    return True
            except Exception:
                log.debug("Live summary detector probe failed", exc_info=True)
        if self._transcriber is not None:
            try:
                return self._transcriber.pending_batches() > 0
            except Exception:
                log.debug("Live summary transcriber probe failed", exc_info=True)
        return False

    def _poll_admission(self) -> None:
        with self._lock:
            self._poll_admission_locked()

    def _poll_admission_locked(self) -> None:
        with self._lock:
            child = self._child
            in_flight = self._in_flight
            stopped = self._child_stopped
            stopped_since = self._stopped_since
            abandoned = self._abandoned_current
            generation, session_dir = self._generation, self._session_dir
        if child is None or session_dir is None:
            return
        if not in_flight:
            # A child stopped while idle is resumed once STT and detection are
            # quiet, so its idle stop never counts against the next refresh.
            if stopped and not self._busy():
                self._resume(child, stopped_since)
            return
        expired = (
            stopped
            and stopped_since is not None
            and (self._clock() - stopped_since > self._suspend_limit)
        )
        if stopped:
            if expired and not abandoned:
                with self._lock:
                    self.abandoned += 1
                    self._abandoned_generation = generation
                    self._abandoned_current = True
                log.warning(
                    "Live summary refresh suspended over %.1fs; abandoned",
                    self._suspend_limit,
                )
                # Resuming would let the abandoned generation compete with STT,
                # so the child is killed; the next refresh spawns a fresh one.
                self._set_activity(None)
                self._drop_child(child, reason=DROP_SUSPEND_ABANDONED)
            elif not self._busy():
                self._resume(child, stopped_since)
        elif self._busy() and not abandoned:
            with self._lock:
                if self._child is child and self._signal(child.pid, signal.SIGSTOP):
                    self._child_stopped, self._stopped_since = True, self._clock()
                    self._set_activity("yielding")

    def _resume(self, child, stopped_since: float | None) -> None:
        """Resume and bank suspension only after the child accepted SIGCONT."""
        with self._lock:
            if self._child is not child or self._stopped_since != stopped_since:
                return
            if not self._signal(child.pid, signal.SIGCONT):
                self._set_activity(None)
                self._drop_child(child, reason=DROP_RESUME_FAILED)
                return
            if stopped_since is not None:
                self._suspended_total += self._clock() - stopped_since
            self._child_stopped, self._stopped_since = False, None
            if self._in_flight:
                self._set_activity(self._activity_resume_phase)

    def _suspended_now(self) -> float:
        """Banked suspended seconds plus any open suspension (lock held)."""
        open_stop = self._stopped_since
        return self._suspended_total + (
            self._clock() - open_stop if open_stop is not None else 0.0
        )

    def _signal(self, pid: int, sig: int) -> bool:
        try:
            self._signal_fn(pid, sig)
            return True
        except Exception:
            log.debug("Live summary signal %s to %s failed", sig, pid, exc_info=True)
            return False

    def _trigger_ready(self) -> bool:
        with self._lock:
            if not self._projection_ready:
                return False
            if self._child_failed:
                return self._annotation_dirty
            stored = self._stored_state
            pending = bool(self._pending_lines)
            if stored is None and not pending and not self._annotation_dirty:
                return False
            if self._clock() < self._next_allowed:
                return False
            if (
                pending
                and "summary" not in self._unavailable_kinds
                and (
                    self._pending_words >= self._word_trigger
                    or self._clock() - self._last_refresh >= self._refresh_interval
                )
            ):
                return True
            return self._annotation_dirty

    def _maybe_start_refresh(self) -> None:
        with self._lock:
            self._format_reconcile()
            if self._in_flight:
                return
            candidate = self._format_candidate()
            summary_due = self._trigger_ready()
            if candidate is not None and (self._format_slot or not summary_due):
                if not self._busy():
                    self._start_format(candidate)
                elif (
                    self._activity is None
                    or self._activity["reason"] != "transcript_punctuation"
                ):
                    self._set_activity("yielding", reason="transcript_punctuation")
                return
            if not summary_due:
                return
            reason = (
                "updated_notes_tasks" if self._annotation_dirty else "new_conversation"
            )
            if self._busy():
                if self._activity is None or self._activity["reason"] != reason:
                    self._set_activity("yielding", reason=reason)
                return
            self._in_flight = True
            self._job_kind = "summary"
            self._job_id += 1
            self._generation += 1
            generation = self._generation
            self._set_activity("preparing", reason=reason)
        worker = threading.Thread(
            target=self._execute_refresh, args=(generation,), daemon=True
        )
        with self._lock:
            self._worker = worker
        worker.start()

    def _execute_refresh(self, generation: int) -> None:
        with self._lock:
            if not self._valid_generation(generation):
                return
            started, suspended = self._clock(), self._suspended_now()
        try:
            self._refresh_once(generation)
        except Exception:
            log.warning("Live summary refresh failed", exc_info=True)
        finally:
            with self._lock:
                ended = self._clock()
                active = (ended - started) - (self._suspended_now() - suspended)
                if self._generation == generation:
                    self._format_slot = True
                    self._job_kind = None
                    self._next_allowed = max(
                        self._next_allowed, ended + DUTY_FACTOR * max(0.0, active)
                    )
                    self._set_activity(None)
                    self._in_flight = False
                    self._abandoned_current = False
                    self._abandoned_generation = 0

    def _refresh_once(self, generation: int) -> None:
        with self._lock:
            if not self._valid_generation(generation) or not self._projection_ready:
                return
            stored, pending = self._stored_state, list(self._pending_lines)
            if "summary" in self._unavailable_kinds:
                pending = []  # notes and context still run on the kept child
        if pending and not self._run_pass_a(generation, stored, pending):
            # Reconcile edits/deletes even when conversation coverage failed.
            self._update_display(generation)
            return
        self._update_display(generation)

    def _poll_effective_document(self) -> None:
        """Refresh only on source/human journal changes; never read model data."""
        if self._document_provider is None or self._session_dir is None:
            return
        directory, generation = self._session_dir, self._generation
        if self._clock() < self._projection_retry_at:
            return

        def signature_for():
            signature = []
            for name in (
                TRANSCRIPT_FILENAME,
                SPEAKER_OPS_FILENAME,
                "recording_document.json",
            ):
                try:
                    stat = (directory / name).stat()
                    signature.append((stat.st_mtime_ns, stat.st_size))
                except OSError:
                    signature.append(None)
            return tuple(signature)

        signature = signature_for()
        if signature == self._projection_signature:
            return
        try:
            with (directory / TRANSCRIPT_FILENAME).open("rb") as handle:
                if handle.seek(0, 2):
                    handle.seek(-1, 2)
                    if handle.read(1) != b"\n":
                        raise ValueError("incomplete transcript tail")
            document = self._document_provider(directory)
            projection = project_document(document, list(self._speaker_ops))
            if signature_for() != signature:
                raise ValueError("effective snapshot changed while reading")
        except Exception:
            # A conflict/partial snapshot is a deferral, never a poison batch.
            with self._lock:
                if directory != self._session_dir or generation != self._generation:
                    return
                self._projection_ready = False
                self._projection_retry_at = self._clock() + 1.0
                if "transcript_projection_unavailable" not in self._warnings:
                    self._warnings.add("transcript_projection_unavailable")
                    self._set_activity("yielding", reason="speaker_changes")
            return
        with self._lock:
            if directory != self._session_dir or generation != self._generation:
                return
            previous = {line.entry_id: line for line in self._all_lines}
            current = {line.entry_id: line for line in projection.lines}
            if any(
                current.get(eid) != previous.get(eid) for eid in self._included_entries
            ):
                self._warnings.add(STATUS_ATTRIBUTION_MAY_LAG)
            self._all_lines = list(projection.lines)
            self._invalidate_format_windows()
            self._entries = [(line.entry_id, line.source) for line in projection.lines]
            self._projection_speakers = projection.speakers
            self._projection_parents = projection.parents
            self._pending_lines = [
                line
                for line in projection.lines
                if line.entry_id not in self._included_entries
            ]
            self._pending_words = sum(
                len(line.text.split()) for line in self._pending_lines
            )
            self._total_words = sum(len(line.text.split()) for line in projection.lines)
            self._projection_signature, self._projection_ready = signature, True
            self._projection_retry_at = 0.0
            if "transcript_projection_unavailable" in self._warnings:
                self._warnings.discard("transcript_projection_unavailable")
                if not self._in_flight:
                    self._set_activity(None)

    def _child_handle(self, kind: str | None = None) -> object | None:
        with self._lock:
            if kind in self._unavailable_kinds:
                return None
            if self._child is not None:
                return self._child
            if self._child_failed or self._session_dir is None:
                return None
            generation = self._generation
        try:
            child = self._spawn_fn(self._gguf_path)
        except Exception:
            log.warning("Live summary child did not start", exc_info=True)
            with self._lock:
                if self._valid_generation(generation):
                    self._child_failed = True
            return None
        with self._lock:
            if not self._valid_generation(generation):
                with contextlib.suppress(Exception):
                    child.close()
                return None
            self._child = child
        return child

    def _publish_stored(
        self,
        status: str,
        generation: int | None = None,
        projection: str | None = None,
    ) -> None:
        """Publish the stored pass A sections under a non-ok status."""
        with self._lock:
            if generation is not None and not self._valid_generation(generation):
                return
            stored = self._stored_state
            from scarecrow.live_summary_annotations import compose

            self._publish(compose(stored, self._overlays), stored, status)

    def _fold(self, ops, entries) -> LiveSpeakerState:
        try:
            return fold(ops, entries)
        except Exception:
            log.warning("Live summary speaker fold failed", exc_info=True)
            return LiveSpeakerState(speakers={}, assignments={})

    def _speaker_ids(self) -> dict[str, str]:
        with self._lock:
            entries, ops = list(self._entries), list(self._speaker_ops)
        if self._document_provider is not None:
            return dict(self._projection_speakers)
        state = self._fold(ops, entries)
        return {eid: str(state.assignments.get(eid, "unknown")) for eid, _ in entries}

    def _name_index(self) -> tuple[dict[str, str], Callable[[str], str]]:
        with self._lock:
            entries, ops = list(self._entries), list(self._speaker_ops)
        state = self._fold(ops, entries)
        names = {
            str(sid): str(info.get("name", sid))
            for sid, info in state.speakers.items()
            if isinstance(info, Mapping)
            and info.get("provisional") is not True
            and (info.get("human") is True or _is_automatic_library_name(info))
        }
        return names, canonicalizer(active_ops(ops))

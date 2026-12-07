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
from collections.abc import Callable
from pathlib import Path

from scarecrow import session_layout as layout
from scarecrow.live_speaker_labels import LiveSpeakerState, fold, read_ops
from scarecrow.live_summary_activity import LiveSummaryActivityMixin
from scarecrow.live_summary_agenda import LiveSummaryAgendaMixin
from scarecrow.live_summary_annotations import LiveSummaryAnnotationMixin
from scarecrow.live_summary_child import SpawnedChild
from scarecrow.live_summary_lifecycle import (
    LiveSummaryLifecycleMixin,
)
from scarecrow.live_summary_prior import LiveSummaryPriorMixin
from scarecrow.live_summary_publication import DRAIN_TIMEOUT_SECONDS, emit_bounded
from scarecrow.live_summary_requests import LiveSummaryRequestMixin
from scarecrow.live_summary_roster import ATTRIBUTION_MAY_LAG, LiveSummaryRosterMixin
from scarecrow.live_summary_scheduling import LiveSummarySchedulingMixin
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
from scarecrow.live_transcript_projection import project_document, span_duration
from scarecrow.meeting_types import (
    MEETING_TYPES,
    meeting_type_from_events,
    summary_policy,
)
from scarecrow.transcript_words import normalize_words

log = logging.getLogger(__name__)

# Name aliases kept for test imports; source code routes paths through
# session_layout so a state-directory move needs no change here.
SIDECAR_FILENAME = layout.LIVE_SUMMARY.name
TRANSCRIPT_FILENAME = "transcript.jsonl"
SPEAKER_OPS_FILENAME = layout.SPEAKER_OPS.name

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


def _finite_elapsed(value: object) -> float:
    """Return a transcript event's elapsed seconds, or 0.0 when it is not a
    finite non-negative number (JSON allows NaN and Infinity; bool is an int)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    stamp = float(value)
    return stamp if math.isfinite(stamp) and stamp >= 0 else 0.0


def _initial_meeting_type(session_dir: Path) -> str:
    """Read only the durable first start event; missing legacy data is General."""
    try:
        with (session_dir / TRANSCRIPT_FILENAME).open("rb") as handle:
            raw = handle.readline(65537)
        if len(raw) > 65536:
            return "general"
        event = json.loads(raw)
    except (OSError, ValueError):
        return "general"
    return meeting_type_from_events([event])


class LiveSummaryScheduler(
    LiveSummarySchedulingMixin,
    LiveSummaryLifecycleMixin,
    LiveSummaryRequestMixin,
    LiveSummaryAnnotationMixin,
    LiveSummaryActivityMixin,
    LiveTranscriptFormatMixin,
    LiveSummaryRosterMixin,
    LiveSummaryPriorMixin,
    LiveSummaryAgendaMixin,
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
        self._init_publication()  # self._lock, the outbox and its drain lock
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
        self._meeting_type = "general"
        self._child = self._stopped_since = None
        self._stored_state = self._display_source = self._annotated = None
        self._speaker_signature = None
        self._pending_lines, self._all_lines, self._entries = [], [], []
        self._annotation_events, self._speaker_ops = [], []
        self._included_entries = set()
        self._unavailable_kinds: set[str] = set()  # kinds the child rejected
        self._stop_event = threading.Event()
        self._written_publication = None  # (session_dir, revision) on disk
        self._publication_token = object()  # end() revokes it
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
        self._reset_prior()
        self._reset_agenda()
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

    def _meeting_system_prompt(
        self, system: str, meeting_type: str | None = None
    ) -> str:
        policy = summary_policy(
            self._meeting_type if meeting_type is None else meeting_type
        )
        return self._with_prior(
            system + "\n\nMeeting type summary priorities:\n" + policy
            if policy
            else system
        )

    def begin(self, session_dir: Path | str, emit: EmitCallback | None = None) -> None:
        """Start tailing ``session_dir``; ``emit`` gets each published payload."""
        self.end()
        directory = Path(session_dir)
        meeting_type = _initial_meeting_type(directory)
        with self._lock:
            self._reset_state()
            self._session_dir = directory
            self._meeting_type = meeting_type
            self._emit_callback = emit
            self._last_refresh = self._clock()
            self._seed_speaker_ops(directory)
            self._begin_format_cache()
            # The thread keeps this session's stop event: a thread that outlives
            # end()'s join must not adopt the next session's fresh event.
            thread = threading.Thread(
                target=self._run,
                args=(self._stop_event,),
                name="live-summary",
                daemon=True,
            )
            self._thread = thread
        thread.start()

    def end(self) -> None:
        """Kill the child and stop the timer; stop and discard both call it.

        Never writes ``summary.md`` or summary versions, and never raises.
        """
        try:
            # First: nothing queued or in flight lands or emits after end().
            deadline = time.monotonic() + DRAIN_TIMEOUT_SECONDS
            self._revoke_publications(deadline)
            self._stop_event.set()
            with self._lock:
                self._set_activity(None)
                emit, cleared = self._emit_callback, self.activity_snapshot()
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
            if emit is not None and cleared is not None:
                emit_bounded(emit, cleared, deadline)  # the cleared activity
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
            stat = layout.SPEAKER_OPS.at(session_dir).stat()
            signature: tuple[int, int] | None = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            signature = None
        self._speaker_ops, self._seen_ops = ops, len(ops)
        self._speaker_signature = signature

    def _run(self, stop: threading.Event | None = None) -> None:
        stop = self._stop_event if stop is None else stop
        while not stop.wait(self._poll_interval):
            for step in (
                self._read_transcript,
                self._poll_speaker_ops,
                self._poll_effective_document,
                self._poll_admission,
                self._poll_prior_context,
                self._maybe_start_refresh,
            ):
                if stop.is_set():
                    return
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
                    raw_words = event.get("words")
                    spans = (
                        normalize_words(raw_words)
                        if isinstance(raw_words, (list, tuple))
                        else None
                    )
                    duration = span_duration(spans or ())
                    line = _Line(entry_id, source, text, stamp, duration=duration)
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
                elif event_type == "meeting_type":
                    raw_type = event.get("meeting_type")
                    if isinstance(raw_type, str):
                        normalized = raw_type.strip().lower()
                        if normalized in MEETING_TYPES:
                            self._meeting_type = normalized
            self._line_index = line_index

    def _poll_speaker_ops(self) -> None:
        with self._lock:
            session_dir = self._session_dir
        if session_dir is None:
            return
        path = layout.SPEAKER_OPS.at(session_dir)
        try:
            stat = path.stat()
            signature: tuple[int, int] | None = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            signature = None
        with self._lock:
            if self._session_dir is not session_dir:
                return
            if signature == self._speaker_signature:
                return
            self._speaker_signature = signature
        ops, _ = read_ops(session_dir)
        with self._lock:
            # A slow read must not land in the next session's speaker state.
            if self._session_dir is not session_dir:
                return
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
            for path in (
                directory / TRANSCRIPT_FILENAME,
                layout.SPEAKER_OPS.at(directory),
                layout.RECORDING_DOCUMENT.at(directory),
            ):
                try:
                    stat = path.stat()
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
            projection = project_document(
                document, list(self._speaker_ops), session_dir=directory
            )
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
            if kind == "agenda" and self._agenda_unavailable:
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

    def _fold(self, ops, entries) -> LiveSpeakerState:
        try:
            with self._lock:
                session_dir = self._session_dir
            if session_dir is None:
                return fold(ops, entries)
            from scarecrow.live_speaker_journal_view import session_fold

            return session_fold(session_dir, ops, entries)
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

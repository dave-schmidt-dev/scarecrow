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
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from scarecrow.annotations import active_annotations
from scarecrow.live_speaker_labels import LiveSpeakerState, fold, read_ops
from scarecrow.live_summary_child import SpawnedChild
from scarecrow.live_summary_sections import (
    PASS_A_REWRITE_SYSTEM,
    PASS_A_SYSTEM,
    PASS_B_SYSTEM,
    _build_pass_a_prompt,
    _build_pass_b_prompt,
    _Line,
    _substitute_names,
    append_new_items,
    merge_added,
    parse_new_items,
    parse_sections,
    stamp_sections,
)

log = logging.getLogger(__name__)

SIDECAR_FILENAME = "live_summary.json"
TRANSCRIPT_FILENAME = "transcript.jsonl"
SPEAKER_OPS_FILENAME = "speaker_ops.jsonl"

REFRESH_INTERVAL_SECONDS = 30.0
WORD_TRIGGER = 75
POLL_INTERVAL_SECONDS = 0.1
SUSPEND_ABANDON_SECONDS = 60.0
MAX_REBUILD_WORDS = 8000
CHILD_JOB_TIMEOUT = 600.0
# The next pass waits twice the last pass's active (unsuspended) duration.
DUTY_FACTOR = 2.0
SIDECAR_SCHEMA = 2

STATUS_OK = "ok"
STATUS_INVALID_OUTPUT = "invalid_output"
STATUS_ANNOTATIONS_UNAVAILABLE = "annotations_unavailable"
STATUS_ATTRIBUTION_MAY_LAG = "attribution_may_lag"
_ANNOTATION_TYPES = frozenset({"note", "annotation_update", "annotation_delete"})
EmitCallback = Callable[[dict[str, object]], object]


def _finite_elapsed(value: object) -> float:
    """Return a transcript event's elapsed seconds, or 0.0 when it is not a
    finite non-negative number (JSON allows NaN and Infinity; bool is an int)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    stamp = float(value)
    return stamp if math.isfinite(stamp) and stamp >= 0 else 0.0


class LiveSummaryScheduler:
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
        max_rebuild_words: int = MAX_REBUILD_WORDS,
        child_timeout: float = CHILD_JOB_TIMEOUT,
    ) -> None:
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
        self._max_rebuild_words = int(max_rebuild_words)
        self._child_timeout = float(child_timeout)
        self._lock = threading.RLock()
        self._reset_state()

    def _reset_state(self) -> None:
        """Clear every per-session field; a fresh object per recording."""
        self.abandoned = self._generation = self._abandoned_generation = 0
        self._revision = self._offset = self._line_index = 0
        self._pending_words = self._total_words = self._seen_ops = 0
        self._child_failed = self._child_stopped = self._in_flight = False
        self._abandoned_current = self._annotation_dirty = self._pass_a_stale = False
        self._session_dir = self._emit_callback = self._thread = self._worker = None
        self._child = self._stopped_since = None
        self._stored_state = self._display_source = self._annotated = None
        self._speaker_signature = None
        self._pending_lines, self._all_lines, self._entries = [], [], []
        self._annotation_events, self._speaker_ops = [], []
        self._included_entries = set()
        self._stop_event = threading.Event()
        self._status = STATUS_OK
        self._last_refresh = self._next_allowed = self._suspended_total = 0.0
        self._annotations_seen = "[]"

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
                    if text.strip():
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
            self._speaker_ops = ops
            included = set(self._included_entries)
            # A human reassignment or rejoin of an included line changes who
            # said what, so the stored summary is rewritten; automatic detect
            # and split ops never are.
            if any(
                op.get("op") in {"assign", "unsplit"}
                and str(op.get("entry_id")) in included
                for op in new_ops
            ):
                self._pass_a_stale = True
        if any(op.get("op") in {"label", "merge"} for op in new_ops):
            self._reemit_with_names()

    def _reemit_with_names(self) -> None:
        with self._lock:
            source, stored, status = (
                self._display_source,
                self._stored_state,
                self._status,
            )
        if source is not None and stored is not None:
            self._publish(source, stored, status)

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
                self._drop_child(child)
            elif not self._busy():
                self._resume(child, stopped_since)
        elif self._busy() and not abandoned:
            self._signal(child.pid, signal.SIGSTOP)
            with self._lock:
                self._child_stopped, self._stopped_since = True, self._clock()

    def _resume(self, child, stopped_since: float | None) -> None:
        """SIGCONT ``child`` and bank its suspension, unless it was dropped."""
        with self._lock:
            if self._child is not child or self._stopped_since != stopped_since:
                return
            if stopped_since is not None:
                self._suspended_total += self._clock() - stopped_since
            self._child_stopped, self._stopped_since = False, None
        self._signal(child.pid, signal.SIGCONT)

    def _suspended_now(self) -> float:
        """Banked suspended seconds plus any open suspension (lock held)."""
        open_stop = self._stopped_since
        return self._suspended_total + (
            self._clock() - open_stop if open_stop is not None else 0.0
        )

    def _drop_child(self, child) -> None:
        """Kill and forget ``child`` so the next refresh spawns a fresh one.

        Used after an abandoned suspension and after a failed exchange, where a
        late reply could otherwise be read as the answer to the next request.
        """
        with self._lock:
            if self._child is not child:
                return
            self._child = None
            if self._stopped_since is not None:
                self._suspended_total += self._clock() - self._stopped_since
            self._child_stopped, self._stopped_since = False, None
        self._signal(child.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            child.close()

    def _signal(self, pid: int, sig: int) -> None:
        try:
            self._signal_fn(pid, sig)
        except Exception:
            log.debug("Live summary signal %s to %s failed", sig, pid, exc_info=True)

    def _trigger_ready(self) -> bool:
        with self._lock:
            stored = self._stored_state
            pending = bool(self._pending_lines)
            if stored is None and not pending:
                self._annotation_dirty = False
                return False
            if self._clock() < self._next_allowed:
                return False
            if pending and (
                self._pending_words >= self._word_trigger
                or self._clock() - self._last_refresh >= self._refresh_interval
            ):
                return True
            return self._annotation_dirty and stored is not None

    def _maybe_start_refresh(self) -> None:
        with self._lock:
            if self._in_flight or self._busy() or not self._trigger_ready():
                return
            self._in_flight = True
            self._generation += 1
            generation = self._generation
        worker = threading.Thread(
            target=self._execute_refresh, args=(generation,), daemon=True
        )
        with self._lock:
            self._worker = worker
        worker.start()

    def _execute_refresh(self, generation: int) -> None:
        with self._lock:
            started, suspended = self._clock(), self._suspended_now()
        try:
            self._refresh_once(generation)
        except Exception:
            log.warning("Live summary refresh failed", exc_info=True)
        finally:
            with self._lock:
                ended = self._clock()
                active = (ended - started) - (self._suspended_now() - suspended)
                self._next_allowed = ended + DUTY_FACTOR * max(0.0, active)
                if self._generation == generation:
                    self._in_flight = False
                    self._abandoned_current = False
                    self._abandoned_generation = 0

    def _refresh_once(self, generation: int) -> None:
        with self._lock:
            stored = self._stored_state
            pending = list(self._pending_lines)
            stale = self._pass_a_stale
            lag = stale and self._total_words > self._max_rebuild_words
            self._pass_a_stale = False
            all_lines = list(self._all_lines)
        rewrite = stale and not lag
        if rewrite:
            if not self._run_pass_a(generation, stored, all_lines, rewrite=True):
                return
        elif pending:
            if not self._run_pass_a(generation, stored, pending, rewrite=False):
                return
        elif stored is None:
            with self._lock:
                self._annotation_dirty = False
            return
        self._update_display(generation, rewrote=rewrite, lag=lag)

    def _update_display(self, generation: int, *, rewrote: bool, lag: bool) -> None:
        """Publish the display; pass B runs only when annotations changed.

        With no active annotations the display is the stored state. Items that
        pass A appended were already merged into an existing pass B display.
        """
        with self._lock:
            stored, display = self._stored_state, self._annotated
            events, seen = list(self._annotation_events), self._annotations_seen
        if stored is None or self._abandoned_generation == generation:
            return
        try:
            annotations = active_annotations(events)
        except Exception:
            log.warning("Live summary annotation projection failed", exc_info=True)
            annotations = []
        projection = json.dumps(annotations, sort_keys=True, ensure_ascii=False)
        status = STATUS_ATTRIBUTION_MAY_LAG if lag else STATUS_OK
        if not annotations:
            with self._lock:
                self._annotations_seen, self._annotated = projection, None
            self._publish(stored, stored, status)
        elif rewrote or projection != seen or display is None:
            self._run_pass_b(generation, annotations, projection, status)
        else:
            self._publish(display, stored, status)

    def _child_handle(self) -> object | None:
        with self._lock:
            if self._child is not None:
                return self._child
            if self._child_failed or self._session_dir is None:
                return None
        try:
            child = self._spawn_fn(self._gguf_path)
        except Exception:
            log.warning("Live summary child did not start", exc_info=True)
            with self._lock:
                self._child_failed = True
            return None
        with self._lock:
            if self._session_dir is None:
                with contextlib.suppress(Exception):
                    child.close()
                return None
            self._child = child
        return child

    def _publish_stored(self, status: str) -> None:
        """Publish the stored pass A sections under a non-ok status."""
        with self._lock:
            stored = self._stored_state
        self._publish(stored, stored, status)

    def _run_pass_a(
        self,
        generation: int,
        state: Mapping[str, object] | None,
        lines: Sequence[_Line],
        *,
        rewrite: bool,
    ) -> bool:
        child = self._child_handle()
        if child is None:
            self._publish_stored(STATUS_INVALID_OUTPUT)
            return False
        system = PASS_A_REWRITE_SYSTEM if rewrite else PASS_A_SYSTEM
        prompt = _build_pass_a_prompt(
            state, lines, self._speaker_ids(), rewrite=rewrite
        )
        try:
            raw = child.generate(system, prompt, timeout=self._child_timeout)
        except Exception as exc:
            self._drop_child(child)
            if self._abandoned_generation != generation:
                log.warning("Live summary pass A failed: %s", exc)
                self._publish_stored(STATUS_INVALID_OUTPUT)
            return False
        if self._abandoned_generation == generation:
            log.info("Discarding abandoned live summary pass A result")
            return False
        parsed = parse_sections(raw) if rewrite else parse_new_items(raw)
        if parsed is None:
            log.warning("Live summary pass A returned invalid output")
            self._publish_stored(STATUS_INVALID_OUTPUT)
            return False
        sent = {line.entry_id for line in lines}
        with self._lock:
            if rewrite:
                fallback = lines[-1].elapsed if lines else 0.0
                self._stored_state = stamp_sections(
                    parsed, self._stored_state, fallback
                )
            else:
                batch_t = lines[0].elapsed if lines else 0.0
                self._stored_state, added = append_new_items(
                    self._stored_state, parsed, batch_t
                )
                if self._annotated is not None:
                    self._annotated = merge_added(self._annotated, added)
            self._included_entries |= sent
            # Lines read while the model ran stay pending for the next pass.
            self._pending_lines = [
                line for line in self._pending_lines if line.entry_id not in sent
            ]
            self._pending_words = sum(
                len(line.text.split()) for line in self._pending_lines
            )
        return True

    def _run_pass_b(
        self,
        generation: int,
        annotations: list[Mapping[str, object]],
        projection: str,
        status: str,
    ) -> None:
        with self._lock:
            stored = self._stored_state
            fallback = self._all_lines[-1].elapsed if self._all_lines else 0.0
        if stored is None or (self._abandoned_generation == generation):
            return
        with self._lock:
            # Cleared until this pass succeeds, so any failure retries pass B.
            self._annotated = None
        child = self._child_handle()
        if child is None:
            self._publish_stored(STATUS_ANNOTATIONS_UNAVAILABLE)
            return
        prompt = _build_pass_b_prompt(stored, annotations)
        try:
            raw = child.generate(PASS_B_SYSTEM, prompt, timeout=self._child_timeout)
        except Exception as exc:
            self._drop_child(child)
            if self._abandoned_generation != generation:
                log.warning("Live summary pass B failed: %s", exc)
                self._publish_stored(STATUS_ANNOTATIONS_UNAVAILABLE)
            return
        if self._abandoned_generation == generation:
            log.info("Discarding abandoned live summary pass B result")
            return
        parsed = parse_sections(raw)
        if parsed is None:
            log.warning("Live summary pass B returned invalid output")
            self._publish_stored(STATUS_ANNOTATIONS_UNAVAILABLE)
            return
        display = stamp_sections(parsed, stored, fallback)
        with self._lock:
            self._annotations_seen, self._annotated = projection, display
        self._publish(display, stored, status)

    def _fold(self, ops, entries) -> LiveSpeakerState:
        try:
            return fold(ops, entries)
        except Exception:
            log.warning("Live summary speaker fold failed", exc_info=True)
            return LiveSpeakerState(speakers={}, assignments={})

    def _speaker_ids(self) -> dict[str, str]:
        with self._lock:
            entries, ops = list(self._entries), list(self._speaker_ops)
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
        }
        redirects = {
            str(op.get("from_speaker_id")): str(op.get("into_speaker_id"))
            for op in ops
            if op.get("op") == "merge"
        }

        def canonical(sid: str) -> str:
            seen: set[str] = set()
            while sid in redirects and sid not in seen:
                seen.add(sid)
                sid = redirects[sid]
            return sid

        return names, canonical

    def _publish(
        self,
        sections: Mapping[str, object] | None,
        stored: Mapping[str, object] | None,
        status: str,
    ) -> None:
        with self._lock:
            session_dir = self._session_dir
        if session_dir is None:
            return
        names, canonical = self._name_index()
        display = _substitute_names(sections, names, canonical)
        updated_at = time.time()
        with self._lock:
            self._display_source = dict(sections) if sections is not None else None
            self._status = status
            self._annotation_dirty = False
            self._last_refresh = self._clock()
            self._revision += 1
            revision, emit = self._revision, self._emit_callback
        document = {
            "schema": SIDECAR_SCHEMA,
            "revision": revision,
            "updated_at": updated_at,
            "status": status,
            "sections": display,
            "stored_state": stored if stored is not None else {},
        }
        try:
            fd, temporary = tempfile.mkstemp(
                dir=session_dir, prefix=".live_summary-", suffix=".tmp"
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(
                        document, handle, ensure_ascii=False, separators=(",", ":")
                    )
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, session_dir / SIDECAR_FILENAME)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(temporary)
                raise
        except Exception:
            log.warning("Live summary sidecar write failed", exc_info=True)
            return
        if emit is not None:
            try:
                emit(
                    {
                        "session_id": str(session_dir),
                        "schema": SIDECAR_SCHEMA,
                        "revision": revision,
                        "updated_at": updated_at,
                        "status": status,
                        "sections": display,
                    }
                )
            except Exception:
                log.warning("Live summary emit failed", exc_info=True)

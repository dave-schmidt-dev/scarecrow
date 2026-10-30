"""Automatic live speaker detection on persisted transcript turns.

A worker thread embeds each persisted turn's loudest window in a spawn child,
clusters it online per source, and appends ``detect`` ops to the session's
``speaker_ops.jsonl``; a line covering a voice change gets a ``split`` op plus
one ``detect`` per sub-entry instead. Detection never edits the transcript or
recording document (INV-7), and the fold lets human ops win. Open-set
clustering and ``detect`` journaling live in ``live_speaker_open_set``.
"""

from __future__ import annotations

import contextlib
import logging
import queue
import threading
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

import numpy as np

from scarecrow.batch_jobs.turn_clock import DETECTION_PCM_SECONDS
from scarecrow.live_speaker_changes import (
    SAMPLE_RATE,
    SPLIT_HOP_SECONDS,
    SPLIT_MAX_WINDOWS,
    SPLIT_WINDOW_SECONDS,
    change_word_indexes,
    mono_float,
    select_speech_window,
    unit,
    validated_word_spans,
)
from scarecrow.live_speaker_embedder import (
    MAX_EMBED_FAILURES,
    EmbedderSlot,
    EmbedderUnavailableError,
)
from scarecrow.live_speaker_embedder import ProcessEmbedder as ProcessEmbedder
from scarecrow.live_speaker_embedder import _child_main as _child_main
from scarecrow.live_speaker_journal_view import read_facts
from scarecrow.live_speaker_labels import append_op
from scarecrow.live_speaker_open_set import (
    MAX_CLUSTERS_PER_SOURCE as MAX_CLUSTERS_PER_SOURCE,
)
from scarecrow.live_speaker_open_set import OpenSetDetection, _Session
from scarecrow.live_speaker_open_set import _Cluster as _Cluster
from scarecrow.live_speaker_open_set import _uses_roster_mode as _uses_roster_mode
from scarecrow.live_speaker_reply_detection import emit_roster_reply_split
from scarecrow.live_speaker_roster_detection import (
    ROSTER_CHANGE,
    ROSTER_JOIN,
    RosterState,
    emit_roster_detect,
    is_short,
)
from scarecrow.live_speaker_roster_split_detection import emit_roster_midline_split
from scarecrow.live_speaker_split import sub_entry_ids
from scarecrow.mic_speaker_defaults import (
    read_session_mic_speaker_default_identity,
    read_session_mic_speaker_defaults,
)
from scarecrow.recording_document import RecordingDocumentError

log = logging.getLogger(__name__)

SPLIT_SIMILARITY = 0.30  # calibrated: benchmarks/live_split_calibration.py
SPLIT_EMBED_BUDGET_SECONDS = 15.0  # ProcessEmbedder's default job timeout
SPLIT_MIN_LINE_SECONDS = 3.0
QUEUE_SIZE = 4
NOTICE = "Live speaker detection stopped for this recording; transcription continues."
LOST_WORK_LOG = (
    "Live speaker detection lost work at session end: "
    "queued=%d invalidated=%d lost_segments=%d"
)


def load_owner_library():
    try:
        from scarecrow.speaker_library import SpeakerLibrary

        return SpeakerLibrary.load(SpeakerLibrary.default_path())
    except Exception as exc:
        log.info("Live speaker naming disabled: library unavailable (%s)", exc)
        return None


class LiveSpeakerDetector(OpenSetDetection):
    """Owns the embedding child, a worker thread, and per-session state.

    ``embedder_factory`` builds the backend on the worker thread;
    ``library_loader`` returns the owner speaker library or ``None``;
    ``cluster_threshold``/``change_threshold`` are the join and override
    cosine bars of open-set detection (roster mode has its own, see
    ``live_speaker_roster_detection``); ``split_enabled`` toggles mid-line
    split ops; ``on_snapshot``/``on_notice`` are the UI hooks; ``queue_size``
    bounds the hand-off queue and ``stop_timeout`` bounds :meth:`end`.
    """

    def __init__(
        self,
        *,
        embedder_factory: Callable[[], object] = ProcessEmbedder,
        library_loader: Callable[[], object] = load_owner_library,
        cluster_threshold: float = 0.55,
        change_threshold: float = 0.70,
        split_enabled: bool = True,
        on_snapshot: Callable[[], object] | None = None,
        on_notice: Callable[[str], object] | None = None,
        queue_size: int = QUEUE_SIZE,
        stop_timeout: float = 2.0,
    ) -> None:
        self._library_loader = library_loader
        self._cluster_threshold = cluster_threshold
        self._change_threshold = change_threshold
        self._split_enabled = split_enabled
        self._on_snapshot, self._on_notice = on_snapshot, on_notice
        self._queue_size, self._stop_timeout = queue_size, stop_timeout
        self._lock = threading.Lock()
        self._session: _Session | None = None
        self._thread: threading.Thread | None = None
        self._embedder = EmbedderSlot(embedder_factory)
        self._in_flight = 0
        self.dropped = 0
        self.embeddings = 0

    def begin(self, session_dir: Path | str) -> None:
        self.end()
        path = Path(session_dir)
        state = _Session(
            path,
            queue.Queue(self._queue_size),
            mic_speaker_defaults=read_session_mic_speaker_defaults(path),
            mic_speaker_default_identity=read_session_mic_speaker_default_identity(
                path
            ),
        )
        thread = threading.Thread(
            target=self._run, args=(state,), name="live-speaker", daemon=True
        )
        with self._lock:
            self._session, self._thread = state, thread
        thread.start()

    def end(self) -> None:
        """Stop the worker and child within ``stop_timeout``; never raise."""
        try:
            with self._lock:
                state, thread = self._session, self._thread
                self._session = self._thread = None
            if state is not None:
                with contextlib.suppress(queue.Empty):
                    while True:
                        state.jobs.get_nowait()
                        state.lost["queued"] += 1
                state.jobs.put_nowait(None)
            if thread is not None:
                thread.join(self._stop_timeout / 2)
            self._embedder.drop()
            if thread is not None and thread.is_alive():
                thread.join(self._stop_timeout / 2)
            if state is not None and self.dropped:
                log.info("Live speaker detection dropped %d turns", self.dropped)
            lost = state.lost if state is not None else Counter()
            if lost["queued"] or lost["invalidated"]:
                keys = ("queued", "invalidated", "lost_segments")
                log.warning(LOST_WORK_LOG, *(lost[key] for key in keys))
        except Exception:
            log.warning("Live speaker detection teardown failed", exc_info=True)

    def submit(
        self, entry_id: str, source: str, pcm, sample_rate: int, words=None
    ) -> bool:
        """Queue one persisted turn's PCM copy without blocking; False if skipped.

        ``words`` are the line-relative ``(start_s, end_s, text)`` spans.
        """
        try:
            with self._lock:
                state = self._session
                if state is None or state.failed or pcm is None:
                    return False
                state.entry_sources[entry_id] = source
                if state.jobs.full():
                    self.dropped += 1
                    return False
            job = (entry_id, source, np.array(pcm, copy=True), int(sample_rate), words)
            state.jobs.put_nowait(job)
            return True
        except queue.Full:
            with self._lock:
                self.dropped += 1
            return False
        except Exception:
            log.debug("Live speaker submit skipped", exc_info=True)
            return False

    def busy(self) -> bool:
        """True while a submitted turn is queued or being processed.

        ``_run`` takes a job off ``state.jobs`` before processing it, so an
        empty queue alone does not mean idle; the in-flight count closes that
        window for the live summary's admission poll.
        """
        with self._lock:
            state = self._session
            if state is None:
                return False
            if self._in_flight > 0:
                return True
        return not state.jobs.empty()

    def _current(self, state: _Session) -> bool:
        with self._lock:
            return self._session is state and not state.failed

    def _run(self, state: _Session) -> None:
        while (job := state.jobs.get()) is not None:
            state.job_ids, state.covered = [job[0]], set()
            if not self._current(state):  # dequeued after the session ended
                self._count_lost(state)
                return
            with self._lock:
                self._in_flight += 1
            try:
                self._process(state, job)
            except Exception as exc:
                if self._current(state) and not self._skip_failed_turn(state, exc):
                    return
            finally:
                with self._lock:
                    self._in_flight -= 1
                if not self._current(state):
                    self._count_lost(state)

    @staticmethod
    def _count_lost(state: _Session) -> None:
        """Count an invalidated job whose line ids did not all get a detect op.

        A published split replaces the job's id with its sub-entry ids, so a
        split without every sub-entry detect still counts as lost work.
        """
        if missing := [i for i in state.job_ids if i not in state.covered]:
            state.lost["invalidated"] += 1
            state.lost["lost_segments"] += len(missing)

    def _skip_failed_turn(self, state: _Session, exc: BaseException) -> bool:
        """Skip one failed turn; False once the session's budget is spent.

        A dead embedding child is dropped so the next turn respawns it; any
        other error keeps the child. Either way only this turn loses its label.
        """
        state.embed_failures += 1
        if state.embed_failures >= MAX_EMBED_FAILURES:
            self._fail(state, exc)
            return False
        log.warning(
            "Live speaker turn skipped (%d/%d failures): %r",
            state.embed_failures,
            MAX_EMBED_FAILURES,
            exc,
            exc_info=exc,
        )
        if isinstance(exc, EmbedderUnavailableError):
            self._embedder.drop(state.embedder)
        return True

    def _fail(self, state: _Session, exc: BaseException) -> None:
        with self._lock:
            state.failed = True
        log.warning(
            "Live speaker detection stopped for this session: %r", exc, exc_info=exc
        )
        if state.embedder is not None:  # never a newer session's replacement
            self._embedder.drop(state.embedder)
        if self._on_notice is not None:
            try:
                self._on_notice(NOTICE)
            except Exception:
                log.debug("Live speaker notice failed", exc_info=True)

    def _process(self, state: _Session, job: tuple) -> None:
        entry_id, source, pcm, rate, words = job
        audio = mono_float(pcm)
        window = select_speech_window(audio, rate)
        if rate != SAMPLE_RATE or window is None:
            return
        embedder = self._embedder.get(lambda: self._current(state))
        if embedder is None:
            return
        state.embedder = embedder
        duration = len(audio) / rate
        members = list(read_facts(state.session_dir).members)
        roster = _uses_roster_mode(
            members,
            source,
            state.mic_speaker_defaults,
            state.mic_speaker_default_identity,
        )
        splittable = self._split_enabled and words is not None and len(words) >= 2
        if splittable and SPLIT_MIN_LINE_SECONDS <= duration < DETECTION_PCM_SECONDS:
            try:
                at_words = self._split_changes(
                    state, embedder, audio, rate, words, duration
                )
                if at_words and self._current(state):
                    if roster:
                        if emit_roster_midline_split(
                            self,
                            state,
                            entry_id,
                            source,
                            audio,
                            rate,
                            words,
                            at_words,
                            embedder,
                        ):
                            self._snapshot()
                            return
                    else:
                        self._emit_split(state, job, audio, at_words, embedder)
                        return
            except Exception:
                log.debug("Live speaker split failed", exc_info=True)
            if not self._current(state):
                return
        vector = unit(embedder.embed(window, rate))
        with self._lock:
            self.embeddings += 1
        if vector is None or not self._current(state):
            return
        short = is_short(words, audio, rate)
        if not (roster and self._emit_roster(state, entry_id, source, vector, short)):
            self._emit_detect(state, entry_id, source, vector, short=short)
        if roster and self._split_enabled:
            emit_roster_reply_split(
                self, state, entry_id, source, audio, rate, words, embedder
            )
        self._snapshot()

    def _emit_roster(self, state: _Session, entry_id, source, vector, short) -> bool:
        """Closed-set detect; False when the roster ended and open-set applies."""
        state.entry_sources[entry_id] = source
        state.roster = state.roster or RosterState(ROSTER_JOIN, ROSTER_CHANGE)
        try:
            handled = emit_roster_detect(
                state.roster,
                state.session_dir,
                list(state.entry_sources.items()),
                entry_id,
                source,
                vector,
                short=short,
                library=self._usable_library(state),
            )
            if handled:
                state.covered.add(entry_id)
            return handled
        except RecordingDocumentError as exc:
            log.warning(
                "Live speaker roster evidence deferred (%s)", type(exc).__name__
            )
            self._evidence_notice()
        except ValueError:
            log.debug("Live speaker roster evidence admission rejected")
        except OSError:
            if state.session_dir.is_dir():
                raise
        return True

    def roster_state(self, session_dir: Path | str) -> RosterState | None:
        """Roster-mode state of the running session in ``session_dir``, if any."""
        with self._lock:
            state = self._session
        if state is None or Path(session_dir).resolve() != state.session_dir.resolve():
            return None
        return state.roster

    def _split_changes(
        self, state: _Session, embedder, audio, rate, words, duration
    ) -> list[int]:
        """Word gaps where the windowed voice changes, ``[]`` when it is flat."""
        if validated_word_spans(words, duration) is None:
            return []
        width, hop = int(SPLIT_WINDOW_SECONDS * rate), int(SPLIT_HOP_SECONDS * rate)
        count = int((duration - SPLIT_WINDOW_SECONDS) // SPLIT_HOP_SECONDS) + 1
        budget = float(getattr(embedder, "job_timeout", SPLIT_EMBED_BUDGET_SECONDS))
        deadline = time.monotonic() + max(0.0, budget)
        vectors = []
        for index in range(min(SPLIT_MAX_WINDOWS, count)):
            if time.monotonic() > deadline or not self._current(state):
                return []
            start = index * hop
            vectors.append(embedder.embed(audio[start : start + width], rate))
            with self._lock:
                self.embeddings += 1
        return change_word_indexes(
            vectors, words, duration, similarity=SPLIT_SIMILARITY
        )

    def _emit_split(
        self, state: _Session, job: tuple, audio, at_words, embedder
    ) -> None:
        """Append the split op and one detect per sub-entry, then one snapshot."""
        entry_id, source, _, rate, words = job
        if not self._current(state):
            return
        split = {"op": "split", "entry_id": entry_id, "at_words": at_words}
        try:
            append_op(
                state.session_dir, split, entries=list(state.entry_sources.items())
            )
        except ValueError:
            return  # Human correction or a newer split won admission.

        bounds = [0, *at_words, len(words)]
        duration = len(audio) / rate
        state.job_ids = sub_entry_ids(entry_id, at_words)  # split is journaled
        for index, sub_id in enumerate(state.job_ids):
            begin = max(0.0, float(words[bounds[index]][0]))
            end = min(duration, float(words[bounds[index + 1] - 1][1]))
            slice_pcm = audio[int(begin * rate) : int(end * rate)]
            window = select_speech_window(slice_pcm, rate)
            if window is None or not self._current(state):
                continue
            vector = unit(embedder.embed(window, rate))
            with self._lock:
                self.embeddings += 1
            if vector is not None:
                part = words[bounds[index] : bounds[index + 1]]
                short = is_short(part, slice_pcm, rate)
                self._emit_detect(
                    state, sub_id, source, vector, parent=entry_id, short=short
                )
        self._snapshot()

    def _snapshot(self) -> None:
        if self._on_snapshot is None:
            return
        try:
            self._on_snapshot()
        except Exception:
            log.debug("Live speaker snapshot emit skipped", exc_info=True)

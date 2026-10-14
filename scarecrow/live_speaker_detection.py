"""Automatic live speaker detection on persisted transcript turns.

A worker thread embeds each persisted turn's loudest window in a spawn child,
clusters it online per source, and appends ``detect`` ops to the session's
``speaker_ops.jsonl``; a line covering a voice change gets a ``split`` op plus
one ``detect`` per sub-entry instead. Detection never edits the transcript or
recording document (INV-7), and the fold lets human ops win.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import logging
import queue
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from scarecrow.batch_jobs.turn_clock import DETECTION_PCM_SECONDS
from scarecrow.live_speaker_changes import (
    SAMPLE_RATE,
    SPLIT_HOP_SECONDS,
    SPLIT_MAX_WINDOWS,
    SPLIT_WINDOW_SECONDS,
    active_ops,
    canonicalizer,
    change_word_indexes,
    mono_float,
    select_speech_window,
    unit,
)
from scarecrow.live_speaker_embedder import ProcessEmbedder as ProcessEmbedder
from scarecrow.live_speaker_embedder import _child_main as _child_main
from scarecrow.live_speaker_labels import append_op, journal_transaction, read_ops
from scarecrow.live_speaker_provisional import (
    PROVISIONAL_MATCH_THRESHOLD,
    ProvisionalPool,
    human_voice_speaker,
)
from scarecrow.live_speaker_reply_detection import emit_roster_reply_split
from scarecrow.live_speaker_roster import current_members
from scarecrow.live_speaker_roster_detection import (
    ROSTER_CHANGE,
    ROSTER_JOIN,
    RosterState,
    emit_roster_detect,
    hidden_entries,
    is_removed,
    is_short,
)
from scarecrow.live_speaker_roster_split_detection import emit_roster_midline_split
from scarecrow.live_speaker_split import sub_entry_ids
from scarecrow.mic_speaker_defaults import (
    read_session_mic_speaker_defaults,
    select_high_library_name,
)
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.speaker_library.primitives import EMBEDDING_MODEL_ID

log = logging.getLogger(__name__)

SPLIT_SIMILARITY = 0.30  # calibrated: benchmarks/live_split_calibration.py
SPLIT_EMBED_BUDGET_SECONDS = 15.0  # ProcessEmbedder's default job timeout
SPLIT_MIN_LINE_SECONDS = 3.0
MAX_CLUSTERS_PER_SOURCE = 16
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


def _uses_roster_mode(members, source: str, mic_defaults: tuple[str, ...]) -> bool:
    """Keep a Mic-only soft preference from borrowing a SYS-only closed roster."""
    source_has_member = any(member["home"] in (source, "any") for member in members)
    if source == "mic" and mic_defaults and not source_has_member:
        return False
    return bool(members)


@dataclass
class _Cluster:
    centroid: np.ndarray
    count: int = 1
    speaker_id: str | None = None


@dataclass
class _Session:
    session_dir: Path
    jobs: queue.Queue
    clusters: dict[str, list[_Cluster]] = field(default_factory=dict)
    provisional: ProvisionalPool = field(default_factory=ProvisionalPool)
    entry_sources: dict[str, str] = field(default_factory=dict)
    entry_clusters: dict[str, _Cluster] = field(default_factory=dict)
    name_speakers: dict[str, str] = field(default_factory=dict)
    library: object | None = None
    library_loaded: bool = False
    failed: bool = False
    roster: RosterState | None = None  # closed-set classifier state
    job_ids: list[str] = field(default_factory=list)  # in-flight job's line ids
    covered: set[str] = field(default_factory=set)  # those with a detect op
    lost: Counter = field(default_factory=Counter)  # work lost to invalidation
    mic_speaker_defaults: tuple[str, ...] = ()


class LiveSpeakerDetector:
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
        self._embedder_factory, self._library_loader = embedder_factory, library_loader
        self._cluster_threshold = cluster_threshold
        self._change_threshold = change_threshold
        self._split_enabled = split_enabled
        self._on_snapshot, self._on_notice = on_snapshot, on_notice
        self._queue_size, self._stop_timeout = queue_size, stop_timeout
        self._lock = threading.Lock()
        self._session: _Session | None = None
        self._thread: threading.Thread | None = None
        self._embedder = None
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
                state, thread, embedder = self._session, self._thread, self._embedder
                self._session = self._thread = self._embedder = None
            if state is not None:
                with contextlib.suppress(queue.Empty):
                    while True:
                        state.jobs.get_nowait()
                        state.lost["queued"] += 1
                state.jobs.put_nowait(None)
            if thread is not None:
                thread.join(self._stop_timeout / 2)
            if embedder is not None:
                embedder.close()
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
                if self._current(state):
                    self._fail(state, exc)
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

    def _fail(self, state: _Session, exc: BaseException) -> None:
        with self._lock:
            state.failed = True
            embedder, self._embedder = self._embedder, None
        log.warning("Live speaker detection stopped for this session: %s", exc)
        if embedder is not None:
            embedder.close()
        if self._on_notice is not None:
            try:
                self._on_notice(NOTICE)
            except Exception:
                log.debug("Live speaker notice failed", exc_info=True)

    def _get_embedder(self, state: _Session):
        with self._lock:
            if self._embedder is not None:
                return self._embedder
        embedder = self._embedder_factory()
        with self._lock:
            if self._session is state and self._embedder is None:
                self._embedder = embedder
                return embedder
        embedder.close()  # the session ended while the child was starting
        return None

    def _process(self, state: _Session, job: tuple) -> None:
        entry_id, source, pcm, rate, words = job
        audio = mono_float(pcm)
        window = select_speech_window(audio, rate)
        if rate != SAMPLE_RATE or window is None:
            return
        embedder = self._get_embedder(state)
        if embedder is None:
            return
        duration = len(audio) / rate
        members = current_members(read_ops(state.session_dir)[0])
        roster = _uses_roster_mode(members, source, state.mic_speaker_defaults)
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
            self._emit_detect(state, entry_id, source, vector)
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
                self._emit_detect(state, sub_id, source, vector, parent=entry_id)
        self._snapshot()

    def _emit_detect(
        self, state: _Session, entry_id: str, source: str, vector, *, parent=None
    ) -> None:
        if not self._current(state):
            return
        state.entry_sources[entry_id] = source
        rollback = None
        admitted = False

        def restore_unpublished():
            if rollback is None or admitted:
                return
            clusters, fields, provisional = rollback
            state.clusters = clusters
            state.provisional = provisional
            for cluster, centroid, count, speaker_id in fields:
                cluster.centroid, cluster.count, cluster.speaker_id = (
                    centroid,
                    count,
                    speaker_id,
                )

        try:
            with journal_transaction(state.session_dir) as transaction:
                ops = active_ops(read_ops(state.session_dir)[0])
                canon = canonicalizer(ops)
                self._learn_from_humans(state, ops, canon)
                # Snapshot only bounded voice/provisional state, not turn history.
                rollback = (
                    {key: list(value) for key, value in state.clusters.items()},
                    [
                        (c, c.centroid.copy(), c.count, c.speaker_id)
                        for values in state.clusters.values()
                        for c in values
                    ],
                    copy.deepcopy(state.provisional),
                )
                clusters = state.clusters.setdefault(source, [])
                cluster, confidence = self._assign(state, source, vector)
                voice = None
                new_cluster = False
                promotion = False
                provisional = False
                backfill: list[str] = []
                name = None

                if cluster is None and len(clusters) < MAX_CLUSTERS_PER_SOURCE:
                    # Preserve the existing owner-library fast path: a high-tier
                    # match is independent identity evidence, not novelty guesswork.
                    library_candidate = _Cluster(vector)
                    library_name = self._library_name(state, library_candidate, source)
                    if library_name:
                        name = library_name
                        library_candidate.speaker_id = state.name_speakers.get(name)
                        cluster = library_candidate
                        confidence = 1.0
                        new_cluster = True

                if cluster is None:
                    evidence_parent = str(parent or entry_id)
                    voice, stable, confirmed, confidence = state.provisional.observe(
                        source,
                        evidence_parent,
                        entry_id,
                        vector,
                        PROVISIONAL_MATCH_THRESHOLD,
                    )
                    if voice is None or not stable:
                        # Unmatched overflow remains unique and assignment-only.
                        speaker_id = (
                            "ls:unknown:"
                            + hashlib.sha256(entry_id.encode()).hexdigest()[:20]
                        )
                    else:  # a human assign on any line of the voice names it
                        speaker_id = human_voice_speaker(voice.entries, ops)
                        speaker_id = speaker_id or voice.speaker_id
                        promotion = (
                            confirmed and len(clusters) < MAX_CLUSTERS_PER_SOURCE
                        )
                        provisional = stable and not promotion
                        if promotion:
                            cluster = _Cluster(voice.centroid, speaker_id=speaker_id)
                            name = self._library_name(state, cluster, source)
                            speaker_id = speaker_id or state.name_speakers.get(
                                name or ""
                            )
                            cluster.speaker_id = speaker_id
                            new_cluster = True
                            backfill = [
                                earlier
                                for earlier in voice.entries
                                if earlier not in voice.published_entries
                                and earlier not in voice.suppressed_entries
                            ]
                        elif stable:
                            backfill = [
                                earlier
                                for earlier in voice.entries
                                if earlier not in voice.published_entries
                                and earlier not in voice.suppressed_entries
                            ]
                else:
                    speaker_id = cluster.speaker_id

                if cluster is not None:
                    speaker_id = speaker_id or cluster.speaker_id
                    if not name:
                        name = self._library_name(state, cluster, source)
                    speaker_id = speaker_id or state.name_speakers.get(name or "")
                if speaker_id is not None:
                    speaker_id = canon(speaker_id)
                human = self._human_speaker(state, ops, source)
                if (
                    human is not None
                    and speaker_id != canon(human)
                    and confidence < self._change_threshold
                ):
                    if voice is not None and entry_id in voice.entries:
                        voice.suppressed_entries.add(entry_id)
                    return
                op = {
                    "op": "detect",
                    "entry_id": entry_id,
                    "confidence": round(min(1.0, max(0.0, confidence)), 4),
                }
                if speaker_id is not None:
                    op["speaker_id"] = speaker_id
                if name:
                    op["name"] = name
                if provisional:
                    op["provisional"] = True
                elif promotion:
                    op["promotion"] = True
                roster_members = current_members(ops)
                open_source = bool(roster_members) and not _uses_roster_mode(
                    roster_members, source, state.mic_speaker_defaults
                )
                if open_source:
                    op["open_source"] = True
                if not self._current(state):
                    restore_unpublished()
                    return
                written = append_op(
                    state.session_dir,
                    op,
                    entries=list(state.entry_sources.items()),
                    create_new=speaker_id is None,
                    transaction=transaction,
                )
                admitted = True
                state.covered.add(entry_id)
                speaker_id = str(written["speaker_id"])
                if cluster is not None:
                    if new_cluster:
                        clusters.append(cluster)
                    cluster.speaker_id = speaker_id
                    if not provisional:
                        state.entry_clusters[entry_id] = cluster
                if voice is not None and stable:
                    voice.speaker_id = speaker_id
                    if entry_id in voice.entries:
                        voice.published_entries.add(entry_id)
                    if promotion:
                        state.provisional.remove(source, voice)
                        for candidate_entry in voice.entries:
                            state.entry_clusters[candidate_entry] = cluster
                if name:
                    state.name_speakers.setdefault(name, speaker_id)
                partial_backfill = False
                for earlier in backfill:
                    if earlier == entry_id:
                        continue
                    backfill_op = {**op, "entry_id": earlier, "speaker_id": speaker_id}
                    if promotion:
                        backfill_op.pop("provisional", None)
                        backfill_op["promotion"] = True
                    else:
                        backfill_op.pop("promotion", None)
                        backfill_op["provisional"] = True
                    try:
                        append_op(
                            state.session_dir,
                            backfill_op,
                            entries=list(state.entry_sources.items()),
                            transaction=transaction,
                        )
                    except RecordingDocumentError as exc:
                        partial_backfill = True
                        log.warning(
                            "Live speaker backfill source validation rejected (%s)",
                            type(exc).__name__,
                        )
                        continue
                    except ValueError:
                        if voice is not None:
                            voice.published_entries.add(earlier)
                        continue  # Obsolete split membership is never resurrected.
                    if voice is not None:
                        voice.published_entries.add(earlier)
                    if cluster is not None:
                        state.entry_clusters[earlier] = cluster
            if partial_backfill and self._on_notice is not None:
                try:
                    self._on_notice(
                        "Speaker detected; some earlier turns could not be updated "
                        "because transcript evidence was unavailable."
                    )
                except Exception:
                    log.debug(
                        "Live speaker partial-backfill notice failed", exc_info=True
                    )
        except RecordingDocumentError as exc:
            restore_unpublished()
            log.warning(
                "Live speaker evidence deferred: source validation unavailable (%s)",
                type(exc).__name__,
            )
            self._evidence_notice()
        except ValueError:
            restore_unpublished()
            log.debug("Live speaker evidence admission rejected")
        except OSError:
            restore_unpublished()
            if not state.session_dir.is_dir():
                return
            raise

    def _evidence_notice(self) -> None:
        """Tell the owner that speaker evidence could not be journaled."""
        if self._on_notice is None:
            return
        try:
            self._on_notice(
                "Speaker evidence unavailable: transcript source could not "
                "be validated; recording continues."
            )
        except Exception:
            log.debug("Live speaker evidence notice failed", exc_info=True)

    def _snapshot(self) -> None:
        if self._on_snapshot is None:
            return
        try:
            self._on_snapshot()
        except Exception:
            log.debug("Live speaker snapshot emit skipped", exc_info=True)

    def _assign(self, state: _Session, source: str, vector: np.ndarray):
        """Match confirmed clusters; unmatched vectors need corroboration."""
        clusters = state.clusters.setdefault(source, [])
        sims = [float(np.dot(c.centroid, vector)) for c in clusters]
        best = int(np.argmax(sims)) if sims else -1
        if best >= 0 and sims[best] >= self._cluster_threshold:
            cluster = clusters[best]
            if sims[best] >= self._change_threshold:
                merged = unit(cluster.centroid * cluster.count + vector)
                if merged is not None:
                    cluster.centroid, cluster.count = merged, cluster.count + 1
            return cluster, sims[best]
        return None, max(0.0, sims[best]) if best >= 0 else 0.0

    @staticmethod
    def _learn_from_humans(state: _Session, ops, canon) -> None:
        """A human assign of a detected entry rebinds that entry's cluster.

        An assign on a removed (excluded) line teaches nothing.
        """
        hidden = hidden_entries(ops)
        for op in ops:
            if op.get("op") == "assign" and not is_removed(hidden, str(op["entry_id"])):
                cluster = state.entry_clusters.get(str(op.get("entry_id")))
                if cluster is not None:
                    cluster.speaker_id = str(op["speaker_id"])
        for cluster in (c for cs in state.clusters.values() for c in cs):
            if cluster.speaker_id is not None:
                cluster.speaker_id = canon(cluster.speaker_id)

    @staticmethod
    def _human_speaker(state: _Session, ops, source: str) -> str | None:
        hidden = hidden_entries(ops)
        for op in reversed(ops):
            entry = str(op.get("entry_id"))
            if (
                op.get("op") == "assign"
                and state.entry_sources.get(entry) == source
                and not is_removed(hidden, entry)
            ):
                return str(op["speaker_id"])
        return None

    def _usable_library(self, state: _Session):
        """The owner library once loaded when it fits the embedding model."""
        if not state.library_loaded:
            state.library_loaded = True
            try:
                library = self._library_loader()
                usable = (
                    library is not None
                    and library.available
                    and library.model_matches()
                    and library.embedding_model == EMBEDDING_MODEL_ID
                )
                state.library = library if usable else None
            except Exception:
                log.debug("Live speaker library load failed", exc_info=True)
        return state.library

    def _library_name(
        self, state: _Session, cluster: _Cluster, source: str
    ) -> str | None:
        """Owner-library name for a ``high`` tier match of the centroid only."""
        try:
            if self._usable_library(state) is None:
                return None
            matches = state.library.match(cluster.centroid)
        except Exception:
            log.debug("Live speaker library naming failed", exc_info=True)
            return None
        preferences = (
            state.mic_speaker_defaults
            if source == "mic" and cluster.speaker_id is None
            else ()
        )
        return select_high_library_name(matches, preferences)


def detector_for_runtime(runtime, cfg) -> LiveSpeakerDetector | None:
    """Build the runtime's detector, or ``None`` (nothing loaded) when disabled.

    Snapshots go through ``handle_live_speaker_op``; notices go straight to
    ``emit_status`` so no warning line reaches ``transcript.jsonl``.
    """
    if not getattr(cfg, "LIVE_SPEAKER_DETECTION", False):
        return None

    def snapshot() -> None:
        handler = getattr(runtime, "handle_live_speaker_op", None)
        if callable(handler):
            handler({"op": "snapshot"})

    return LiveSpeakerDetector(
        cluster_threshold=float(cfg.LIVE_SPEAKER_CLUSTER_THRESHOLD),
        change_threshold=float(cfg.LIVE_SPEAKER_CHANGE_THRESHOLD),
        split_enabled=bool(cfg.LIVE_SPLIT_ENABLED),
        on_snapshot=snapshot,
        on_notice=lambda message: runtime.emit_status(message, warning=True),
    )

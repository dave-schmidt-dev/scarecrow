"""Automatic live speaker detection on persisted transcript turns.

A worker thread embeds each persisted turn's loudest window in a spawn child,
clusters it online per source, and appends ``detect`` ops to the session's
``speaker_ops.jsonl``; a line covering a voice change gets a ``split`` op plus
one ``detect`` per sub-entry instead. Detection never edits the transcript or
recording document (INV-7), and the fold lets human ops win.
"""

from __future__ import annotations

import contextlib
import logging
import multiprocessing
import queue
import threading
import time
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
from scarecrow.live_speaker_labels import append_op, next_speaker_id, read_ops
from scarecrow.live_speaker_split import sub_entry_ids
from scarecrow.speaker_library.primitives import EMBEDDING_MODEL_ID

log = logging.getLogger(__name__)

SPLIT_SIMILARITY = 0.30  # calibrated: benchmarks/live_split_calibration.py
SPLIT_EMBED_BUDGET_SECONDS = 15.0  # ProcessEmbedder's default job timeout
SPLIT_MIN_LINE_SECONDS = 3.0
MAX_CLUSTERS_PER_SOURCE = 16
QUEUE_SIZE = 4
NOTICE = "Live speaker detection stopped for this recording; transcription continues."


def _child_main(conn, model_id: str) -> None:  # pragma: no cover - spawn child
    """Load the embedding model and serve ``("embed", pcm, rate)`` requests."""
    import os
    import warnings

    os.environ["HF_HUB_OFFLINE"] = "1"  # local cache only; never download here
    warnings.filterwarnings("ignore")
    try:
        import torch
        from pyannote.audio import Inference, Model

        torch.set_num_threads(1)
        model = Model.from_pretrained(model_id)
        if model is None:
            raise RuntimeError(f"{model_id} is not in the local cache")
        inference = Inference(model, window="whole", device=torch.device("cpu"))
    except Exception as exc:
        conn.send(("error", f"{type(exc).__name__}: {exc}"))
        return
    conn.send(("ready",))
    while True:
        try:
            message = conn.recv()
        except (EOFError, OSError):
            return
        if not message or message[0] != "embed":
            return
        try:
            wave = torch.from_numpy(np.asarray(message[1], dtype=np.float32))[None]
            vector = inference({"waveform": wave, "sample_rate": int(message[2])})
            conn.send(("ok", np.asarray(vector, dtype=np.float32).reshape(-1)))
        except Exception as exc:
            conn.send(("error", f"{type(exc).__name__}: {exc}"))


class ProcessEmbedder:
    """Embedding model in a dedicated ``multiprocessing`` spawn child.

    Needs only ``embed(pcm, rate)`` and a bounded, non-raising ``close()``;
    the child's model load is awaited by the first :meth:`embed`.
    """

    def __init__(self, load_timeout: float = 120.0, job_timeout: float = 15.0):
        ctx = multiprocessing.get_context("spawn")
        self._conn, child = ctx.Pipe()
        self._proc = ctx.Process(
            target=_child_main, args=(child, EMBEDDING_MODEL_ID), daemon=True
        )
        self._proc.start()
        child.close()
        self._timeouts = (load_timeout, job_timeout)
        self.job_timeout = job_timeout
        self._ready = False

    def _receive(self, timeout: float):
        if not self._conn.poll(timeout):
            raise TimeoutError("speaker embedding child did not answer in time")
        message = self._conn.recv()
        if message[0] == "error":
            raise RuntimeError(f"speaker embedding child failed: {message[1]}")
        return message

    def embed(self, pcm: np.ndarray, sample_rate: int) -> np.ndarray:
        if not self._ready:
            self._receive(self._timeouts[0])
            self._ready = True
        self._conn.send(("embed", np.ascontiguousarray(pcm, np.float32), sample_rate))
        return np.asarray(self._receive(self._timeouts[1])[1], dtype=np.float64)

    def close(self, timeout: float = 2.0) -> None:
        """Stop the child: terminate, then kill, both bounded; never raise.

        No polite stop message: a send can block while an unread embed request
        fills the pipe, which would hang Stop.
        """
        with contextlib.suppress(Exception):
            for stop in (self._proc.terminate, self._proc.kill):
                if self._proc.is_alive():
                    stop()
                    self._proc.join(timeout / 3)
        with contextlib.suppress(Exception):
            self._conn.close()


def load_owner_library():
    try:
        from scarecrow.speaker_library import SpeakerLibrary

        return SpeakerLibrary.load(SpeakerLibrary.default_path())
    except Exception as exc:
        log.info("Live speaker naming disabled: library unavailable (%s)", exc)
        return None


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
    entry_sources: dict[str, str] = field(default_factory=dict)
    entry_clusters: dict[str, _Cluster] = field(default_factory=dict)
    name_speakers: dict[str, str] = field(default_factory=dict)
    library: object | None = None
    library_loaded: bool = False
    failed: bool = False


class LiveSpeakerDetector:
    """Owns the embedding child, a worker thread, and per-session state.

    ``embedder_factory`` builds the backend on the worker thread;
    ``library_loader`` returns the owner speaker library or ``None``;
    ``cluster_threshold``/``change_threshold`` are the join and override
    cosine bars; ``split_enabled`` toggles mid-line split ops;
    ``on_snapshot``/``on_notice`` are the UI hooks; ``queue_size`` bounds the
    hand-off queue and ``stop_timeout`` bounds :meth:`end`.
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
        state = _Session(Path(session_dir), queue.Queue(self._queue_size))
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
                state.jobs.put_nowait(None)
            if thread is not None:
                thread.join(self._stop_timeout / 2)
            if embedder is not None:
                embedder.close()
            if thread is not None and thread.is_alive():
                thread.join(self._stop_timeout / 2)
            if state is not None and self.dropped:
                log.info("Live speaker detection dropped %d turns", self.dropped)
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
        while (job := state.jobs.get()) is not None and self._current(state):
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
        splittable = self._split_enabled and words is not None and len(words) >= 2
        if splittable and SPLIT_MIN_LINE_SECONDS <= duration < DETECTION_PCM_SECONDS:
            try:
                at_words = self._split_changes(embedder, audio, rate, words, duration)
                if at_words and self._current(state):
                    self._emit_split(state, job, audio, at_words, embedder)
                    return
            except Exception:
                log.debug("Live speaker split failed", exc_info=True)
        vector = unit(embedder.embed(window, rate))
        with self._lock:
            self.embeddings += 1
        if vector is None or not self._current(state):
            return
        self._emit_detect(state, entry_id, source, vector)
        self._snapshot()

    def _split_changes(self, embedder, audio, rate, words, duration) -> list[int]:
        """Word gaps where the windowed voice changes, ``[]`` when it is flat."""
        width, hop = int(SPLIT_WINDOW_SECONDS * rate), int(SPLIT_HOP_SECONDS * rate)
        count = int((duration - SPLIT_WINDOW_SECONDS) // SPLIT_HOP_SECONDS) + 1
        budget = float(getattr(embedder, "job_timeout", SPLIT_EMBED_BUDGET_SECONDS))
        deadline = time.monotonic() + max(0.0, budget)
        vectors = []
        for index in range(min(SPLIT_MAX_WINDOWS, count)):
            if time.monotonic() > deadline:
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
        append_op(state.session_dir, split)
        bounds = [0, *at_words, len(words)]
        duration = len(audio) / rate
        for index, sub_id in enumerate(sub_entry_ids(entry_id, at_words)):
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
                self._emit_detect(state, sub_id, source, vector)
        self._snapshot()

    def _emit_detect(self, state: _Session, entry_id: str, source: str, vector) -> None:
        cluster, confidence = self._assign(state, source, vector)
        state.entry_clusters[entry_id] = cluster
        ops = active_ops(read_ops(state.session_dir)[0])
        canon = canonicalizer(ops)
        self._learn_from_humans(state, ops, canon)
        name = self._library_name(state, cluster)
        speaker_id = cluster.speaker_id or state.name_speakers.get(name or "")
        speaker_id = speaker_id or next_speaker_id(ops)
        human = self._human_speaker(state, ops, source)
        contradicts = human is not None and canon(human) != canon(speaker_id)
        if contradicts and confidence < self._change_threshold:
            return
        op = {"op": "detect", "entry_id": entry_id, "speaker_id": speaker_id}
        op["confidence"] = round(min(1.0, max(0.0, confidence)), 4)
        if name:
            op["name"] = name
        if not self._current(state):
            return
        try:
            append_op(state.session_dir, op)
        except OSError:
            if not state.session_dir.is_dir():  # renamed at stop; end() is next
                return
            raise
        cluster.speaker_id = speaker_id
        if name:
            state.name_speakers.setdefault(name, speaker_id)

    def _snapshot(self) -> None:
        if self._on_snapshot is None:
            return
        try:
            self._on_snapshot()
        except Exception:
            log.debug("Live speaker snapshot emit skipped", exc_info=True)

    def _assign(self, state: _Session, source: str, vector: np.ndarray):
        """Nearest-centroid online clustering; only confident hits move centroids."""
        clusters = state.clusters.setdefault(source, [])
        sims = [float(np.dot(c.centroid, vector)) for c in clusters]
        best = int(np.argmax(sims)) if sims else -1
        if best >= 0 and (
            sims[best] >= self._cluster_threshold
            or len(clusters) >= MAX_CLUSTERS_PER_SOURCE
        ):
            cluster = clusters[best]
            if sims[best] >= self._change_threshold:
                merged = unit(cluster.centroid * cluster.count + vector)
                if merged is not None:
                    cluster.centroid, cluster.count = merged, cluster.count + 1
            return cluster, sims[best]
        cluster = _Cluster(vector)
        clusters.append(cluster)
        # A new voice is reported at the clustering bar, below the change bar,
        # so a new cluster alone can never override a human correction.
        return cluster, min(self._cluster_threshold, self._change_threshold - 1e-3)

    @staticmethod
    def _learn_from_humans(state: _Session, ops, canon) -> None:
        """A human assign of a detected entry rebinds that entry's cluster."""
        for op in ops:
            if op.get("op") == "assign":
                cluster = state.entry_clusters.get(str(op.get("entry_id")))
                if cluster is not None:
                    cluster.speaker_id = str(op["speaker_id"])
        for cluster in (c for cs in state.clusters.values() for c in cs):
            if cluster.speaker_id is not None:
                cluster.speaker_id = canon(cluster.speaker_id)

    @staticmethod
    def _human_speaker(state: _Session, ops, source: str) -> str | None:
        for op in reversed(ops):
            entry = str(op.get("entry_id"))
            if op.get("op") == "assign" and state.entry_sources.get(entry) == source:
                return str(op["speaker_id"])
        return None

    def _library_name(self, state: _Session, cluster: _Cluster) -> str | None:
        """Owner-library name for a ``high`` tier match of the centroid only."""
        try:
            if not state.library_loaded:
                state.library_loaded, library = True, self._library_loader()
                usable = (
                    library is not None
                    and library.available
                    and library.model_matches()
                    and library.embedding_model == EMBEDDING_MODEL_ID
                )
                state.library = library if usable else None
            if state.library is None:
                return None
            matches = state.library.match(cluster.centroid)
        except Exception:
            log.debug("Live speaker library naming failed", exc_info=True)
            return None
        if matches and matches[0].tier == "high":
            return str(matches[0].name)
        return None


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

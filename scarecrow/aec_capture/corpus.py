"""
Corpus-writer thread lifecycle, overflow handling, atexit cleanup, and the corpus sink
path.
"""

from __future__ import annotations

import contextlib
import queue
import threading
import time
import wave
from pathlib import Path

import numpy as np

from ..atomic_io import commit_temp
from .constants import APM_SAMPLE_RATE, log

# Same bounded-queue rationale as _QUEUE_MAXSIZE, for the opt-in post-AEC
# corpus-capture hand-off (Config.AEC_CAPTURE_CORPUS, task A.2): a slow disk
# write on the dedicated "aec-corpus-writer" thread must never back up the
# aec-processing thread -- put_nowait + suppress(queue.Full) drops frames
# instead of blocking.
_CORPUS_QUEUE_MAXSIZE = 512

# Rate-limit for the corpus-queue-overflow WARNING (task A.4): warn on the
# first drop of an overflow episode, then every Nth drop thereafter, so a
# sustained overflow (e.g. a stalled/slow disk unable to keep up with the
# writer's consume rate) can't flood the log at frame rate (10ms/frame ->
# 100/s uncapped).
_CORPUS_OVERFLOW_WARN_EVERY = 100


def _corpus_sink_dir() -> Path:
    """Repo-root ``.logs/aec-corpus/`` -- the post-AEC capture corpus sink.

    A function (not a module-level constant) so tests can monkeypatch it to
    a temp directory without touching the real gitignored ``.logs/`` tree.
    """
    return Path(__file__).resolve().parent.parent.parent / ".logs" / "aec-corpus"


class CorpusWriterMixin:
    """
    Corpus-writer thread lifecycle, overflow handling, atexit cleanup, and the corpus
    sink path.
    """

    def _start_corpus_writer(self) -> None:
        """Start the dedicated ``aec-corpus-writer`` thread (opt-in).

        Best-effort (INV-6): a failure to create the sink dir or start the
        thread is logged and swallowed -- a corpus-capture problem must
        never prevent or degrade the primary AEC capture path. On failure
        both members are left/reset to None, so the ``_process_frame``
        hand-off guard (``is not None``) stays a correct no-op.
        """
        try:
            self._corpus_archive_closed = False
            sink_dir = _corpus_sink_dir()
            sink_dir.mkdir(parents=True, exist_ok=True)
            self._corpus_queue = queue.Queue(maxsize=_CORPUS_QUEUE_MAXSIZE)
            self._corpus_worker_queue = self._corpus_queue
            self._corpus_drop_count = 0
            self._corpus_thread = threading.Thread(
                target=self._corpus_writer_loop,
                args=(sink_dir,),
                name="aec-corpus-writer",
                daemon=True,
            )
            self._corpus_thread.start()
        except Exception as exc:
            self._corpus_errors.append(f"corpus startup: {exc}")
            log.exception(
                "Failed to start AEC corpus-capture writer -- continuing "
                "without corpus capture (INV-6)"
            )
            self._corpus_queue = None
            if self._corpus_thread is None or not self._corpus_thread.is_alive():
                self._corpus_thread = None
                self._corpus_worker_queue = None

    def _corpus_writer_loop(self, sink_dir: Path) -> None:
        """Blocking-consume post-AEC frames onto a per-session ``.wav`` sink.

        Runs entirely on the dedicated ``aec-corpus-writer`` thread --
        NEVER inline on ``aec-processing``.

        Durable close (task A.3): writes to a ``.tmp`` path and renames to
        the final ``*.wav`` name ONLY on a clean stop (the ``None``
        sentinel). Phase C's corpus glob matches final ``*.wav`` names, not
        ``*.wav.tmp`` -- so a crash / killed writer / any non-clean exit
        (exception escaping the loop) leaves the ``.tmp`` in place, orphaned
        and invisible to that glob, instead of handing consumers a
        truncated/partial recording under the final name.
        """
        q = self._corpus_queue
        if q is None:
            return

        final_path = sink_dir / f"aec-corpus-{time.strftime('%Y%m%dT%H%M%S')}.wav"
        tmp_path = final_path.with_suffix(final_path.suffix + ".tmp")
        clean_close = False
        try:
            with wave.open(str(tmp_path), "wb") as wav_file:
                wav_file.setnchannels(1)
                wav_file.setsampwidth(2)  # int16 PCM
                wav_file.setframerate(APM_SAMPLE_RATE)

                while True:
                    try:
                        item = q.get(timeout=0.02)
                    except queue.Empty:
                        if self._corpus_stop.is_set():
                            clean_close = True
                            break
                        continue
                    try:
                        if item is None:
                            clean_close = True
                            break
                        pcm16 = np.clip(item * 32767.0, -32768, 32767).astype(np.int16)
                        wav_file.writeframes(pcm16.tobytes())
                    except Exception as exc:
                        # A genuine write failure (disk full, permission
                        # error, ...) must never propagate into AEC
                        # processing (INV-6). Surface it with a WARNING that
                        # names the failure and DISABLE the hook for the
                        # rest of this session -- nulling _corpus_queue
                        # makes _process_frame's `is not None` hand-off
                        # guard a no-op from here on, so AEC keeps running
                        # with corpus capture simply off. This is NOT a
                        # clean close (clean_close stays False): the .tmp
                        # is left orphaned, same as the crash case above --
                        # a file a failed write touched must never be
                        # exposed under the final *.wav name the Phase C
                        # glob trusts.
                        self._corpus_errors.append(f"corpus write: {exc}")
                        log.warning(
                            "AEC corpus writer failed to write a frame (%s) "
                            "-- disabling corpus capture for this session "
                            "(INV-6); AEC processing is unaffected",
                            exc,
                        )
                        self._corpus_queue = None
                        break
                    finally:
                        q.task_done()
            # wave.open's context manager has closed/finalized the file by
            # here (WAV header sizes patched in) -- only now is it safe to
            # expose under the final name the Phase C glob matches.
            if clean_close:
                commit_temp(tmp_path, final_path)
                self._corpus_archive_closed = True
        except Exception as exc:
            self._corpus_errors.append(f"corpus close: {exc}")
            log.exception("AEC corpus writer failed for sink %s", tmp_path)

    def _atexit_cleanup(self) -> None:
        """Safety net: tear down on process exit (mirrors audio_tap.py's)."""
        with contextlib.suppress(Exception):
            self.stop()

    def _handle_corpus_queue_full(self, gained: np.ndarray) -> None:
        """Corpus queue is full -- drop the OLDEST pending frame, not the
        newest (task A.4), then admit the newest frame in its place.

        Runs on the aec-processing thread as part of the non-blocking
        hand-off in ``_process_frame`` -- ``get_nowait``/``put_nowait`` only,
        never blocks, and any (queue.Empty/queue.Full) race against the
        concurrently-draining aec-corpus-writer thread is swallowed: if the
        writer already made room between our failed ``put_nowait`` and this
        call, that's fine, we simply admit the new frame directly.

        ``task_done()`` after the manual ``get_nowait()`` is required to
        keep ``queue.Queue``'s internal unfinished-tasks count balanced --
        this thread is "consuming" that dropped item instead of the writer
        thread, but the accounting contract (one ``task_done()`` per
        ``get()``) is the same regardless of which thread does it; skipping
        it would make a caller's ``corpus_queue.join()`` hang forever after
        a drop.

        The WARNING is rate-limited (see ``_CORPUS_OVERFLOW_WARN_EVERY``):
        the first drop of a session always warns, then every Nth drop
        thereafter, so a sustained overflow (e.g. a disk that can't keep up)
        logs steadily instead of flooding at frame rate.
        """
        q = self._corpus_queue
        if q is None:
            return
        with contextlib.suppress(queue.Empty):
            q.get_nowait()
            q.task_done()
        with contextlib.suppress(queue.Full):
            q.put_nowait(gained.copy())

        self._corpus_drop_count += 1
        if (
            self._corpus_drop_count == 1
            or self._corpus_drop_count % _CORPUS_OVERFLOW_WARN_EVERY == 0
        ):
            log.warning(
                "AEC corpus queue full -- dropped oldest pending frame "
                "(drop #%d this session) to admit the newest; sustained "
                "drops mean the corpus writer can't keep up with capture",
                self._corpus_drop_count,
            )

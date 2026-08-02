"""Batch transcription runtime."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

# The resident speech daemon client — scarecrow's sole STT backend (M1:
# daemon-only cutover). speech-stack is a hard runtime dependency
# (pyproject.toml), so this import is unconditional. Tests patch
# ``scarecrow.transcriber.client.stt_pcm``.
from speech_stack import client

from scarecrow import config as _config_module
from scarecrow.config import Config
from scarecrow.runtime import ModelManager

log = logging.getLogger(__name__)

_MAX_RETRIES = 2  # total attempts = 3 (1 initial + 2 retries)
_RETRY_DELAY = 0.5  # seconds between retries

# Daemon backpressure signal (PM-3): a Busy is a non-retryable "try the next
# tick" skip, never a transcription failure.
_BUSY: tuple[type[BaseException], ...] = (client.Busy,)

BatchCallback = Callable[[str, int], None]
ErrorCallback = Callable[[str, str], None]
BusyCallback = Callable[[str], None]


@dataclass(slots=True)
class TranscriberBindings:
    """Callbacks for UI/runtime integration.

    Threading contract: each callback runs synchronously on whatever thread
    invokes `transcribe_batch()` (currently always the batch worker thread,
    per `batching.py`'s executor) — callers must not assume a specific
    thread, and must not touch Textual widgets directly from within the
    callback.
    """

    on_batch_result: BatchCallback | None = None
    on_sys_batch_result: BatchCallback | None = None
    on_error: ErrorCallback | None = None
    # Daemon backpressure (PM-3/INV-6): fired with the batch source ("mic"/
    # "sys") whenever a tick is skipped for Busy. Not a failure — but must
    # stay visible rather than vanish as an indistinguishable silent tick.
    on_busy: BusyCallback | None = None


class Transcriber:
    """Owns batch transcription for a recording session."""

    def __init__(
        self,
        bindings: TranscriberBindings | None = None,
        *,
        model_manager: ModelManager | None = None,
        cfg: Config | None = None,
    ) -> None:
        self._bindings = bindings or TranscriberBindings()
        self._model_manager = model_manager or ModelManager()
        self._cfg = cfg or _config_module.config
        self._ready = False
        self._consecutive_failures = 0

    def bind(self, bindings: TranscriberBindings) -> None:
        """Attach UI/runtime callbacks."""
        self._bindings = bindings

    def prepare(self) -> None:
        """Load runtime prerequisites."""
        self._model_manager.prepare()
        self._ready = True

    def preload_batch_model(self) -> None:
        """Warm the daemon-resident Parakeet model before the first real batch.

        Sends a single warm-ping through the daemon (a short silence buffer) so
        the daemon-side parakeet is resident before the first real utterance —
        this process never loads a model itself. This IS scarecrow's startup
        readiness probe (CR-4): if no daemon is listening the ping raises
        loudly, and the caller in ``__main__`` surfaces it and exits rather
        than silently degrading.
        """
        try:
            client.stt_pcm(
                np.zeros(self._cfg.SAMPLE_RATE, dtype=np.float32),
                sample_rate=self._cfg.SAMPLE_RATE,
                model=self._cfg.PARAKEET_MODEL,
            )
        except client.DaemonUnavailable as exc:
            raise RuntimeError(
                "The speech daemon is not running. Install/start it "
                "(see speech-stack's README / `make install-daemon`) "
                "before starting scarecrow."
            ) from exc

    def shutdown(self, timeout: float | None = None) -> None:
        """Mark the transcriber not ready; it owns no model resources."""
        self._ready = False

    def _transcribe_parakeet(self, audio: np.ndarray) -> str:
        """Run Parakeet TDT via the resident speech daemon (M1: daemon-only).

        Never loads a model in this process — the daemon owns it.
        """
        return client.stt_pcm(
            audio,
            sample_rate=self._cfg.SAMPLE_RATE,
            model=self._cfg.PARAKEET_MODEL,
        )["text"]

    # Narrow, closed list of full-transcript hallucination fragments on
    # low-signal audio. Deliberately excludes "two" (a real word, a
    # plausible short answer), "mm"/"mm ah mmhmm" (backchannel assent, same
    # category as "yeah"), and "okay"/"yeah"/"bye"/"thank you" — all are
    # real, meaningful standalone utterances on either side of a call, and
    # dropping them would silently lose real conversation, not just noise.
    _HALLUCINATION_BLACKLIST = frozenset({"you"})

    @staticmethod
    def _is_hallucination(text: str) -> bool:
        """Detect repeated-token hallucination (e.g., 'the the the the')."""
        words = text.split()
        if len(words) >= 3 and len(set(w.lower() for w in words)) == 1:
            return True
        normalized = text.strip().strip(".,!?").strip().lower()
        return normalized in Transcriber._HALLUCINATION_BLACKLIST

    def transcribe_batch(
        self,
        audio: np.ndarray,
        batch_elapsed: int,
        *,
        source: str = "mic",
        emit_callback: bool = True,
        max_retries: int | None = None,
    ) -> str | None:
        """Run parakeet on a drained recorder buffer.

        Returns the transcribed text, empty string if nothing was recognized,
        or None on error. Retries up to max_retries times before giving up
        (defaults to _MAX_RETRIES). Pass max_retries=0 to skip retries, e.g.
        during shutdown. The normal executor-driven path still emits the
        callback so the UI updates via call_from_thread.

        *source* selects which callback to fire: ``"mic"`` dispatches to
        ``on_batch_result``, ``"sys"`` to ``on_sys_batch_result``.

        A :class:`speech_stack.client.Busy` from the daemon is backpressure,
        not a failure (PM-3). It is a logged tick-skip — never retried, never
        counted toward ``consecutive_failures``, never trips the circuit
        breaker — because the next VAD tick catches up. It still fires
        ``on_busy(source)`` so the skip stays user-visible instead of vanishing
        as an indistinguishable silent tick (INV-6). Every OTHER daemon error
        (DaemonUnavailable mid-session, Timeout, GpuAborted, GpuSegfault,
        WorkerError, ConnectionLost) falls through to the existing retry/
        failure path below and is surfaced via ``on_error`` (INV-6: never
        masked, never silently dropped).
        """
        retries = max_retries if max_retries is not None else _MAX_RETRIES
        for attempt in range(retries + 1):
            try:
                text = self._transcribe_parakeet(audio)
                # Success — reset failure tracking
                self._consecutive_failures = 0
                if text and self._is_hallucination(text):
                    log.debug("Filtered hallucination: %r", text)
                    return ""
                if text and emit_callback:
                    if (
                        source == "sys"
                        and self._bindings.on_sys_batch_result is not None
                    ):
                        self._bindings.on_sys_batch_result(text, batch_elapsed)
                    elif self._bindings.on_batch_result is not None:
                        self._bindings.on_batch_result(text, batch_elapsed)
                return text if text else ""
            except _BUSY:
                # Daemon backpressure — skip this tick without counting a failure
                # or retrying. Leaves consecutive_failures untouched so the
                # circuit breaker never trips on backpressure. Returns the
                # "nothing this tick" sentinel (empty string), same as a silent
                # batch; the next VAD tick re-submits.
                log.info(
                    "Daemon busy — skipping %s batch tick (elapsed %ds)",
                    source,
                    batch_elapsed,
                )
                if self._bindings.on_busy is not None:
                    self._bindings.on_busy(source)
                return ""
            except Exception:
                log.exception(
                    "Batch transcription failed (attempt %d/%d)",
                    attempt + 1,
                    retries + 1,
                )
                if attempt < retries:
                    time.sleep(_RETRY_DELAY)

        # All retries exhausted
        self._consecutive_failures += 1
        self._emit_error(
            "batch",
            "Batch transcription failed after retries. Audio is still recording.",
        )
        return None

    @property
    def is_ready(self) -> bool:
        return self._ready

    @property
    def consecutive_failures(self) -> int:
        """Number of consecutive batch transcription failures."""
        return self._consecutive_failures

    def _emit_error(self, source: str, message: str) -> None:
        log.error("%s: %s", source, message)
        if self._bindings.on_error is not None:
            self._bindings.on_error(source, message)

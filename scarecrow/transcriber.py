"""Batch transcription runtime."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from scarecrow import config as _config_module
from scarecrow.config import Config
from scarecrow.runtime import ModelManager

try:
    # The resident speech daemon client, used only when SCARECROW_STT_BACKEND=daemon.
    # Guarded so a missing/uninstalled daemon client can never affect the default
    # (frozen) in-process path. Tests patch ``scarecrow.transcriber.client.stt_pcm``.
    from speech_stack import client
except ImportError:  # pragma: no cover — speech-stack is a hard dependency in practice
    client = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

_MAX_RETRIES = 2  # total attempts = 3 (1 initial + 2 retries)
_RETRY_DELAY = 0.5  # seconds between retries

# Daemon backpressure signal (PM-3). A plain tuple so ``except _BUSY`` catches
# nothing when speech-stack is unavailable (in-process mode) — Busy is a
# non-retryable "try the next tick" skip, never a transcription failure.
_BUSY: tuple[type[BaseException], ...] = (client.Busy,) if client is not None else ()

BatchCallback = Callable[[str, int], None]
ErrorCallback = Callable[[str, str], None]


@dataclass(slots=True)
class TranscriberBindings:
    """Callbacks for UI/runtime integration."""

    on_batch_result: BatchCallback | None = None
    on_sys_batch_result: BatchCallback | None = None
    on_error: ErrorCallback | None = None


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
        self._model_manager = model_manager or ModelManager(cfg=cfg)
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
        """Load the active backend's model eagerly.

        In-process (default): loads parakeet into this process. Daemon mode:
        sends a single warm-ping through the daemon (a short silence buffer) so
        the daemon-side parakeet is resident before the first real utterance —
        it never loads the model in this process. If no daemon is listening the
        ping raises loudly (the caller in ``__main__`` surfaces it and exits),
        because the config value is the manual rollback: install/start the
        daemon, or set ``SCARECROW_STT_BACKEND=inprocess``.
        """
        if self._cfg.STT_BACKEND == "daemon":
            try:
                client.stt_pcm(
                    np.zeros(self._cfg.SAMPLE_RATE, dtype=np.float32),
                    sample_rate=self._cfg.SAMPLE_RATE,
                    model=self._cfg.PARAKEET_MODEL,
                )
            except client.DaemonUnavailable as exc:
                raise RuntimeError(
                    "SCARECROW_STT_BACKEND=daemon but the speech daemon is not "
                    "running. Install/start it, or set "
                    "SCARECROW_STT_BACKEND=inprocess to use the in-process model."
                ) from exc
            return
        self._model_manager.get_parakeet_model()

    def shutdown(self, timeout: float | None = None) -> None:
        """Release runtime resources."""
        self._ready = False
        self._model_manager.release_models()

    def _transcribe_parakeet(self, audio: np.ndarray) -> str:
        """Run Parakeet TDT model on audio. Returns text with punctuation."""
        if self._cfg.STT_BACKEND == "daemon":
            # Route through the resident speech daemon (opt-in). The daemon-side
            # transcribe_pcm is a VERBATIM reproduction of the in-process mel
            # route below (incl. the trailing ``.strip()``), so the returned
            # text matches this path byte-for-byte. Never loads the model here.
            return client.stt_pcm(
                audio,
                sample_rate=self._cfg.SAMPLE_RATE,
                model=self._cfg.PARAKEET_MODEL,
            )["text"]

        import time

        import mlx.core as mx
        from parakeet_mlx.audio import get_logmel

        model = self._model_manager.get_parakeet_model()
        t0 = time.perf_counter()
        with self._model_manager.inference_lock:
            audio_mx = mx.array(audio)
            mel = get_logmel(audio_mx, model.preprocessor_config)
            result = model.generate(mel)[0]
        wall = time.perf_counter() - t0
        audio_s = len(audio) / self._cfg.SAMPLE_RATE
        log.debug(
            "parakeet: %.1fs audio → %.0fms wall (RTF %.4f)",
            audio_s,
            wall * 1000,
            wall / audio_s if audio_s > 0 else 0,
        )
        return result.text.strip() if result.text else ""

    @staticmethod
    def _is_hallucination(text: str) -> bool:
        """Detect repeated-token hallucination (e.g., 'the the the the')."""
        words = text.split()
        return len(words) >= 3 and len(set(w.lower() for w in words)) == 1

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

        Daemon backend only: a :class:`speech_stack.client.Busy` from the daemon
        is backpressure, not a failure (PM-3). It is a logged tick-skip — never
        retried, never counted toward ``consecutive_failures``, never trips the
        circuit breaker — because the next VAD tick catches up. Every OTHER
        daemon error (DaemonUnavailable mid-session, Timeout, GpuAborted,
        GpuSegfault, WorkerError, ConnectionLost) falls through to the existing
        retry/failure path below and is surfaced exactly like an in-process
        failure (INV-6: never masked, never auto-fallen-back to in-process).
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

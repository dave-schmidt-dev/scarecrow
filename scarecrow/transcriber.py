"""Batch transcription runtime."""

from __future__ import annotations

import logging
import math
import threading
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
from scarecrow.runtime_protocol import RuntimeErrorCode
from scarecrow.transcription_models import (
    TranscriptionModelSnapshot,
    is_cohere_nonretryable_error,
    note_cohere_failure,
    resolve_transcription_model,
    validate_stt_response,
)

from .transcript_words import (
    WordSpan,
    aggregate_words,
    normalize_words,
    split_transcription,
)

log = logging.getLogger(__name__)

_MAX_RETRIES = 2  # total attempts = 3 (1 initial + 2 retries)
_RETRY_DELAY = 0.5  # seconds between retries
_SLOW_INFERENCE = 1.0
_SLOW_RESULT_CALLBACK = 0.25
# A mic window whose whole transcript is one token spoken in under this many
# seconds is a click/breath/cough artifact, not speech. Needs word timings.
_MIC_MIN_SINGLE_TOKEN_SECONDS = 0.15

# Bounded STT deadlines (task 1.5 contract, reports/functionality-recovery-
# contract.md §3.1). ``client.stt_pcm``'s own default is 600 s, which is ~3400x
# the measured cost of the largest batch this app can produce (0.176 s for a
# 30 s buffer, warm; see reports/functionality-stt-latency-2026-09-07.json).
# One stalled call at that default occupies the single Metal worker for ten
# minutes and suppresses transcription for BOTH sources while audio keeps
# archiving, so the deadline is the caller's to set, not the daemon's.
STT_DEADLINE = 30.0  # steady state: ~170x the measured 30 s-buffer cost
# The first call after connect may load the model. Measured cold: 1.93 s on an
# idle machine with resident_models=0. Model load is the one step whose cost is
# set by disk and memory pressure rather than audio length, so it gets its own,
# wider allowance rather than sharing the steady-state number.
STT_WARMUP_DEADLINE = 60.0
STT_TIMEOUT_RETRIES = 1  # worst case per batch: 60.5 s, down from ~1800 s
# ``DaemonUnavailable`` is an availability condition, not a transcription
# failure: it must not count toward the circuit breaker (a 2 s daemon blip
# would otherwise cost three dropped batches plus a 60 s cooldown). Connect
# fast-fails in 250 ms, so re-probing on the next tick is nearly free.
UNAVAILABLE_BACKOFF = 2.0

# Daemon backpressure signal (PM-3): a Busy is a non-retryable "try the next
# tick" skip, never a transcription failure.
_BUSY: tuple[type[BaseException], ...] = (client.Busy,)

# Per-exception policy, contract §3.2. Ordered most-specific-first because
# ``ConnectionLost`` subclasses ``WorkerError``: a dict keyed on the class
# would resolve the wrong entry. Each row is (exception, in-call retries,
# counts toward the circuit breaker, loss bucket).
#
# The retry counts for Busy, DaemonUnavailable and the Gpu* pair are set by
# the client's own exception docstrings, not chosen here: DaemonUnavailable is
# documented "Non-retryable by contract", Busy likewise, and Gpu* mean the
# WORKER died (SIGABRT 134 / SIGSEGV 139) — resubmitting the same audio
# immediately can re-trigger the same fault, so the delayed retry comes from
# the coordinator's breaker lease instead.
_ERROR_POLICY: tuple[tuple[type[BaseException], int, bool, str], ...] = (
    (client.ProtocolMismatch, 0, True, "protocol_drops"),
    (client.DaemonUnavailable, 0, False, "unavailable_drops"),
    (client.Timeout, STT_TIMEOUT_RETRIES, True, "timeout_drops"),
    (client.GpuAborted, 0, True, "gpu_drops"),
    (client.GpuSegfault, 0, True, "gpu_drops"),
    (client.ConnectionLost, 1, True, "transport_drops"),
    (client.WorkerError, _MAX_RETRIES, True, "worker_drops"),
)


def _policy_for(exc: BaseException) -> tuple[int, bool, str]:
    """Return (retries, counts_toward_breaker, loss_bucket) for *exc*."""
    if isinstance(exc, client.WorkerError) and is_cohere_nonretryable_error(exc):
        return 0, True, "worker_drops"
    for kind, retries, counts, bucket in _ERROR_POLICY:
        if isinstance(exc, kind):
            return retries, counts, bucket
    return _MAX_RETRIES, True, "failed_drops"


def _log_mic_stt_result(
    batch_elapsed: int,
    audio_seconds: float,
    text: str,
    words: tuple[WordSpan, ...] | None,
    *,
    hallucination: bool,
    tiny: bool,
) -> None:
    """One content-free DEBUG record per mic STT result, never its text.

    ``window_elapsed`` matches the ``mic_vad_drain`` line of the submit that
    produced this result. Token timings are ``nan`` when the daemon sent none;
    ``outcome`` is ``kept``, ``empty``, ``hallucination`` or ``tiny_token``.
    """
    if not log.isEnabledFor(logging.DEBUG):
        return
    first = words[0] if words else None
    outcome = "hallucination" if hallucination else "tiny_token" if tiny else "kept"
    log.debug(
        "mic_stt_result window_elapsed=%.3f audio_s=%.3f tokens=%d "
        "first_token_start=%.3f first_token_s=%.3f chars=%d outcome=%s",
        float(batch_elapsed),
        audio_seconds,
        len(words) if words is not None else len(text.split()),
        first.start if first is not None else math.nan,
        first.end - first.start if first is not None else math.nan,
        len(text),
        outcome if text else "empty",
    )


_SPLIT_UNAVAILABLE = "split_unavailable"
_SPLIT_UNAVAILABLE_MESSAGE = (
    "Speaker split needs a newer speech daemon; lines will not split."
)

BatchCallback = Callable[[str, int], None]
ErrorCallback = Callable[[str, str], None]
# (source, message, stable machine code). Optional so existing on_error
# bindings, which take only (source, message), stay valid.
CodedErrorCallback = Callable[[str, str, str], None]
BusyCallback = Callable[[str], None]
# Non-fatal warning surfacing (e.g. a speech daemon without token timings).
WarningCallback = Callable[[str], None]
# (source, loss bucket, sample count) — see TranscriberBindings.on_loss.
LossCallback = Callable[[str, str, int], None]


class TranscriptionResult(str):
    """Transcribed text carrying optional word spans.

    ``str``-compatible so every existing caller keeps receiving text; only the
    batch job path (``with_tokens=True``) inspects :attr:`words`.
    """

    def __new__(
        cls, text: str, words: tuple[WordSpan, ...] | None = None
    ) -> TranscriptionResult:
        result = super().__new__(cls, text)
        result.words = words
        return result

    @property
    def text(self) -> str:
        return str(self)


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
    # Non-fatal runtime warning (e.g. split_unavailable). Additive: callers
    # that never bind it keep today's behavior unchanged.
    on_warning: WarningCallback | None = None
    # Daemon backpressure (PM-3/INV-6): fired with the batch source ("mic"/
    # "sys") whenever a tick is skipped for Busy. Not a failure — but must
    # stay visible rather than vanish as an indistinguishable silent tick.
    on_busy: BusyCallback | None = None
    # Loss accounting (contract §3.5). Fired once per batch that is discarded
    # after retries, with the source, the contract's loss bucket, and the
    # sample count so the coordinator can total dropped seconds. A drop that
    # is only logged is a silent drop (INV-1).
    on_loss: LossCallback | None = None
    # Set only for a failure that carries a stable machine code. When bound,
    # it replaces on_error for that failure so the code is not dropped and
    # the warning is not emitted twice.
    on_coded_error: CodedErrorCallback | None = None
    # Fired once, with the final exception, before ``on_loss`` for a batch the
    # policy gave up on. Lets a caller tell "not installed yet" from a failure.
    on_failure: Callable[[str, BaseException], None] | None = None


class Transcriber:
    """Owns batch transcription for a recording session."""

    def __init__(
        self,
        bindings: TranscriberBindings | None = None,
        *,
        model_manager: ModelManager | None = None,
        cfg: Config | None = None,
        model_snapshot: TranscriptionModelSnapshot | None = None,
    ) -> None:
        self._bindings = bindings or TranscriberBindings()
        self._model_manager = model_manager or ModelManager()
        self._cfg = cfg or _config_module.config
        self._model_snapshot = model_snapshot or resolve_transcription_model(
            None, self._cfg
        )
        self._ready = False
        self._consecutive_failures = 0
        # In-flight batch counter read by the live summary's admission poll.
        self._pending_batches = 0
        self._pending_lock = threading.Lock()
        # Models a daemon call has completed for, so the first call to each
        # may include a model load and gets STT_WARMUP_DEADLINE. Keyed by the
        # snapshot so a late reply from another session's model never marks
        # this session's model warm.
        self._warmed_models: set[tuple[str, str | None]] = set()
        # Monotonic instant before which submissions should not re-probe after
        # a DaemonUnavailable. Read by BatchCoordinator; never a hard gate here.
        self.unavailable_until: float = 0.0
        # Word spans for the in-flight call on this thread; the batch worker
        # reads them off the worker thread while its callbacks run.
        self._result_words = threading.local()
        # Once per recording: an older daemon lacking token timings is warned
        # about exactly once, not once per batch.
        self._split_warning_emitted = False

    def bind(self, bindings: TranscriberBindings) -> None:
        """Attach UI/runtime callbacks."""
        self._bindings = bindings

    def for_session(self, snapshot: TranscriptionModelSnapshot) -> Transcriber:
        """Return a transcriber owned by one capture session.

        A batch queued by a session runs on the transcriber that session was
        built with, so its model and callbacks never come from a later
        session's Start. The model manager, config and warm-model record are
        shared; the snapshot, bindings and failure counter are the session's.
        """
        child = Transcriber(
            model_manager=self._model_manager,
            cfg=self._cfg,
            model_snapshot=snapshot,
        )
        child._ready = self._ready
        child._warmed_models = self._warmed_models
        return child

    def prepare(self) -> None:
        """Load runtime prerequisites."""
        self._model_manager.prepare()
        self._ready = True
        self._split_warning_emitted = False

    @property
    def _warmed(self) -> bool:
        """Whether the currently bound model has completed a daemon call."""
        return self._warm_key(self._model_snapshot) in self._warmed_models

    @staticmethod
    def _warm_key(snapshot: TranscriptionModelSnapshot) -> tuple[str, str | None]:
        return (snapshot.model, snapshot.revision)

    @property
    def model_snapshot(self) -> TranscriptionModelSnapshot:
        """Frozen transcription model binding active on this transcriber."""
        return self._model_snapshot

    def set_model_snapshot(self, snapshot: TranscriptionModelSnapshot | None) -> None:
        """Bind a session's frozen transcription model snapshot."""
        self._model_snapshot = snapshot or resolve_transcription_model(None, self._cfg)

    def preload_batch_model(self) -> None:
        """Warm the daemon-resident STT model before the first real batch.

        Sends a single warm-ping through the daemon (a short silence buffer) so
        the daemon-side model is resident before the first real utterance —
        this process never loads a model itself. This IS scarecrow's startup
        readiness probe (CR-4): if no daemon is listening the ping raises
        loudly, and the caller in ``__main__`` surfaces it and exits rather
        than silently degrading.
        """
        try:
            response = client.stt_pcm(
                np.zeros(self._cfg.SAMPLE_RATE, dtype=np.float32),
                sample_rate=self._cfg.SAMPLE_RATE,
                model=self._model_snapshot.model,
                timeout=STT_WARMUP_DEADLINE,
            )
            validate_stt_response(response, self._model_snapshot)
            self._warmed_models.add(self._warm_key(self._model_snapshot))
        except client.DaemonUnavailable as exc:
            raise RuntimeError(
                "The speech daemon is not running. Install/start it "
                "(see speech-stack's README / `make install-daemon`) "
                "before starting scarecrow."
            ) from exc

    def shutdown(self, timeout: float | None = None) -> None:
        """Mark the transcriber not ready; it owns no model resources."""
        self._ready = False

    def _transcribe_parakeet(
        self,
        audio: np.ndarray,
        *,
        with_tokens: bool = False,
        snapshot: TranscriptionModelSnapshot | None = None,
        bindings: TranscriberBindings | None = None,
    ) -> str | TranscriptionResult:
        """Run Parakeet TDT via the resident speech daemon (M1: daemon-only).

        Never loads a model in this process — the daemon owns it.

        The deadline is passed explicitly rather than inherited: ``stt_pcm``
        defaults to 600 s, and the client exposes no cancellation, so an
        unbounded call is an unbounded occupancy of the single Metal worker.
        The first call after connect gets the wider warm-up allowance because
        it may include a model load.

        With *with_tokens*, the daemon's vocabulary pieces are folded into
        word spans carried on a :class:`TranscriptionResult`; a daemon that
        does not report ``tokens`` yields a one-per-recording warning.
        """
        snapshot = snapshot or self._model_snapshot
        warm_key = self._warm_key(snapshot)
        timeout = (
            STT_DEADLINE if warm_key in self._warmed_models else STT_WARMUP_DEADLINE
        )
        started = time.monotonic()
        request = {
            "sample_rate": self._cfg.SAMPLE_RATE,
            "model": snapshot.model,
            "timeout": timeout,
        }
        if with_tokens:
            request["with_tokens"] = True
        try:
            response = client.stt_pcm(audio, **request)
        finally:
            duration = max(0.0, time.monotonic() - started)
            if duration >= _SLOW_INFERENCE:
                log.warning(
                    "Slow STT inference: duration=%.3fs audio_seconds=%.3f",
                    duration,
                    len(audio) / max(1, int(self._cfg.SAMPLE_RATE)),
                )
        validate_stt_response(
            response,
            snapshot,
            audio_seconds=len(audio) / max(1, int(self._cfg.SAMPLE_RATE)),
        )
        # Only a completed call proves the model is resident; a failure may
        # well have been the load itself, so the allowance must not be spent.
        self._warmed_models.add(warm_key)
        text = response.get("text", "") if isinstance(response, dict) else ""
        if not with_tokens:
            return text
        if "tokens" not in response:
            self._warn_split_unavailable(bindings or self._bindings)
            return TranscriptionResult(text, None)
        words = normalize_words(aggregate_words(text, response.get("tokens")))
        return TranscriptionResult(text, words)

    def _warn_split_unavailable(self, bindings: TranscriberBindings) -> None:
        """Warn once per recording that word timings are unavailable."""
        if self._split_warning_emitted:
            return
        self._split_warning_emitted = True
        log.warning("%s: %s", _SPLIT_UNAVAILABLE, _SPLIT_UNAVAILABLE_MESSAGE)
        if bindings.on_warning is not None:
            bindings.on_warning(f"{_SPLIT_UNAVAILABLE}: {_SPLIT_UNAVAILABLE_MESSAGE}")
        elif bindings.on_error is not None:
            bindings.on_error(_SPLIT_UNAVAILABLE, _SPLIT_UNAVAILABLE_MESSAGE)

    def _set_last_words(self, words: tuple[WordSpan, ...] | None) -> None:
        self._result_words.value = words

    @property
    def last_words(self) -> tuple[WordSpan, ...] | None:
        """Word spans for the call that ran on this thread, if any."""
        return getattr(self._result_words, "value", None)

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

    @staticmethod
    def _is_tiny_mic_token(
        source: str, text: str, words: tuple[WordSpan, ...] | None
    ) -> bool:
        """True for a mic window that is one token shorter than 0.15 s.

        Uses the word timings the STT result already carries, so it only
        applies when they are present (``with_tokens=True``). System audio is
        never gated, and a multi-word reply always passes.
        """
        if source != "mic" or not words or len(words) != 1:
            return False
        if len(text.split()) != 1:
            return False
        # Millisecond rounding keeps a nominal 0.150 s span out of float noise.
        return round(words[0].end - words[0].start, 3) < _MIC_MIN_SINGLE_TOKEN_SECONDS

    def transcribe_batch(
        self,
        audio: np.ndarray,
        batch_elapsed: int,
        *,
        source: str = "mic",
        emit_callback: bool = True,
        max_retries: int | None = None,
        with_tokens: bool = False,
    ) -> str | None:
        """Run parakeet on a drained recorder buffer.

        Counts the call in :meth:`pending_batches` for the whole in-flight
        window so the live summary scheduler can yield the GPU while STT is
        busy. Semantics are otherwise those of :meth:`_transcribe_batch`.

        ``with_tokens=True`` additionally asks the daemon for vocabulary
        pieces and keeps the folded word spans on the returned
        :class:`TranscriptionResult` (still a ``str``); the default return
        type for existing callers is unchanged.
        """
        with self._pending_lock:
            self._pending_batches += 1
        try:
            result = self._transcribe_batch(
                audio,
                batch_elapsed,
                source=source,
                emit_callback=emit_callback,
                max_retries=max_retries,
                with_tokens=with_tokens,
            )
        finally:
            with self._pending_lock:
                self._pending_batches -= 1
        if result is None:
            return None
        if with_tokens or isinstance(result, str):
            return result
        return getattr(result, "text", None)

    def pending_batches(self) -> int:
        """Number of batch transcriptions currently in flight (thread-safe)."""
        with self._pending_lock:
            return self._pending_batches

    def _transcribe_batch(
        self,
        audio: np.ndarray,
        batch_elapsed: int,
        *,
        source: str = "mic",
        emit_callback: bool = True,
        max_retries: int | None = None,
        with_tokens: bool = False,
    ) -> TranscriptionResult | None:
        """Implementation of :meth:`transcribe_batch` (see its docstring).

        Returns a :class:`TranscriptionResult`, an empty result if nothing was
        recognized, or None on error. Retries up to max_retries times before
        giving up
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
        # ``retries`` is now a CEILING, not the count: the per-exception policy
        # (contract §3.2) may allow fewer. An explicit max_retries=0 (shutdown)
        # still means zero. A Timeout no longer costs three full deadlines.
        ceiling = max_retries if max_retries is not None else _MAX_RETRIES
        # Everything this call needs from its session is read once, here. The
        # owner re-binds this transcriber for the next session, so a reply that
        # arrives after Stop must be validated against the model it was asked
        # for and delivered through the callbacks of the session that asked.
        bindings = self._bindings
        snapshot = self._model_snapshot
        last_exc: BaseException | None = None
        attempt = 0
        counts_toward_breaker = True
        bucket = "failed_drops"
        while True:
            try:
                self._set_last_words(None)
                raw = self._transcribe_parakeet(
                    audio, with_tokens=with_tokens, snapshot=snapshot, bindings=bindings
                )
                text, words = split_transcription(raw)
                text = text or ""
                # Success — reset failure tracking
                if bindings is self._bindings:
                    self._consecutive_failures = 0
                hallucination = bool(text) and self._is_hallucination(text)
                tiny = (
                    bool(text)
                    and not hallucination
                    and self._is_tiny_mic_token(source, text, words)
                )
                if source == "mic":
                    _log_mic_stt_result(
                        batch_elapsed,
                        len(audio) / max(1, int(self._cfg.SAMPLE_RATE)),
                        text,
                        words,
                        hallucination=hallucination,
                        tiny=tiny,
                    )
                if hallucination:
                    log.debug("Filtered hallucinated STT result")
                    return TranscriptionResult("")
                if tiny:
                    log.debug(
                        "Dropped tiny single-token mic window: duration=%.3fs",
                        words[0].end - words[0].start,
                    )
                    return TranscriptionResult("")
                if not text:
                    words = None
                self._set_last_words(words)
                if text and emit_callback:
                    callback = (
                        bindings.on_sys_batch_result
                        if source == "sys"
                        else bindings.on_batch_result
                    )
                    if callback is None and source == "sys":
                        callback = bindings.on_batch_result
                    if callback is not None:
                        started = time.monotonic()
                        try:
                            callback(text, batch_elapsed)
                        finally:
                            duration = max(0.0, time.monotonic() - started)
                            if duration >= _SLOW_RESULT_CALLBACK:
                                log.warning(
                                    "Slow STT result callback: source=%s "
                                    "duration=%.3fs",
                                    source,
                                    duration,
                                )
                return TranscriptionResult(text, words)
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
                if bindings.on_busy is not None:
                    bindings.on_busy(source)
                # The window was already drained from the recorder, so a
                # skipped tick is lost audio and must be counted (INV-1).
                if bindings.on_loss is not None:
                    bindings.on_loss(source, "busy_skips", len(audio))
                return TranscriptionResult("")
            except Exception as exc:
                last_exc = exc
                policy_retries, counts_toward_breaker, bucket = _policy_for(exc)
                allowed = min(policy_retries, ceiling)
                log.exception(
                    "Batch transcription failed (attempt %d/%d, %s)",
                    attempt + 1,
                    allowed + 1,
                    bucket,
                )
                if isinstance(exc, client.DaemonUnavailable):
                    self.unavailable_until = time.monotonic() + UNAVAILABLE_BACKOFF
                if attempt >= allowed:
                    break
                attempt += 1
                time.sleep(_RETRY_DELAY)

        # Retries exhausted (or the policy allowed none).
        if counts_toward_breaker and bindings is self._bindings:
            # A reply that outlived its session must not trip the next one.
            self._consecutive_failures += 1
        if last_exc is not None:
            note_cohere_failure(last_exc)
        if bindings.on_failure is not None and last_exc is not None:
            bindings.on_failure(source, last_exc)
        if bindings.on_loss is not None:
            bindings.on_loss(source, bucket, len(audio))
        self._emit_error(
            "batch",
            "Live transcription missed some audio. Recording continues; "
            "missed audio is retried after Stop.",
            code=RuntimeErrorCode.TRANSCRIPTION_GAP.value,
            bindings=bindings,
        )
        return None

    @property
    def is_ready(self) -> bool:
        return self._ready

    @property
    def consecutive_failures(self) -> int:
        """Number of consecutive batch transcription failures."""
        return self._consecutive_failures

    def _emit_error(
        self,
        source: str,
        message: str,
        *,
        code: str | None = None,
        bindings: TranscriberBindings | None = None,
    ) -> None:
        bindings = bindings or self._bindings
        log.error("%s: %s", source, message)
        coded = bindings.on_coded_error
        if code is not None and coded is not None:
            coded(source, message, code)
            return
        if bindings.on_error is not None:
            bindings.on_error(source, message)

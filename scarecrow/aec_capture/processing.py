"""EchoCancelledCapture's audio callback and AEC processing loop."""

from __future__ import annotations

import contextlib
import queue
import threading
import time

import numpy as np

from scarecrow import thread_priority
from scarecrow.audio_util import frame_rms

from .components import AECTerminalError, AECTerminalOutcome
from .constants import APM_SAMPLE_RATE, FRAME_SAMPLES, log


class ProcessingMixin:
    """EchoCancelledCapture's audio callback and AEC processing loop."""

    @contextlib.contextmanager
    def _open_admission(self):
        """Keep aggregate ownership while a noncancellable open is in flight."""
        with self._callback_condition:
            if self._terminal_outcome is not None and not self._terminal_outcome.ok:
                raise AECTerminalError(self._terminal_outcome)
            if self._terminal_requested or self._opens_inflight:
                raise RuntimeError("AEC source open is fenced or already in flight")
            self._opens_inflight += 1
            self._opening_thread = threading.current_thread()
            self._terminal_outcome = None
        try:
            yield
        finally:
            with self._callback_condition:
                self._opens_inflight -= 1
                self._opening_thread = None
                self._callback_condition.notify_all()

    def _fence_callbacks(self, deadline: float, *, terminal: bool = True) -> bool:
        """Reject new effects and wait for all already-admitted callbacks."""
        with self._callback_condition:
            self._callback_admission = False
            if terminal:
                self._terminal_requested = True
            while self._callbacks_inflight or self._opens_inflight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._callback_condition.wait(timeout=remaining)
            return True

    def _stop_processing_thread(self, deadline: float | None = None):
        """Drain accepted pairs and corpus work through one absolute deadline."""
        deadline = time.monotonic() + 4.0 if deadline is None else deadline
        fenced = self._fence_callbacks(deadline)
        with self._callback_condition:
            callbacks = self._callbacks_inflight == 0
            opens = self._opens_inflight == 0
        dsp = self._processing_thread
        if fenced:
            self._processing_stop.set()
            if dsp is not None:
                dsp.join(timeout=max(0.0, deadline - time.monotonic()))
        dsp_done = opens and (dsp is None or not dsp.is_alive())
        corpus = self._corpus_thread
        if fenced and dsp_done:
            self._corpus_stop.set()
            if corpus is not None:
                corpus.join(timeout=max(0.0, deadline - time.monotonic()))
        corpus_done = corpus is None or not corpus.is_alive()
        if fenced and dsp_done:
            self._processing_thread = None
            self._queue = None
        if dsp_done and corpus_done:
            self._corpus_thread = None
            self._corpus_queue = None
            self._corpus_worker_queue = None
        with self._callback_condition:
            errors = tuple(self._callback_errors) + tuple(self._dsp_errors)
        return AECTerminalOutcome(
            callbacks_terminated=callbacks,
            opens_terminated=opens,
            dsp_terminated=dsp_done,
            corpus_terminated=corpus_done,
            deadline_exceeded=time.monotonic() > deadline
            or not (callbacks and opens and dsp_done and corpus_done),
            near_residual_samples=len(self._near_carry)
            if fenced and dsp_done
            else None,
            far_residual_samples=len(self._far_carry) if fenced and dsp_done else None,
            errors=errors,
            corpus_errors=tuple(self._corpus_errors),
            corpus_archive_closed=self._corpus_archive_closed,
        )

    # -- capture path ------------------------------------------------------

    def _callback(self, indata: np.ndarray, _frames: int, _time, status) -> None:
        """PortAudio callback — must stay fast, no DSP here."""
        callback_entry_ns = time.monotonic_ns()
        with self._callback_condition:
            if not self._callback_admission:
                return
            self._callbacks_inflight += 1
        try:
            self._callback_inner(indata, status, callback_entry_ns=callback_entry_ns)
        except Exception as exc:
            with self._callback_condition:
                if len(self._callback_errors) < self._callback_errors.maxlen:
                    self._callback_errors.append(f"callback: {exc}")
            if self._support_archive is not None:
                self._support_archive.invalidate("callback processing exception")
            log.exception("Unexpected error in AEC audio callback")
        finally:
            with self._callback_condition:
                self._callbacks_inflight -= 1
                self._callback_condition.notify_all()

    def _callback_inner(
        self, indata: np.ndarray, status, *, callback_entry_ns=None
    ) -> None:
        if type(callback_entry_ns) is not int or callback_entry_ns <= 0:
            callback_entry_ns = time.monotonic_ns()
        if not self._first_callback_received:
            self._first_callback_monotonic_ns = callback_entry_ns
        self._last_callback_time = callback_entry_ns / 1_000_000_000
        self._first_callback_received = True
        if status:
            if "input overflow" in str(status).lower():
                self._input_overflows += 1
            log.warning("AEC aggregate stream status: %s", status)

        with self._lock:
            mic_paused = self._mic_paused
            far_paused = self._far_paused
        holder = self._far_sink_holder
        boundary = getattr(holder, "boundary", None)
        epoch = boundary.epoch if boundary is not None else None
        overflow = bool(status and "input overflow" in str(status).lower())
        support = self._support_archive
        callback_id = None
        if support is not None:
            callback_id = support.callback_extent(
                len(indata),
                epoch=epoch,
                mic_muted=mic_paused,
                far_muted=far_paused,
                overflow=overflow,
                skipped="both_muted" if mic_paused and far_paused else None,
            )
        if mic_paused and far_paused:
            return

        mic_channels = self._mic_channels
        self._record_callback_silence_diagnostic(indata, mic_channels)
        far_block = np.ascontiguousarray(
            indata[:, mic_channels:].mean(axis=1), dtype=np.float32
        )
        if not far_paused:
            self._tee_far_frames(far_block)
        if boundary is not None and not boundary.reference_ready:
            far_block = np.zeros_like(far_block)
        if far_paused:
            far_block = np.zeros_like(far_block)
        if not mic_paused:
            mic_block = np.ascontiguousarray(
                indata[:, :mic_channels].mean(axis=1), dtype=np.float32
            )
            # Before APM: its noise suppression treats a call-mode-quiet mic
            # (about -63 dBFS) as noise. See scarecrow/mic_call_mode.py.
            level = float(getattr(self._cfg, "MIC_CALL_MODE_GAIN", 1.0))
            if level != 1.0:
                mic_block = np.clip(mic_block * level, -1.0, 1.0).astype(np.float32)
        else:
            # Keep the near stream frame-for-frame with the live far stream
            # while muted.  An empty near block lets the far resampler/carry
            # run ahead, so the first unmuted block is paired with stale
            # system audio and AEC can feed that audio into the mic lane.
            mic_block = np.zeros_like(far_block)
        if self._queue is not None and (not mic_paused or not far_paused):
            try:
                # Carry the pause bit through the queue: the processing thread
                # may observe a later resume before this callback's block is
                # processed, but muted output must never enter the STT buffer.
                self._queue.put_nowait(
                    (mic_block, far_block, mic_paused, epoch, callback_id)
                )
            except queue.Full:
                self._queue_drops += 1
                if support is not None:
                    support.record_event(
                        "dsp_queue_drop",
                        callback_id=callback_id,
                        callback_frames=len(indata),
                        resampled_output_frames=None,
                        reason="bounded DSP queue full",
                    )

    def _arm_callback_silence_diagnostic(self) -> None:
        """Count exact zero samples for a bounded restarted-stream window."""
        self._callback_silence_diagnostic = {
            "active": True,
            "callbacks": 0,
            "mic_samples": 0,
            "mic_exact_zero_samples": 0,
            "system_samples": 0,
            "system_exact_zero_samples": 0,
        }

    def _record_callback_silence_diagnostic(self, indata, mic_channels: int) -> None:
        diagnostic = self._callback_silence_diagnostic
        if not diagnostic["active"]:
            return
        mic = indata[:, :mic_channels]
        system = indata[:, mic_channels:]
        diagnostic["callbacks"] += 1
        diagnostic["mic_samples"] += int(mic.size)
        diagnostic["mic_exact_zero_samples"] += int(np.count_nonzero(mic == 0))
        diagnostic["system_samples"] += int(system.size)
        diagnostic["system_exact_zero_samples"] += int(np.count_nonzero(system == 0))
        if diagnostic["callbacks"] >= 100:
            diagnostic["active"] = False
            log.debug(
                "aec_restart_callback_silence callbacks=%d mic_samples=%d "
                "mic_exact_zero_samples=%d system_samples=%d "
                "system_exact_zero_samples=%d",
                diagnostic["callbacks"],
                diagnostic["mic_samples"],
                diagnostic["mic_exact_zero_samples"],
                diagnostic["system_samples"],
                diagnostic["system_exact_zero_samples"],
            )

    @property
    def drop_counts(self) -> dict[str, int]:
        """Blocks lost before AEC: device overflows and a full DSP queue."""
        return {
            "input_overflow": self._input_overflows,
            "queue_full": self._queue_drops,
        }

    def _tee_far_frames(self, far_block: np.ndarray) -> None:
        """Hand raw far frames to the holder's current sink without waiting.

        Delivery goes through ``holder.deliver`` rather than a read-then-call
        on ``holder.target``: the read and the call must not be separable by a
        rotation swap, or the frame lands in neither segment (see
        ``FarFrameSinkHolder``). Uncontended in the common case -- only a live
        rotation makes this wait, and only for one hand-off.
        """
        holder = self._far_sink_holder
        if holder is None:
            return
        try:
            delivered = holder.deliver(far_block)
        except Exception as exc:
            with self._callback_condition:
                if len(self._callback_errors) < self._callback_errors.maxlen:
                    self._callback_errors.append(f"far tee: {exc}")
            log.exception("AEC far-frame tee failed (INV-6)")
            return
        if not delivered and holder.required and not self._far_sink_warned:
            self._far_sink_warned = True
            if holder.target is None:
                log.error("AEC far-frame tee has no active system-audio sink (INV-6)")
            else:
                # A sink exists; the routing fence withheld the frame. A saved
                # app filter that cannot be verified keeps it withheld.
                log.warning(
                    "AEC far frames withheld by the system-audio routing fence "
                    "(INV-6); system audio records silence until routing is "
                    "verified or All is chosen"
                )

    def _processing_loop(self) -> None:
        # A starved loop fills the bounded queue and drops live audio.
        thread_priority.raise_current_thread_for_capture()
        q = self._queue
        if q is None:
            return
        while True:
            try:
                item = q.get(timeout=0.02)
            except queue.Empty:
                if self._processing_stop.is_set():
                    break
                continue
            try:
                if item is None:
                    break
                self._process_pair(*item)
            except Exception as exc:
                with self._callback_condition:
                    if len(self._dsp_errors) < self._dsp_errors.maxlen:
                        self._dsp_errors.append(f"DSP: {exc}")
                if self._support_archive is not None:
                    self._support_archive.record_event(
                        "dsp_exception",
                        callback_id=item[4]
                        if item is not None and len(item) > 4
                        else None,
                        exception=type(exc).__name__,
                    )
                log.exception("AEC processing loop error")
            finally:
                q.task_done()

    def _process_pair(
        self,
        mic_block: np.ndarray,
        far_block: np.ndarray,
        mic_paused: bool = False,
        policy_epoch: int | None = None,
        callback_id: str | None = None,
    ) -> None:
        boundary = getattr(self._far_sink_holder, "boundary", None)
        if boundary is not None:
            with boundary.processing(policy_epoch) as allowed:
                if getattr(self, "_processed_policy_epoch", None) != boundary.epoch:
                    if self._support_archive is not None:
                        self._support_archive.record_event(
                            "policy_epoch_boundary",
                            previous_epoch=getattr(
                                self, "_processed_policy_epoch", None
                            ),
                            epoch=boundary.epoch,
                            callback_id=callback_id,
                            near_carry_samples=len(self._near_carry),
                            far_carry_samples=len(self._far_carry),
                            near_resampler_tail=self._near_resampler._carry_sample
                            is not None,
                            far_resampler_tail=self._far_resampler._carry_sample
                            is not None,
                            near_carry_callback_extents=[
                                list(row) for row in self._near_provenance_carry
                            ],
                            padded=False,
                        )
                    self._near_resampler.reset()
                    self._far_resampler.reset()
                    self._near_carry = self._far_carry = np.zeros(0, dtype=np.float32)
                    self._near_provenance_carry.clear()
                    self._processed_policy_epoch = boundary.epoch
                if not allowed:
                    far_block = np.zeros_like(far_block)
                self._process_pair_current(
                    mic_block, far_block, mic_paused, callback_id, boundary.epoch
                )
            return
        self._process_pair_current(
            mic_block, far_block, mic_paused, callback_id, policy_epoch
        )

    def _process_pair_current(
        self, mic_block, far_block, mic_paused, callback_id=None, policy_epoch=None
    ):
        near_16k = self._near_resampler.push(mic_block)
        far_16k = self._far_resampler.push(far_block)
        if self._support_archive is not None and len(near_16k):
            self._append_near_provenance(callback_id, len(near_16k))
            self._support_archive.record_event(
                "resampled_extent",
                callback_id=callback_id,
                input_frames=len(mic_block),
                output_frames=len(near_16k),
                epoch=policy_epoch,
            )
        self._near_carry = np.concatenate([self._near_carry, near_16k])
        self._far_carry = np.concatenate([self._far_carry, far_16k])

        n_frames = min(len(self._near_carry), len(self._far_carry)) // FRAME_SAMPLES
        frame_error = None
        for i in range(n_frames):
            s = i * FRAME_SAMPLES
            e = s + FRAME_SAMPLES
            near_chunk = self._near_carry[s:e]
            far_chunk = self._far_carry[s:e]
            # 10ms guard: a non-exact-FRAME_SAMPLES AudioFrame is a Rust
            # SIGABRT (aec3_ceiling.py's module docstring), not a catchable
            # exception -- the slicing above guarantees exact-length frames,
            # this is defense-in-depth against a future refactor breaking that.
            if len(near_chunk) != FRAME_SAMPLES or len(far_chunk) != FRAME_SAMPLES:
                raise RuntimeError(
                    f"AEC frame guard violated: near={len(near_chunk)} "
                    f"far={len(far_chunk)}, expected {FRAME_SAMPLES} samples "
                    "each -- refusing to risk an APM SIGABRT"
                )
            callback_extents = self._take_near_provenance(FRAME_SAMPLES)
            try:
                self._process_frame(
                    near_chunk,
                    far_chunk,
                    retain_output=not mic_paused,
                    callback_extents=callback_extents,
                    policy_epoch=policy_epoch,
                )
            except Exception as exc:
                frame_error = frame_error or exc
                if self._support_archive is not None:
                    self._support_archive.record_event(
                        "dsp_frame_failure",
                        callback_extents=[list(row) for row in callback_extents],
                        exception=type(exc).__name__,
                        output_frames=None,
                        padded=False,
                    )

        used = n_frames * FRAME_SAMPLES
        self._near_carry = self._near_carry[used:]
        self._far_carry = self._far_carry[used:]
        if frame_error is not None:
            raise frame_error

    def _append_near_provenance(self, callback_id, samples: int) -> None:
        """Keep bounded run-length callback ownership alongside the near carry."""
        if callback_id is None:
            self._support_archive.invalidate("callback provenance identity missing")
            self._support_archive.record_event(
                "callback_provenance_missing", samples=samples
            )
            return
        if (
            self._near_provenance_carry
            and self._near_provenance_carry[-1][0] == callback_id
        ):
            previous, count = self._near_provenance_carry[-1]
            self._near_provenance_carry[-1] = (previous, count + samples)
        else:
            self._near_provenance_carry.append((callback_id, samples))

    def _take_near_provenance(self, samples: int):
        """Consume exact resampled extents for one APM frame, without padding."""
        remaining = samples
        result = []
        while remaining and self._near_provenance_carry:
            callback_id, count = self._near_provenance_carry[0]
            used = min(remaining, count)
            result.append((callback_id, used))
            remaining -= used
            if used == count:
                self._near_provenance_carry.pop(0)
            else:
                self._near_provenance_carry[0] = (callback_id, count - used)
        if remaining and self._support_archive is not None:
            self._support_archive.invalidate("resampled callback provenance gap")
            self._support_archive.record_event(
                "resampled_provenance_gap",
                missing_output_frames=remaining,
                padded=False,
            )
        return tuple(result)

    def _process_frame(
        self,
        near_f32: np.ndarray,
        far_f32: np.ndarray,
        *,
        retain_output: bool = True,
        callback_extents=(),
        policy_epoch=None,
    ) -> None:
        near_i16 = np.clip(near_f32 * 32767.0, -32768, 32767).astype(np.int16)
        near_input_pcm = near_i16.tobytes()
        far_i16 = np.clip(far_f32 * 32767.0, -32768, 32767).astype(np.int16)

        far_frame = self._rtc.AudioFrame(
            far_i16.tobytes(), APM_SAMPLE_RATE, 1, FRAME_SAMPLES
        )
        near_frame = self._rtc.AudioFrame(
            near_input_pcm, APM_SAMPLE_RATE, 1, FRAME_SAMPLES
        )
        # far (reverse/reference stream) BEFORE near -- proven order in
        # benchmarks/aec_spike/aec3_ceiling.py's _run_apm.
        self._apm.process_reverse_stream(far_frame)
        self._apm.process_stream(near_frame)

        support_span = None
        if self._support_archive is not None:
            support_span = self._support_archive.submit_frame(
                near_input_pcm,
                callback_extents=tuple(callback_extents),
                epoch=policy_epoch,
                muted=not retain_output,
            )

        # The muted near frames above are still consumed by AEC so its
        # reference stream remains aligned, but they are never admitted to
        # the transcription buffer or optional corpus sink.
        if not retain_output:
            return

        cleaned_i16 = np.frombuffer(near_frame.data, dtype=np.int16)
        cleaned_f32 = cleaned_i16.astype(np.float32) / 32768.0

        # RMS from the pre-gain cleaned signal, mirroring AudioRecorder's
        # pre-gain RMS convention (recorder.py's _callback_inner), then
        # discounted by the far-end level so residual speaker bleed does not
        # score as speech (row 0t). With no far signal (no system audio)
        # this is exactly the cleaned RMS.
        rms = self._residual.near_energy(frame_rms(cleaned_f32), frame_rms(far_f32))

        # cfg.MIC_GAIN applied exactly as the recorder applies it (PM-8),
        # adapted to this path's float32 domain (recorder gains in int16).
        gain = self._cfg.MIC_GAIN
        if gain != 1.0:
            gained = np.clip(cleaned_f32 * gain, -1.0, 1.0).astype(np.float32)
        else:
            gained = cleaned_f32

        # Opt-in post-AEC corpus capture (Config.AEC_CAPTURE_CORPUS, task
        # A.2): non-blocking hand-off to the dedicated aec-corpus-writer
        # thread -- .copy() because `gained` may alias a reused frame
        # buffer. A full queue (task A.4) drops the OLDEST pending frame
        # rather than the newest -- see _handle_corpus_queue_full -- and
        # this never blocks / never raises into this (aec-processing)
        # thread (INV-6).
        if self._corpus_queue is not None:
            try:
                self._corpus_queue.put_nowait(gained.copy())
            except queue.Full:
                self._handle_corpus_queue_full(gained)

        if support_span is None:
            self._buffer.append(gained, rms)
        else:
            self._buffer.append_with_spans(gained, rms, support_span)

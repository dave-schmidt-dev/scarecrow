"""System audio capture — WAV recording + transcription buffer.

Captures system audio for archival (WAV) and exposes drain methods for
VAD-driven transcription, mirroring AudioRecorder's buffer interface.
Stereo input is downmixed to mono for Parakeet.

This capture's open stream can be silently killed by a PortAudio re-init
elsewhere in the process (``sd._terminate()``/``sd._initialize()``); re-verify
that hazard with ``scripts/repro_portaudio_reinit_kills_streams.py``.

# TODO: extract shared AudioBuffer with recorder.py
"""

from __future__ import annotations

import contextlib
import logging
import os
import queue
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Callable

    import sounddevice as sd
    import soundfile as sf

log = logging.getLogger(__name__)

# Liveness watchdog: no audio callback within this many seconds -> not alive.
# Mirrors EchoCancelledCapture.STALENESS_THRESHOLD_SECONDS (aec_capture.py) --
# a fixed threshold (not a cfg field) is fine for the "stream went dead" check.
STALENESS_THRESHOLD_SECONDS = 2.0


def find_system_audio_device(name: str = "BlackHole") -> int | None:
    """Find an input device by name substring (case-insensitive).

    Returns the sounddevice device index, or None if no match found.
    """
    import sounddevice as sd

    for i, dev in enumerate(sd.query_devices()):
        if dev["max_input_channels"] > 0 and name.lower() in dev["name"].lower():
            return i
    return None


class SystemAudioCapture:
    """Audio capture for a named device with transcription buffer.

    Writes all channels to a WAV file and exposes drain methods for
    VAD-driven transcription. Stereo is downmixed to mono for the
    transcription buffer. The writer thread pattern mirrors AudioRecorder
    (sentinel protocol, SoundFile ownership by the writer thread).
    """

    def __init__(self, output_path: Path, *, device: int) -> None:
        import sounddevice as sd

        self._output_path = output_path
        self._device = device

        dev_info = sd.query_devices(device)
        self._sample_rate = int(dev_info["default_samplerate"])
        self._channels: int = dev_info["max_input_channels"]
        if self._channels > 2:
            log.warning(
                "System audio device has %d channels (expected 1-2); "
                "downmix to mono may be lossy",
                self._channels,
            )

        self._stream: sd.InputStream | None = None
        self._sound_file: sf.SoundFile | None = None
        self._write_queue: queue.Queue[tuple[str, np.ndarray] | None] = queue.Queue(
            maxsize=600
        )
        self._writer_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._recording = False
        self._paused = False
        self._held_peak: float = 0.0
        self._peak_decay: float = 0.15
        self._held_rms: float = 0.0
        self._rms_decay: float = 0.05
        self._gain: float = 1.0
        self._start_monotonic: float = 0.0
        # Liveness state: timestamp of the most recent callback and whether any
        # callback has arrived since (re)start. A later watchdog reads these via
        # is_alive/has_received_callback to recover a silently-dead stream.
        self._last_callback_time: float = 0.0
        self._first_callback_received: bool = False

        # Durable-close contract (INV-2: one owner closes; INV-1: no read until closed)
        self._writer_join_timeout: float = 5.0
        self._durable_close: bool = False
        self._close_failed: bool = False
        self._writer_crashed: bool = False
        self._incomplete_marker_path: Path | None = None
        self._disk_write_failed: bool = False
        self._frames_dropped: int = 0

        # Transcription buffer — mono int16 chunks + per-chunk RMS
        self._audio_chunks: list[np.ndarray] = []
        self._chunk_energies: list[float] = []
        self._buffer_lock = threading.Lock()
        self._stt_sample_rate: int = 16000

    def start(self) -> None:
        """Open stream on the configured device and start recording."""
        import sounddevice as sd
        import soundfile as sf

        if self._recording:
            return

        self._sound_file = sf.SoundFile(
            self._output_path,
            mode="w",
            samplerate=self._sample_rate,
            channels=self._channels,
            subtype="PCM_16",
        )

        # Reset durable-close flags for this recording run
        self._durable_close = False
        self._close_failed = False
        self._writer_crashed = False
        self._disk_write_failed = False
        self._frames_dropped = 0

        # Create incomplete marker — present means WAV has NOT been durably closed
        self._incomplete_marker_path = self._output_path.with_name(
            self._output_path.name + ".incomplete"
        )
        with contextlib.suppress(OSError):
            self._incomplete_marker_path.write_text(f"pid={os.getpid()}\n")

        while not self._write_queue.empty():
            try:
                self._write_queue.get_nowait()
            except queue.Empty:
                break

        # Clear transcription buffer from any prior run
        with self._buffer_lock:
            self._audio_chunks.clear()
            self._chunk_energies.clear()

        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            name="sys-wav-writer",
            daemon=True,
        )
        self._writer_thread.start()

        try:
            self._stream = sd.InputStream(
                samplerate=self._sample_rate,
                channels=self._channels,
                dtype="int16",
                device=self._device,
                callback=self._callback,
            )

            with self._lock:
                self._recording = True
                self._paused = False

            self._start_monotonic = time.monotonic()
            self._last_callback_time = time.monotonic()
            self._first_callback_received = False
            self._stream.start()
        except Exception:
            # INV-4: failed start() must not leak the SoundFile fd or writer thread.
            with self._lock:
                self._recording = False
            if self._stream is not None:
                with contextlib.suppress(Exception):
                    self._stream.stop()
                    self._stream.close()
                self._stream = None
            # Signal the writer to drain + close the SoundFile it owns, then join it.
            if self._writer_thread is not None:
                self._write_queue.put(None)
                self._writer_thread.join(timeout=self._writer_join_timeout)
                if not self._writer_thread.is_alive():
                    self._writer_thread = None
            raise

    def stop(self) -> Path:
        """Stop recording, close stream and file.

        NOTE: Does NOT clear _audio_chunks — shutdown code may still need
        to drain the transcription buffer after stopping the stream.
        """
        with self._lock:
            self._recording = False

        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                log.exception("Error closing sys audio stream")
            self._stream = None

        if self._writer_thread is not None:
            self._write_queue.put(None)
            self._writer_thread.join(timeout=self._writer_join_timeout)
            if self._writer_thread.is_alive():
                # Writer still draining — do NOT touch the SoundFile (INV-2).
                # Leave the .incomplete marker so downstream refuses the partial
                # WAV (INV-1).
                log.error(
                    "Writer thread did not exit within %.1fs; segment left incomplete",
                    self._writer_join_timeout,
                )
                self._disk_write_failed = True
            else:
                self._writer_thread = None

        return self._output_path

    def restart_stream(
        self, device_index: int, on_phase: Callable[[str], None] | None = None
    ) -> None:
        """Reopen the capture stream in place against ``device_index``.

        Lightweight recovery for a callback-staleness stall (the stream stopped
        delivering callbacks without raising). Closes the current stream and
        opens a fresh ``sd.InputStream`` on the caller-supplied device, using
        the same sample rate / channels / dtype as ``start()``. Mirrors
        ``AudioRecorder.restart_stream()`` and
        ``EchoCancelledCapture.restart_stream()``.

        The caller passes ``device_index`` rather than reusing ``self._device``
        so recovery can follow a device that has moved to a new sounddevice
        index. The writer thread and its SoundFile are left untouched -- only
        the audio stream feeding them is cycled.

        ``on_phase`` mirrors ``EchoCancelledCapture.restart_stream``'s hook of
        the same name (see that docstring for the cross-kill it exists to
        localize): called with ``"pre_close"`` / ``"closed"`` / ``"opened"`` /
        ``"started"`` at each boundary of the cycle, exceptions suppressed,
        no behavioural effect. Note this method runs OFF the Textual event
        loop (``ScarecrowApp._rotate_sys_capture`` dispatches it via
        ``_run_teardown_off_loop`` because ``sd.InputStream()`` can block for
        tens of seconds after a PortAudio re-init, INV-3), whereas the AEC's
        tier-1 restart runs on-loop -- so the two stream cycles genuinely can
        overlap in wall-clock time.
        """
        import sounddevice as sd

        def _phase(name: str) -> None:
            # Diagnostic hook must never be able to break a recovery (INV-4).
            if on_phase is not None:
                with contextlib.suppress(Exception):
                    on_phase(name)

        _phase("pre_close")
        if self._stream is not None:
            with contextlib.suppress(Exception):
                self._stream.stop()
                self._stream.close()
            self._stream = None
        _phase("closed")

        stream = sd.InputStream(
            samplerate=self._sample_rate,
            channels=self._channels,
            dtype="int16",
            device=device_index,
            callback=self._callback,
        )
        _phase("opened")
        # Assign BEFORE start(): if start() raises, self._stream must still
        # reference the constructed (if unstarted) stream so a subsequent
        # stop() actually closes it instead of leaking the PortAudio handle in
        # an orphaned local variable (INV-4 -- the same ordering bug already
        # found and fixed in EchoCancelledCapture.restart_stream).
        self._stream = stream
        self._device = device_index
        self._first_callback_received = False
        self._start_monotonic = time.monotonic()
        # Deliberately NOT resetting _last_callback_time here (unlike
        # EchoCancelledCapture.restart_stream): is_alive has no thread/handle
        # fallback on this class, so stamping it fresh would read the
        # restarted stream as alive for a full staleness window even if the
        # restart itself didn't actually revive it -- masking a still-dead
        # stream from a watchdog. Leaving it stale means is_alive only flips
        # True once a real post-restart callback arrives.
        stream.start()
        _phase("started")

    @property
    def is_durably_closed(self) -> bool:
        """True iff the writer thread flushed and closed the WAV cleanly.

        Downstream (compress/diarize/summarize) MUST NOT read the WAV until
        this is True. False after stop() means the writer hung or the close
        failed — the segment is incomplete and must not be treated as final.
        """
        return self._durable_close

    def pause(self) -> None:
        """Pause capture without stopping the writer thread or closing the file.

        Stops the underlying ``sd.InputStream`` (if one is open) and sets the
        paused flag; the writer thread and SoundFile are left untouched, so
        ``resume()`` can restart the stream in place. No-op on the stream if
        called before ``start()``.
        """
        with self._lock:
            self._paused = True
        if self._stream is not None:
            self._stream.stop()

    def resume(self) -> None:
        """Resume capture after a prior ``pause()``.

        Restarts the underlying ``sd.InputStream`` (if one is open) and
        clears the paused flag.
        """
        with self._lock:
            self._paused = False
        if self._stream is not None:
            self._stream.start()

    @property
    def peak_level(self) -> float:
        """Held peak audio level, 0.0 to 1.0. Decays on each read."""
        with self._lock:
            level = self._held_peak
            self._held_peak = max(0.0, self._held_peak - self._peak_decay)
            return level

    @property
    def rms_level(self) -> float:
        """Held RMS audio level, 0.0 to 1.0. Decays on each read."""
        with self._lock:
            level = self._held_rms
            self._held_rms = max(0.0, self._held_rms - self._rms_decay)
            return level

    @property
    def is_recording(self) -> bool:
        """True while the capture is active, from start() until stop()."""
        return self._recording

    @property
    def disk_write_failed(self) -> bool:
        """True if a sys-audio disk write failed or the writer hung on stop()."""
        return self._disk_write_failed

    @property
    def frames_dropped(self) -> int:
        """Count of audio frames dropped because the writer queue was full."""
        return self._frames_dropped

    # -- Transcription buffer -------------------------------------------------

    def _finalize_audio(self, chunks: list[np.ndarray]) -> np.ndarray:
        """Concatenate mono int16 chunks → float32, downsampled to STT rate."""
        combined = np.concatenate(chunks, axis=0).reshape(-1)
        audio = combined.astype(np.float32) / 32768.0
        if self._sample_rate != self._stt_sample_rate:
            duration = len(audio) / self._sample_rate
            new_length = int(duration * self._stt_sample_rate)
            old_times = np.linspace(0, duration, num=len(audio), endpoint=False)
            new_times = np.linspace(0, duration, num=new_length, endpoint=False)
            audio = np.interp(new_times, old_times, audio).astype(np.float32)
        return audio

    def drain_buffer(self) -> np.ndarray | None:
        """Return accumulated audio since last drain, or None if empty.

        Audio is returned as float32 normalized to [-1, 1] at 16kHz.
        """
        with self._buffer_lock:
            if not self._audio_chunks:
                return None
            chunks = self._audio_chunks.copy()
            self._audio_chunks.clear()
            self._chunk_energies.clear()

        return self._finalize_audio(chunks)

    def drain_buffer_with_energies(self) -> tuple[np.ndarray, list[float]] | None:
        """Flush-all drain, same as ``drain_buffer``, but also returns the
        per-chunk RMS energies that ``drain_buffer`` discards.

        Returns ``(audio, chunk_energies)`` — one energy value per input
        chunk, in order — or ``None`` if the buffer is empty. Audio is
        returned as float32 normalized to [-1, 1] at 16kHz, matching
        ``drain_buffer``.
        """
        with self._buffer_lock:
            if not self._audio_chunks:
                return None
            chunks = self._audio_chunks.copy()
            energies = list(self._chunk_energies)
            self._audio_chunks.clear()
            self._chunk_energies.clear()

        return self._finalize_audio(chunks), energies

    def drain_to_silence(
        self,
        silence_threshold: float = 0.01,
        min_silence_ms: int = 750,
        max_buffer_seconds: float = 30,
        min_buffer_seconds: float = 0.5,
    ) -> tuple[np.ndarray, list[float]] | None:
        """Drain audio up to the most recent silence boundary.

        Returns ``(audio, chunk_energies)`` or ``None`` if too short.
        Thresholds are passed as params (not read from config) since
        sys audio may use different values than mic.
        """
        with self._buffer_lock:
            if not self._audio_chunks:
                return None

            n_chunks = len(self._audio_chunks)
            samples_per_chunk = len(self._audio_chunks[0])
            total_samples = sum(len(c) for c in self._audio_chunks)
            total_seconds = total_samples / self._sample_rate

            if total_seconds < min_buffer_seconds:
                return None

            min_silence_samples = int(self._sample_rate * min_silence_ms / 1000)
            _denom = max(samples_per_chunk, 1)
            min_silent_chunks = max(1, -(-min_silence_samples // _denom))

            silence_end = None
            consecutive_silent = 0
            for i in range(n_chunks - 1, -1, -1):
                if self._chunk_energies[i] < silence_threshold:
                    consecutive_silent += 1
                    if consecutive_silent >= min_silent_chunks:
                        silence_end = i
                        break
                else:
                    consecutive_silent = 0

            if silence_end is not None:
                if silence_end == 0:
                    # The silence run reaches the start of the buffer.
                    # Trim only the leading silent chunks; keep any speech
                    # that follows so we don't drop the user's first words.
                    drain_end = min(consecutive_silent, n_chunks)
                    self._audio_chunks = self._audio_chunks[drain_end:]
                    self._chunk_energies = self._chunk_energies[drain_end:]
                    return None
                drain_end = min(silence_end + consecutive_silent, n_chunks)
                chunks = self._audio_chunks[:drain_end]
                energies = list(self._chunk_energies[:drain_end])
                self._audio_chunks = self._audio_chunks[drain_end:]
                self._chunk_energies = self._chunk_energies[drain_end:]
            elif total_seconds >= max_buffer_seconds:
                chunks = self._audio_chunks.copy()
                energies = list(self._chunk_energies)
                self._audio_chunks.clear()
                self._chunk_energies.clear()
            else:
                return None

        return self._finalize_audio(chunks), energies

    @property
    def buffer_seconds(self) -> float:
        """Current buffer duration in seconds."""
        with self._buffer_lock:
            if not self._audio_chunks:
                return 0.0
            return sum(len(c) for c in self._audio_chunks) / self._sample_rate

    @property
    def seconds_since_last_callback(self) -> float:
        """Seconds since the last audio callback. High = stream/device loss."""
        if self._last_callback_time == 0.0:
            return 0.0
        return time.monotonic() - self._last_callback_time

    @property
    def has_received_callback(self) -> bool:
        """True if at least one stream callback has arrived since (re)start.

        Lets a caller tell "never warmed up yet" apart from "was alive, now
        dead": ``seconds_since_last_callback`` returns its 0.0 sentinel the
        whole time this is False, which would otherwise let ``is_alive`` read
        True forever for a stream that never produced a single callback.
        """
        return self._first_callback_received

    @property
    def is_alive(self) -> bool:
        """Stream open ∧ a callback arrived within the staleness window.

        SystemAudioCapture has no processing thread or CoreAudio handle to
        check (unlike EchoCancelledCapture), so liveness is simply: the stream
        is open and callbacks are still fresh.
        """
        return (
            self._stream is not None
            and self.seconds_since_last_callback < STALENESS_THRESHOLD_SECONDS
        )

    # -- Private (audio callback + writer) ------------------------------------

    def _callback(
        self,
        indata: np.ndarray,
        _frames: int,
        _time,
        status,
    ) -> None:
        """PortAudio callback — runs on a dedicated audio thread."""
        try:
            self._callback_inner(indata, status)
        except Exception:
            log.exception("Unexpected error in sys audio callback")

    def _callback_inner(self, indata: np.ndarray, status) -> None:
        if status:
            log.warning("sys audio device status: %s", status)

        with self._lock:
            # Liveness: a callback fired -> the stream is delivering audio.
            # Bumped under self._lock (same convention as _held_peak/_held_rms)
            # and before the recording/paused early-returns so staleness
            # reflects stream health, not recording state.
            self._last_callback_time = time.monotonic()
            self._first_callback_received = True
            if not self._recording:
                return
            if self._paused:
                silence = np.zeros_like(indata)
                try:
                    self._write_queue.put_nowait(("silence", silence))
                except queue.Full:
                    self._frames_dropped += 1
                return

        # CRITICAL: indata is a PortAudio buffer view — copy immediately.
        # raw holds pre-gain audio and is written to disk so that replaying
        # the FLAC produces the same signal levels as the live session.
        raw = indata.copy()
        try:
            self._write_queue.put_nowait(("audio", raw))
        except queue.Full:
            self._frames_dropped += 1

        # Apply gain to a separate copy used only for the transcription
        # buffer and peak meter.
        gain = self._gain
        if gain != 1.0:
            data_copy = np.clip(raw.astype(np.int32) * gain, -32768, 32767).astype(
                np.int16
            )
        else:
            data_copy = raw

        # Peak and RMS level across all channels (post-gain so meter
        # reflects what Parakeet hears and responds to gain changes)
        samples_i32 = data_copy.astype(np.int32)
        peak = float(np.abs(samples_i32).max()) / 32768.0
        rms = float(np.sqrt(np.mean(samples_i32.astype(np.float64) ** 2))) / 32768.0
        with self._lock:
            if peak > self._held_peak:
                self._held_peak = peak
            if rms > self._held_rms:
                self._held_rms = rms

        # RMS for VAD uses pre-gain audio so thresholds stay calibrated
        # regardless of gain setting (consistent with mic recorder). This
        # downmix+RMS is the canonical, float32 computation VAD depends on —
        # it is computed here, once, and never derived from the meter/buffer
        # side below. (Do not merge this with the meter's float64 peak/rms
        # math or let VAD read a value the meter side produced — doing so
        # shifts VAD's energy value at the margin.)
        if self._channels > 1:
            raw_mono = (raw.astype(np.int32).mean(axis=1)).astype(np.int16)
        else:
            raw_mono = raw.reshape(-1)
        rms = float(np.sqrt(np.mean((raw_mono.astype(np.float32) / 32768.0) ** 2)))

        # Downmix to mono for transcription buffer (post-gain). When gain is
        # 1.0, data_copy IS raw (see above), so this downmix is bit-for-bit
        # identical to raw_mono above — reuse it instead of redoing the same
        # mean(axis=1) work. When gain != 1.0 the post-gain samples genuinely
        # differ from raw and get their own downmix.
        if gain == 1.0:
            mono = raw_mono
        elif self._channels > 1:
            mono = (data_copy.astype(np.int32).mean(axis=1)).astype(np.int16)
        else:
            mono = data_copy.reshape(-1)

        with self._buffer_lock:
            self._audio_chunks.append(mono)
            self._chunk_energies.append(rms)

    def _writer_loop(self) -> None:
        """Dedicated thread: pulls audio from queue, writes to SoundFile."""
        try:
            while True:
                item = self._write_queue.get()
                if item is None:
                    while True:
                        try:
                            remaining = self._write_queue.get_nowait()
                        except queue.Empty:
                            break
                        if remaining is not None:
                            self._write_chunk(remaining[1])
                    break
                _tag, data = item
                self._write_chunk(data)
        except Exception:
            self._writer_crashed = True
            log.exception("Writer thread crashed")
        finally:
            # Writer is the SOLE owner of the SoundFile handle (INV-2)
            closed_ok = True
            if self._sound_file is not None:
                try:
                    self._sound_file.close()
                except Exception:
                    closed_ok = False
                    self._close_failed = True
                    log.exception("Failed to close sound file")
                self._sound_file = None
            if closed_ok and not self._writer_crashed:
                self._durable_close = True
                if self._incomplete_marker_path is not None:
                    with contextlib.suppress(OSError):
                        self._incomplete_marker_path.unlink()

    def _write_chunk(self, data: np.ndarray) -> None:
        try:
            if self._sound_file is not None:
                self._sound_file.write(data)
        except OSError:
            self._disk_write_failed = True
            log.exception("Failed to write sys audio to file")

"""Corpus replay injection seam (Task C.3).

``CorpusReplayMic`` duck-types the ``mic`` slot the batching drain path
expects (``AudioRecorder`` / ``EchoCancelledCapture`` — see
``scarecrow/recorder.py:364-407`` and ``scarecrow/aec_capture.py``'s
"duck-typed mic-slot surface" section) so a pre-recorded AEC-corpus clip can
be pushed through the REAL ``scarecrow.audio_util.ChunkBuffer`` drain logic
(``.drain_to_silence`` / ``.drain_buffer`` / ``.buffer_seconds``) exactly as
the live pipeline's ``scarecrow.batching.poll_drain`` -> ``_soft_drain_mic``
would, without reimplementing any of that silence-scan logic here (PM-3
faithfulness).

This is the shared seam Task C.1's efficacy script (mode a) is built on: it
loads a corpus clip, splits it into the same 160-sample (10ms @ 16kHz)
frames the live AEC capture path appends (``scarecrow/aec_capture.py``'s
``FRAME_SAMPLES`` / ``_process_frame``), and computes each frame's RMS the
same way (``sqrt(mean(frame**2))`` in float64). NO resampling is performed
anywhere in this module — the corpus is already 16kHz float32 post-AEC
audio, and resampling it would corrupt the very samples the efficacy
analysis depends on.

DEVIATION FROM THE ORIGINAL C.3 SPEC — feed cadence, not "append everything
at construction":

The original plan called for appending every frame into the ChunkBuffer up
front, at construction time, then repeatedly calling ``drain_to_silence``
until exhausted. That was tried first and is WRONG: fed the full ~62s
backlog of a homogeneously-quiet corpus clip at once,
``ChunkBuffer.drain_to_silence``'s backward silence scan hits its
``VAD_MIN_SILENCE_MS`` (1250ms / 125-chunk) threshold a few chunks in from
the tail, then ``drain_end = min(silence_end + consecutive_silent,
n_chunks)`` resolves to ``n_chunks`` — i.e. it drains the ENTIRE backlog as
ONE buffer. Measured directly against ``.logs/aec-corpus``'s run-1
(EXPECTED_SILENCE, ~62s): exactly 1 drained buffer, 0 hallucinations. That
contradicts the live pipeline's actual behavior and the whole reason mode
(a) exists — Parakeet only hallucinates filler tokens on SHORT near-silence
windows, and the live app never lets a backlog grow to 62s in the first
place, because ``scarecrow.app.ScarecrowApp`` polls
``BatchCoordinator.poll_drain`` -> ``_soft_drain_mic`` every
``Config.VAD_POLL_INTERVAL_MS`` (150ms default; see ``app.py``'s VAD poll
timer and ``config.py:159``). Each live poll tick only ever sees whatever
accumulated since the last tick, so a quiet session gets drained in a
stream of short (~1.3-1.5s) buffers, not one giant one.

``CorpusReplayMic`` therefore feeds the ChunkBuffer INCREMENTALLY, one
``VAD_POLL_INTERVAL_MS``-sized batch of frames at a time (via
``feed_next_interval()``), interleaved with ``drain_to_silence`` calls —
reproducing the live poll cadence instead of a single preload. The
duck-typed drain surface (``drain_to_silence`` / ``drain_buffer`` /
``buffer_seconds``) is otherwise unchanged and still delegates straight to
a real ``scarecrow.audio_util.ChunkBuffer``, so a future mode (b) can drive
this same class with the real ``scarecrow.batching.poll_drain`` by calling
``feed_next_interval()`` between poll ticks — this module does not
reimplement any drain/silence-scan logic itself.

Importable with NO model load and NO CoreAudio access: only stdlib, numpy,
and read-only imports of ``scarecrow.aec_capture`` (module-level constants
only — its CoreAudio/livekit calls live inside methods this module never
calls), ``scarecrow.audio_util``, ``scarecrow.sys_audio`` (also
import-safe — see ``CorpusReplaySysCapture``'s docstring), and
``scarecrow.config``.

Task B3.1 adds ``CorpusReplaySysCapture``, the sys-side counterpart to
``CorpusReplayMic``: it duck-types (by subclassing, see its docstring)
``scarecrow.sys_audio.SystemAudioCapture`` the same way ``CorpusReplayMic``
duck-types ``AudioRecorder``/``EchoCancelledCapture``, so a replayed clip can
drive ``scarecrow.batching``'s sys drain call sites
(``poll_drain``/``pause_drain``/``boundary_drain``/``flush_final``) through
the real ``drain_buffer``/``drain_buffer_with_energies``/``drain_to_silence``
algorithms, unmodified.
"""

from __future__ import annotations

import threading
import wave
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from scarecrow import config as _config_module
from scarecrow.aec_capture import APM_SAMPLE_RATE, FRAME_MS, FRAME_SAMPLES
from scarecrow.audio_util import ChunkBuffer
from scarecrow.sys_audio import SystemAudioCapture

if TYPE_CHECKING:
    from scarecrow.config import Config

__all__ = ["CorpusReplayMic", "CorpusReplaySysCapture", "load_corpus_clip"]


def load_corpus_clip(path: Path) -> tuple[np.ndarray, int]:
    """Read a 16-bit PCM mono WAV corpus clip as float32 samples in [-1, 1].

    Mirrors the int16<->float32 scaling the AEC corpus writer uses
    (``scarecrow/aec_capture.py``'s ``_corpus_writer_loop``: ``pcm16 =
    clip(sample * 32767.0)``) — this is the inverse (``/ 32768.0``), the
    same convention ``_read_wav_float32`` in
    ``scripts/efficacy_hallucination_corpus.py`` uses for the same corpus.

    Args:
        path: Path to a mono, 16-bit PCM WAV file.

    Returns:
        Tuple of ``(audio, sample_rate)``. ``audio`` is empty if the file has
        zero frames.
    """
    with wave.open(str(path), "rb") as wf:
        sample_rate = wf.getframerate()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)
    audio = np.frombuffer(raw, "<i2").astype(np.float32) / 32768.0
    return audio, sample_rate


class CorpusReplayMic:
    """Fake mic-slot that replays a pre-recorded clip through a real ChunkBuffer.

    Duck-typed to the ``AudioRecorder`` / ``EchoCancelledCapture`` surface
    ``scarecrow.batching`` drives (``drain_to_silence`` / ``drain_buffer`` /
    ``drain_buffer_with_energies`` / ``buffer_seconds``) — see the module
    docstring.

    Frames are split up front at construction, but NOT appended to the
    owned ``ChunkBuffer`` immediately — see the module docstring's
    "DEVIATION" section for why. Call ``feed_next_interval()`` to push the
    next ``VAD_POLL_INTERVAL_MS``-sized batch in, matching the live poll
    cadence, or use ``iter_drained_buffers()`` to drive the whole clip
    through automatically. Nothing about the drain logic itself is
    reimplemented — every drain call below delegates straight to the real
    ``ChunkBuffer``.
    """

    def __init__(
        self,
        clip: str | Path | np.ndarray,
        cfg: Config | None = None,
    ) -> None:
        """Build a replay buffer from a corpus clip.

        Args:
            clip: Either a path to a 16kHz mono 16-bit PCM WAV corpus clip,
                or an already-decoded float32 ``[-1, 1]`` 16kHz numpy array
                (e.g. a synthetic test fixture). Arrays are assumed to
                already be at ``scarecrow.aec_capture.APM_SAMPLE_RATE``
                (16000 Hz) — the same rate every corpus clip is captured
                at — since there is no WAV header to read a rate from.
            cfg: Config to source VAD threshold defaults from
                (``drain_to_silence``'s defaults, matching
                ``AudioRecorder``/``EchoCancelledCapture``). Defaults to
                the shared module-level ``scarecrow.config.config``.

        Raises:
            ValueError: if a WAV clip's sample rate is not
                ``APM_SAMPLE_RATE`` (16000 Hz) — resampling here would
                corrupt the corpus, so a mismatched-rate file is refused
                rather than silently resampled.
        """
        self._cfg = cfg or _config_module.config

        if isinstance(clip, np.ndarray):
            audio = np.asarray(clip, dtype=np.float32)
        else:
            audio, sample_rate = load_corpus_clip(Path(clip))
            if audio.size > 0 and sample_rate != APM_SAMPLE_RATE:
                raise ValueError(
                    f"CorpusReplayMic: clip {clip!r} is {sample_rate}Hz, "
                    f"expected {APM_SAMPLE_RATE}Hz — refusing to resample "
                    "a corpus clip (would corrupt the post-AEC samples the "
                    "efficacy analysis depends on)"
                )

        # dst_sr == src_sr == APM_SAMPLE_RATE: ChunkBuffer/finalize_audio's
        # own `if src_sr != dst_sr` guard (scarecrow/audio_util.py) then
        # naturally never resamples, rather than this module having to
        # special-case it.
        self._buffer = ChunkBuffer(
            APM_SAMPLE_RATE, APM_SAMPLE_RATE, input_format="float32"
        )
        self._frames = self._split_frames(audio)
        self._next_frame_idx = 0

    @staticmethod
    def _split_frames(audio: np.ndarray) -> list[tuple[np.ndarray, float]]:
        """Split *audio* into FRAME_SAMPLES (160-sample / 10ms) frames,
        pairing each with its RMS energy, matching
        ``scarecrow/aec_capture.py``'s ``_process_frame`` RMS computation.

        A trailing partial frame (fewer than FRAME_SAMPLES samples) is
        dropped, mirroring the live path: ``EchoCancelledCapture`` only
        ever processes exact-``FRAME_SAMPLES`` frames, carrying a
        leftover remainder forward to be completed by the NEXT audio
        callback (``_process_pair``'s ``self._near_carry`` /
        ``self._far_carry``) — a remainder that, for a fixed-length replay
        clip, never arrives.
        """
        n_frames = len(audio) // FRAME_SAMPLES
        frames = []
        for i in range(n_frames):
            start = i * FRAME_SAMPLES
            frame = audio[start : start + FRAME_SAMPLES]
            rms = float(np.sqrt(np.mean(frame.astype(np.float64) ** 2)))
            frames.append((frame, rms))
        return frames

    def feed_next_interval(self, poll_interval_ms: float | None = None) -> bool:
        """Append the next poll-interval's worth of pre-split frames.

        Simulates one ``VAD_POLL_INTERVAL_MS`` tick of live audio arriving
        between two ``BatchCoordinator.poll_drain`` calls (see the module
        docstring). Frame count per call is
        ``round(poll_interval_ms / FRAME_MS)``, at least 1.

        Args:
            poll_interval_ms: Override for the poll interval; defaults to
                ``self._cfg.VAD_POLL_INTERVAL_MS``.

        Returns:
            True if any frames were appended, False if the clip is
            exhausted (nothing left to feed).
        """
        if poll_interval_ms is None:
            poll_interval_ms = self._cfg.VAD_POLL_INTERVAL_MS
        batch_size = max(1, round(poll_interval_ms / FRAME_MS))

        start = self._next_frame_idx
        end = min(start + batch_size, len(self._frames))
        if end <= start:
            return False
        for frame, rms in self._frames[start:end]:
            self._buffer.append(frame, rms)
        self._next_frame_idx = end
        return True

    # -- duck-typed mic-slot surface (mirrors AudioRecorder/EchoCancelledCapture) --

    def drain_buffer(self) -> np.ndarray | None:
        """Return accumulated audio since the last drain, or None if empty."""
        return self._buffer.drain_buffer()

    def drain_buffer_with_energies(self) -> tuple[np.ndarray, list[float]] | None:
        """Flush-all drain, same as ``drain_buffer``, but also returns the
        per-chunk RMS energies that ``drain_buffer`` discards.

        Same contract as ``AudioRecorder.drain_buffer_with_energies`` (A1.1/
        A1.3) — delegates to the shared real ``ChunkBuffer``, so
        ``scarecrow.batching``'s pause_drain Stage 2 / both boundary_drain
        variants (now routed through this method instead of the plain
        ``drain_buffer()`` as of A1.3's mic abs-floor gate) can drive this
        class unmodified, same PM-3 faithfulness goal as every other method
        here.
        """
        return self._buffer.drain_buffer_with_energies()

    def drain_to_silence(
        self,
        silence_threshold: float | None = None,
        min_silence_ms: int | None = None,
        max_buffer_seconds: float | None = None,
    ) -> tuple[np.ndarray, list[float]] | None:
        """Drain audio up to the most recent silence boundary.

        Same contract and defaults-from-Config convention as
        ``AudioRecorder.drain_to_silence`` / ``EchoCancelledCapture.drain_to_silence``
        so ``scarecrow.batching``'s real ``poll_drain``/``_soft_drain_mic``
        can drive this class unmodified.
        """
        if silence_threshold is None:
            silence_threshold = self._cfg.VAD_SILENCE_THRESHOLD
        if min_silence_ms is None:
            min_silence_ms = self._cfg.VAD_MIN_SILENCE_MS
        if max_buffer_seconds is None:
            max_buffer_seconds = self._cfg.VAD_MAX_BUFFER_SECONDS

        return self._buffer.drain_to_silence(
            silence_threshold, min_silence_ms, max_buffer_seconds
        )

    @property
    def buffer_seconds(self) -> float:
        """Current buffer duration in seconds."""
        return self._buffer.buffer_seconds

    # -- replay-only helper (not part of the duck-typed mic-slot surface) --

    def iter_drained_buffers(
        self,
        silence_threshold: float | None = None,
        min_silence_ms: int | None = None,
        max_buffer_seconds: float | None = None,
    ) -> Iterator[tuple[np.ndarray, list[float]]]:
        """Feed the whole clip in at the live poll cadence, draining as it goes.

        Used by mode (a) of ``scripts/efficacy_hallucination_corpus.py``,
        which needs EVERY buffer the live VAD-drain granularity would have
        produced for a clip, not just one drain. Each iteration mirrors one
        ``BatchCoordinator`` poll tick: feed the next
        ``VAD_POLL_INTERVAL_MS`` batch of frames in
        (``feed_next_interval()``), then attempt a
        ``drain_to_silence(...)`` — same order the live app uses (audio
        accumulates between ticks, then the poll fires). See the module
        docstring's "DEVIATION" section for why this can't just preload the
        whole clip and drain in a loop.

        Once the clip is exhausted, one last ``drain_to_silence`` attempt
        catches a boundary that had just barely not qualified yet, then a
        final ``drain_buffer()`` — mirroring
        ``BatchCoordinator.flush_final``'s end-of-session mic flush —
        yields whatever tail never reached a silence boundary or the hard
        max-buffer-seconds threshold.

        Yields:
            ``(audio, chunk_energies)`` tuples in chronological order, the
            same shape ``drain_to_silence`` returns. The final tail (if
            any) is yielded with an empty ``chunk_energies`` list — a
            hard ``drain_buffer()`` call, unlike ``drain_to_silence``,
            does not track per-chunk energies.
        """
        while self.feed_next_interval():
            result = self.drain_to_silence(
                silence_threshold, min_silence_ms, max_buffer_seconds
            )
            if result is not None:
                audio, chunk_energies = result
                if len(audio) > 0:
                    yield audio, chunk_energies

        result = self.drain_to_silence(
            silence_threshold, min_silence_ms, max_buffer_seconds
        )
        if result is not None:
            audio, chunk_energies = result
            if len(audio) > 0:
                yield audio, chunk_energies

        tail = self.drain_buffer()
        if tail is not None and len(tail) > 0:
            yield tail, []


# Sys-side callback "block" convention this replay uses for chunking fed
# audio into ``_audio_chunks``/``_chunk_energies``. Unlike mic
# (``scarecrow.aec_capture.FRAME_SAMPLES`` — a fixed 10ms/160-sample AEC
# frame constant), ``SystemAudioCapture`` has NO fixed chunk-size constant
# of its own: its real chunks are whatever blocksize PortAudio's
# ``InputStream`` callback happens to deliver, which is device-dependent
# and not configured anywhere in ``sys_audio.py`` (no ``blocksize=`` kwarg
# is passed to ``sd.InputStream`` — see its ``start()``/``restart_stream()``).
# 100ms mirrors the chunk size ``tests/test_sys_audio.py``'s own
# ``drain_to_silence`` fixtures already use for this exact reason
# (``test_drain_to_silence_finds_boundary``'s ``chunk_samples = 4800`` @
# 48kHz == 100ms) — an established project convention for a synthetic sys
# chunk size, not a real device constant.
_SYS_CHUNK_MS = 100.0


class CorpusReplaySysCapture(SystemAudioCapture):
    """Fake sys-slot that replays a pre-recorded clip through a real
    ``SystemAudioCapture`` transcription buffer.

    Duck-typed to the ``SystemAudioCapture`` surface ``scarecrow.batching``
    drives (``drain_buffer`` / ``drain_buffer_with_energies`` /
    ``drain_to_silence`` — see ``_soft_drain_sys``, ``_drain_sys_gate_and_submit``,
    ``pause_drain``, ``_boundary_drain_unconditional``,
    ``_boundary_drain_checked``, ``flush_final`` in ``scarecrow/batching.py``)
    — sibling to ``CorpusReplayMic`` above, same PM-3 faithfulness goal
    (drive the REAL production drain algorithm, never reimplement it here).

    UNLIKE ``CorpusReplayMic`` (which composes over a real ``ChunkBuffer`` —
    the shared component ``AudioRecorder``/``EchoCancelledCapture`` both
    delegate to), ``SystemAudioCapture`` owns its transcription buffer
    directly: ``_audio_chunks``/``_chunk_energies``/``_buffer_lock`` are
    plain instance attributes, and ``drain_buffer``/
    ``drain_buffer_with_energies``/``drain_to_silence``/``_finalize_audio``
    are ordinary bound methods on ``SystemAudioCapture`` itself (see
    ``sys_audio.py``'s own "TODO: extract shared AudioBuffer with
    recorder.py" — this class predates that refactor). There is no
    ``ChunkBuffer``-equivalent component to compose over here.

    So this class SUBCLASSES ``SystemAudioCapture`` instead, and
    deliberately never calls ``SystemAudioCapture.__init__`` (which opens a
    real ``sounddevice.InputStream`` + ``soundfile.SoundFile`` — hardware
    and disk this harness must never touch). ``__init__`` below hand-sets
    only the five instance attributes ``drain_buffer``/
    ``drain_buffer_with_energies``/``drain_to_silence``/``_finalize_audio``
    actually read, confirmed by reading every line of those four methods in
    ``sys_audio.py``: ``_audio_chunks``, ``_chunk_energies``,
    ``_buffer_lock``, ``_sample_rate``, ``_stt_sample_rate`` — no stream, no
    device, no writer thread, no output path is ever touched. Every drain
    call on an instance of this class is then LITERALLY
    ``SystemAudioCapture``'s own inherited bound method — zero
    reimplementation, zero drift risk if ``sys_audio.py``'s drain logic
    changes (a future signature/behavior change either still works
    unmodified here, via inheritance, or breaks loudly with an
    ``AttributeError`` on a genuinely new dependency, never a silent
    divergence). This also means ``drain_to_silence``'s ``min_buffer_seconds``
    guard (and its other three params) need no manual forwarding at all —
    inheritance carries the exact real signature and defaults verbatim.

    Import-safety note: ``scarecrow.sys_audio`` only imports
    ``sounddevice``/``soundfile`` inside methods this class never calls
    (``__init__``, ``start``, ``restart_stream``) — see its
    ``TYPE_CHECKING``-only imports at module scope — so importing
    ``SystemAudioCapture`` here, and subclassing it, requires neither
    package to be installed, matching this module's own "NO model load and
    NO CoreAudio access at import time" invariant.

    Unlike ``CorpusReplayMic``, which feeds frames incrementally by design
    (see its module-docstring "DEVIATION" section — a whole-clip preload
    drains as a single giant buffer, defeating the point of that harness),
    this class defaults to an eager, ``preload=True`` full-clip load: the
    Task A0.6 event driver (``_replay_clip_with_injected_drain``) only ever
    calls ``feed_next_interval()`` on the *mic* slot it drives — *sys_cap*
    is passed through untouched to whichever ``_DRAIN_DISPATCH`` entry fires
    (confirmed by reading ``scripts/efficacy_hallucination_corpus.py``: no
    call site ever invokes a feed/append method on *sys_cap*) — so a sys
    replay driven through that shared driver must already hold its audio
    before the driver runs, exactly like
    ``tests/test_efficacy_boundary_drain_driver.py``'s ``_mock_sys_capture()``
    fixture, whose ``drain_buffer_with_energies`` is stubbed with a static
    ``.return_value`` set up front. ``preload=False``
    is available for a future incremental-feed use (e.g. Task B3.2's sys
    gate measurement, mirroring ``CorpusReplayMic.iter_drained_buffers``) —
    call ``feed_next_interval()`` directly in that mode.
    """

    def __init__(
        self,
        clip: str | Path | np.ndarray,
        cfg: Config | None = None,
        *,
        sample_rate: int = APM_SAMPLE_RATE,
        chunk_ms: float = _SYS_CHUNK_MS,
        preload: bool = True,
    ) -> None:
        """Build a replay sys-capture from a corpus clip.

        Args:
            clip: Either a path to a 16-bit PCM mono WAV clip at
                *sample_rate*, or an already-decoded float32 ``[-1, 1]``
                numpy array assumed to already be at *sample_rate*.
            cfg: Config to source ``VAD_POLL_INTERVAL_MS`` from for
                ``feed_next_interval()``'s default cadence — the SAME
                interval drives both sys and mic ticks in the live app
                (``scarecrow.batching.poll_drain`` drains sys then mic
                every tick). Defaults to the shared module-level
                ``scarecrow.config.config``.
            sample_rate: Both the assumed input rate AND the internal
                ``_sample_rate``/``_stt_sample_rate`` this replay reports —
                keeping them equal means ``_finalize_audio``'s own
                ``if self._sample_rate != self._stt_sample_rate`` guard
                never resamples, the same "src == dst, no resample" trick
                ``CorpusReplayMic`` uses and for the identical reason:
                resampling here would corrupt the very samples a
                downstream efficacy measurement depends on. Defaults to
                ``APM_SAMPLE_RATE`` (16kHz) since that's what a
                ``CorpusReplayMic``-shaped clip is already at; a real
                ``SystemAudioCapture`` typically runs its device at 48kHz
                and downsamples on drain, but no real sys corpus (recorded
                at any rate) exists in this project yet — see B3.2.
            chunk_ms: Simulated per-callback chunk size in milliseconds —
                see ``_SYS_CHUNK_MS``'s module-level comment for why this
                is a harness convention, not a real device constant.
            preload: If True (default), the entire clip is appended to the
                buffer immediately — see the class docstring for why this
                is the right default for driving
                ``_replay_clip_with_injected_drain``. If False, nothing is
                appended at construction; call ``feed_next_interval()``
                to push batches in incrementally.

        Raises:
            ValueError: if a WAV clip's sample rate does not match
                *sample_rate* — resampling here would corrupt the corpus,
                so a mismatched-rate file is refused rather than silently
                resampled (mirrors ``CorpusReplayMic``'s same guard).
        """
        # Deliberately NOT calling SystemAudioCapture.__init__ — see the
        # class docstring's import-safety / no-hardware rationale.
        self._audio_chunks: list[np.ndarray] = []
        self._chunk_energies: list[float] = []
        self._buffer_lock = threading.Lock()
        self._sample_rate = sample_rate
        self._stt_sample_rate = sample_rate

        self._cfg = cfg or _config_module.config
        self._chunk_samples = max(1, round(sample_rate * chunk_ms / 1000))

        if isinstance(clip, np.ndarray):
            audio = np.asarray(clip, dtype=np.float32)
        else:
            audio, clip_sample_rate = load_corpus_clip(Path(clip))
            if audio.size > 0 and clip_sample_rate != sample_rate:
                raise ValueError(
                    f"CorpusReplaySysCapture: clip {clip!r} is "
                    f"{clip_sample_rate}Hz, expected {sample_rate}Hz — "
                    "refusing to resample a corpus clip (would corrupt the "
                    "samples a downstream efficacy analysis depends on)"
                )

        self._frames = self._split_frames(audio, self._chunk_samples)
        self._next_frame_idx = 0

        if preload:
            self._append_frames(self._frames)
            self._next_frame_idx = len(self._frames)

    @staticmethod
    def _split_frames(
        audio: np.ndarray, chunk_samples: int
    ) -> list[tuple[np.ndarray, float]]:
        """Split *audio* into ``chunk_samples``-sized int16 chunks, paired
        with an RMS energy computed the SAME way ``SystemAudioCapture``'s
        real callback does (``sys_audio.py``'s ``_callback_inner``: RMS of
        the int16-quantized mono samples normalized to ``[-1, 1]``, not the
        raw float32 clip's own RMS) — so int16 quantization noise is
        captured identically to a live recording, matching what
        ``_audio_chunks``/``_chunk_energies`` actually hold in production
        (int16 arrays, RMS of their float32-normalized form).

        A trailing partial chunk (fewer than ``chunk_samples`` samples) is
        dropped, mirroring ``CorpusReplayMic._split_frames``'s "no
        leftover-carry for a fixed-length replay clip" rationale.
        """
        n_chunks = len(audio) // chunk_samples
        frames = []
        for i in range(n_chunks):
            start = i * chunk_samples
            chunk_f32 = audio[start : start + chunk_samples]
            chunk_i16 = np.clip(
                np.round(chunk_f32.astype(np.float64) * 32768.0), -32768, 32767
            ).astype(np.int16)
            rms = float(np.sqrt(np.mean((chunk_i16.astype(np.float32) / 32768.0) ** 2)))
            frames.append((chunk_i16, rms))
        return frames

    def _append_frames(self, frames: list[tuple[np.ndarray, float]]) -> None:
        """Append pre-split ``(chunk, rms)`` pairs to the buffer, one at a
        time under ``_buffer_lock`` — mirrors ``_callback_inner``'s own
        per-callback ``with self._buffer_lock: self._audio_chunks.append(...)``
        pattern rather than a single bulk-locked extend."""
        for chunk, rms in frames:
            with self._buffer_lock:
                self._audio_chunks.append(chunk)
                self._chunk_energies.append(rms)

    def feed_next_interval(self, poll_interval_ms: float | None = None) -> bool:
        """Append the next poll-interval's worth of pre-split chunks.

        Simulates one ``VAD_POLL_INTERVAL_MS`` tick of live sys audio
        arriving between two ``BatchCoordinator.poll_drain`` calls — see
        ``CorpusReplayMic.feed_next_interval`` for the mic-side sibling
        this mirrors. Only useful when constructed with ``preload=False``;
        a harmless no-op-returning-``False`` once the (already-preloaded)
        clip is exhausted otherwise.

        Args:
            poll_interval_ms: Override for the poll interval; defaults to
                ``self._cfg.VAD_POLL_INTERVAL_MS`` (the same interval that
                drives sys AND mic ticks together in the live app).

        Returns:
            True if any chunks were appended, False if the clip is
            exhausted.
        """
        if poll_interval_ms is None:
            poll_interval_ms = self._cfg.VAD_POLL_INTERVAL_MS
        chunk_ms = self._chunk_samples / self._sample_rate * 1000
        batch_size = max(1, round(poll_interval_ms / chunk_ms))

        start = self._next_frame_idx
        end = min(start + batch_size, len(self._frames))
        if end <= start:
            return False
        self._append_frames(self._frames[start:end])
        self._next_frame_idx = end
        return True

    # -- duck-typed sys-slot surface (drain_buffer / drain_buffer_with_energies /
    # drain_to_silence / buffer_seconds) is inherited verbatim from
    # SystemAudioCapture — see the class docstring for why nothing is
    # overridden or forwarded here.

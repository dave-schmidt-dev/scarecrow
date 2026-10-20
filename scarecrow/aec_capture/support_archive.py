"""Bounded, writer-acknowledged archive of the exact pre-APM near input."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import numbers
import queue
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from scarecrow.atomic_io import commit_temp, full_fsync
from scarecrow.source_clock_feed import PassiveSourceClock
from scarecrow.source_sample_clock import ClockEnvelope
from scarecrow.source_span_buffer import SourceSpan

from .constants import APM_SAMPLE_RATE, FRAME_SAMPLES, log

SUPPORT_ROLE = "aec_near_support"
PROVENANCE_SUFFIX = ".provenance.jsonl"
PROVENANCE_SCHEMA = "scarecrow.aec_near_support.v1"
QUEUE_MAXSIZE = 8192
MAX_LEDGER_ROWS = 1_000_000
MAX_LEDGER_BYTES = 128 * 1024 * 1024


def exact_input_ratio(sample_rate: object) -> int | None:
    """Return the exact integer input/APM ratio, or None for unsupported rates."""
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, numbers.Real):
        return None
    if not math.isfinite(float(sample_rate)):
        return None
    integer_rate = int(sample_rate)
    if (
        integer_rate != sample_rate
        or integer_rate < APM_SAMPLE_RATE
        or integer_rate % APM_SAMPLE_RATE
    ):
        return None
    return integer_rate // APM_SAMPLE_RATE


def provenance_name(asset_id: str) -> str:
    """Return the fixed sidecar name for a validated support asset id."""
    return f"{asset_id}{PROVENANCE_SUFFIX}"


@dataclass(frozen=True)
class _Item:
    row: dict
    pcm: bytes | None = None
    ticket: object | None = None


class SupportArchive:
    """Own the support WAV and its callback/event ledger on one bounded worker.

    The PortAudio callback only uses put_nowait to queue detached facts.
    A full queue latches the entire support asset unavailable; transcription
    keeps running and later drains receive explicit unlocated spans.
    """

    def __init__(self, session_dir: Path, registry, context, input_rate: int):
        ratio = exact_input_ratio(input_rate)
        if ratio is None:
            raise ValueError("support archive requires an exact integer input ratio")
        self.session_dir = Path(session_dir)
        self.registry = registry
        self.context = context
        self.input_rate = int(input_rate)
        self.ratio = ratio
        self.audio_path = self.session_dir / f"{context.audio_asset_id}.wav"
        self.provenance_path = self.session_dir / provenance_name(
            context.audio_asset_id
        )
        nonce = uuid.uuid4().hex
        self._audio_tmp = self.audio_path.with_name(
            f".{self.audio_path.name}.{nonce}.tmp"
        )
        self._provenance_tmp = self.provenance_path.with_name(
            f".{self.provenance_path.name}.{nonce}.tmp"
        )
        self._queue: queue.Queue[_Item] = queue.Queue(maxsize=QUEUE_MAXSIZE)
        self._clock = PassiveSourceClock(context)
        self._lock = threading.Lock()
        self._sequence = 0
        self._callback_sequence = 0
        self._closing = False
        self._failed: str | None = None
        self._worker_done = threading.Event()
        self._thread = None
        self._written_frames = 0
        self._ledger_rows = 0
        self._ledger_bytes = 0
        self._digest = hashlib.sha256()
        self._provenance_digest: str | None = None
        self._complete = False
        self.registry.register_support(context)
        try:
            self._thread = threading.Thread(
                target=self._writer_loop,
                name="aec-near-support-writer",
                daemon=True,
            )
            self._thread.start()
        except Exception as exc:
            self._fail(f"writer startup: {type(exc).__name__}")

    @property
    def complete(self) -> bool:
        with self._lock:
            return self._complete and self._failed is None

    @property
    def failure(self) -> str | None:
        with self._lock:
            return self._failed

    def _fail(self, reason: str) -> None:
        with self._lock:
            self._failed = self._failed or reason

    def invalidate(self, reason: str) -> None:
        """Latch explicit evidence loss without affecting transcription."""
        self._fail(reason)

    def _enqueue(self, row: dict, *, pcm: bytes | None = None, ticket=None) -> bool:
        with self._lock:
            self._sequence += 1
            row = {"sequence": self._sequence, **row}
            if self._failed is not None or self._closing:
                return False
            try:
                self._queue.put_nowait(_Item(row, pcm, ticket))
            except queue.Full:
                self._failed = self._failed or "provenance queue overflow"
                return False
            return True

    def callback_extent(
        self,
        frames: int,
        *,
        epoch: int | None,
        mic_muted: bool,
        far_muted: bool,
        overflow: bool,
        skipped: str | None = None,
    ) -> str:
        """Record the received callback extent before DSP queue admission."""
        with self._lock:
            self._callback_sequence += 1
            callback_id = f"cb-{self._callback_sequence}"
        self._enqueue(
            {
                "type": "callback_extent",
                "callback_id": callback_id,
                "frames": int(frames),
                "input_rate": self.input_rate,
                "epoch": epoch,
                "mic_muted": bool(mic_muted),
                "far_muted": bool(far_muted),
                "overflow_reported": bool(overflow),
                "overflow_missing_frames": None if overflow else 0,
                "skipped": skipped,
            }
        )
        return callback_id

    def record_event(self, event_type: str, **values) -> None:
        """Queue detached processing/loss evidence without waiting for disk."""
        self._enqueue({"type": event_type, **values})

    def submit_frame(
        self,
        pcm: bytes,
        *,
        callback_extents: tuple[tuple[str, int], ...],
        epoch: int | None,
        muted: bool,
    ) -> SourceSpan | None:
        """Queue one immutable pre-APM frame and return its exact writer ticket."""
        try:
            # Muted near frames are archived as the actual zero PCM sent to APM,
            # but do not correspond to cleaned audio admitted to the STT buffer.
            ticket = self._clock.prepare(FRAME_SAMPLES, audible=not muted)
            accepted = self._enqueue(
                {
                    "type": "apm_near_frame",
                    "writer_ticket": ticket.reservation.receipt_id,
                    "frames": FRAME_SAMPLES,
                    "callback_extents": [list(row) for row in callback_extents],
                    "epoch": epoch,
                    "muted": bool(muted),
                },
                pcm=bytes(pcm),
                ticket=ticket,
            )
        except Exception as exc:
            self._fail(f"frame admission: {type(exc).__name__}")
            return self._unavailable_span("AEC support frame admission failed")
        if accepted:
            return ticket.span
        try:
            return self._clock.discard(ticket)
        except Exception as exc:
            self._fail(f"frame discard: {type(exc).__name__}")
            return self._unavailable_span("AEC support frame discard failed")

    def _unavailable_span(self, reason: str) -> SourceSpan:
        """Keep one exact APM extent after a support-ledger fault."""
        return SourceSpan(
            (
                ClockEnvelope(
                    self.context,
                    FRAME_SAMPLES,
                    unknown_reason=reason,
                    evidence_kind="aec_support_unavailable",
                ),
            )
        )

    def resolve(self, drain):
        """Resolve each frame against its own acknowledgement, never a cursor guess."""
        if drain is None:
            return None
        resolved = self._clock.resolve(drain)
        if self.failure is None:
            return resolved
        from dataclasses import replace

        from scarecrow.source_span_buffer import FrozenSpanMap

        spans = tuple(
            env.unavailable_mapping("AEC support provenance incomplete")
            for env in resolved.span_map.spans
        )
        return replace(resolved, span_map=FrozenSpanMap(spans))

    def finish(self, *, dsp_exited: bool, residuals: dict, deadline: float) -> bool:
        """Drain after DSP exit; commit files before terminal registry proof."""
        import time

        if not dsp_exited:
            self._fail("DSP exit unproven")
            return False
        self.record_event("terminal_residuals", **residuals, padded=False)
        with self._lock:
            self._closing = True
        thread = self._thread
        if thread is not None:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if thread.is_alive():
                self._fail("writer drain timeout")
                return False
        good = self._worker_done.is_set() and self.failure is None
        digest = self._provenance_digest if good else None
        try:
            self.registry.terminal_support(
                self.context,
                self._written_frames,
                complete=good,
                provenance_sha256=digest,
            )
        except Exception as exc:
            self._fail(f"registry terminal: {type(exc).__name__}")
            with contextlib.suppress(Exception):
                self.registry.terminal_support(
                    self.context,
                    self._written_frames,
                    complete=False,
                    provenance_sha256=None,
                )
            return False
        with self._lock:
            self._complete = good
        return good

    def _write_row(self, handle, row) -> bool:
        data = json.dumps(row, separators=(",", ":"), allow_nan=False).encode() + b"\n"
        if (
            self._ledger_rows >= MAX_LEDGER_ROWS
            or self._ledger_bytes + len(data) > MAX_LEDGER_BYTES
        ):
            self._fail("provenance ledger capacity exceeded")
            return False
        if handle.write(data) != len(data):
            self._fail("provenance ledger short write")
            return False
        self._digest.update(data)
        self._ledger_rows += 1
        self._ledger_bytes += len(data)
        return True

    def _writer_loop(self) -> None:
        import soundfile as sf

        audio = None
        ledger = None
        clean = False
        owned_temps = {}
        try:
            ledger = self._provenance_tmp.open("xb")
            stat = self._provenance_tmp.stat(follow_symlinks=False)
            owned_temps[self._provenance_tmp] = (stat.st_dev, stat.st_ino)
            audio = sf.SoundFile(
                str(self._audio_tmp),
                mode="x",
                samplerate=APM_SAMPLE_RATE,
                channels=1,
                format="WAV",
                subtype="PCM_16",
            )
            stat = self._audio_tmp.stat(follow_symlinks=False)
            owned_temps[self._audio_tmp] = (stat.st_dev, stat.st_ino)
            self._write_row(
                ledger,
                {
                    "type": "header",
                    "schema": PROVENANCE_SCHEMA,
                    "recording_id": self.context.recording_id,
                    "audio_asset_id": self.context.audio_asset_id,
                    "asset_role": SUPPORT_ROLE,
                    "input_rate": self.input_rate,
                    "apm_rate": APM_SAMPLE_RATE,
                    "integer_ratio": self.ratio,
                },
            )
            while True:
                try:
                    item = self._queue.get(timeout=0.02)
                except queue.Empty:
                    with self._lock:
                        if self._closing:
                            clean = True
                            break
                    continue
                try:
                    self._write_row(ledger, item.row)
                    if item.pcm is None or item.ticket is None:
                        continue
                    before = int(audio.frames)
                    error = None
                    if self.failure is None:
                        try:
                            samples = np.frombuffer(item.pcm, dtype=np.int16)
                            if len(samples) != FRAME_SAMPLES:
                                raise ValueError("support frame extent mismatch")
                            audio.write(samples)
                        except Exception as exc:
                            error = exc
                    after = int(audio.frames)
                    written = max(0, after - before)
                    ok = error is None and written == FRAME_SAMPLES
                    try:
                        item.ticket.clock.acknowledge(item.ticket, before, written, ok)
                    except Exception as exc:
                        error = error or exc
                        ok = False
                    if error is not None or not ok:
                        self._fail(
                            "audio write/ack failure: " + type(error).__name__
                            if error is not None
                            else "audio write/ack extent mismatch"
                        )
                    else:
                        self._written_frames = after
                    self._write_row(
                        ledger,
                        {
                            "type": "writer_ack",
                            "writer_ticket": item.ticket.reservation.receipt_id,
                            "archive_start": before,
                            "frames_written": written,
                            "successful": bool(ok),
                        },
                    )
                finally:
                    self._queue.task_done()
            if ledger is not None:
                ledger.flush()
                full_fsync(ledger.fileno())
                ledger.close()
                ledger = None
            if audio is not None:
                audio.close()
                audio = None
            if clean and self.failure is None:
                commit_temp(self._audio_tmp, self.audio_path)
                owned_temps.pop(self._audio_tmp, None)
                commit_temp(self._provenance_tmp, self.provenance_path)
                owned_temps.pop(self._provenance_tmp, None)
                self._provenance_digest = self._digest.hexdigest()
        except Exception as exc:
            self._fail(f"writer failure: {type(exc).__name__}")
            log.warning("AEC near support archive unavailable", exc_info=True)
        finally:
            for handle in (audio, ledger):
                if handle is not None:
                    try:
                        handle.close()
                    except Exception:
                        self._fail("writer close failure")
            for path, identity in owned_temps.items():
                try:
                    stat = path.lstat()
                    if (
                        stat.st_dev == identity[0]
                        and stat.st_ino == identity[1]
                        and path.is_file()
                        and not path.is_symlink()
                    ):
                        path.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    self._fail("owned temporary cleanup failure")
            self._worker_done.set()

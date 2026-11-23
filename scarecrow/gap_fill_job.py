"""After-Stop job: re-transcribe dropped live-STT windows from the archived WAV.

``stt_gaps.json`` locates each window live transcription dropped;
``turn_audio_map`` places it on the archive's per-segment files, so a window
that straddles a segment rotation is a list of ranges in two assets. This job
cuts those ranges, transcribes them through the speech-stack daemon (the same
call path as batch transcription) and records the text in ``stt_gap_fills.jsonl``
(``gap_fills``). It never writes ``transcript.jsonl`` and never raises into the
caller. Design, bounds and schema: ``docs/stt-gap-fills.md``.

The transcriber is injected (``transcribe``); only the production default
imports the daemon client, so tests never reach a real daemon.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from scarecrow import gap_fills as store
from scarecrow.roster_replay import STT_RATE
from scarecrow.session_layout import STT_GAPS
from scarecrow.turn_audio_map import build_turn_audio_map

log = logging.getLogger(__name__)

MAX_INTERVALS = 32
MAX_INTERVAL_SECONDS = 180.0
CHUNK_SECONDS = 30.0  # one daemon call; the daemon's steady-state deadline
DEADLINE_SECONDS = 240.0
MAX_RETRY_ATTEMPTS = 3
# A whole-job loss records the job's samples, and the span map covers the same
# audio, so the two agree to within resampling rounding.
_JOB_TOLERANCE_SECONDS = 0.25
ENGINE = "speech-stack daemon stt_pcm"

Transcribe = Callable[[np.ndarray, str, int], str]


class GapSttError(Exception):
    """One transcription call failed; ``bucket`` is its content-free reason."""

    def __init__(self, bucket: str) -> None:
        super().__init__(bucket)
        self.bucket = bucket


@dataclass
class GapFillOutcome:
    """Counts of what one run did, by interval status."""

    available: bool = True
    counts: dict[str, int] = field(default_factory=dict)
    calls: int = 0

    def add(self, status: str) -> None:
        self.counts[status] = self.counts.get(status, 0) + 1


def daemon_transcriber(model: str | None = None) -> Transcribe:
    """The production transcriber: ``Transcriber`` over the resident daemon.

    It keeps the batch path's per-call deadline and hallucination filter but
    makes no retry, so one call costs at most one daemon deadline (a failed
    window is retried by the next run). Any loss it reports raises
    ``GapSttError`` with the loss bucket, so a busy or failed call is never
    mistaken for silence.
    """
    from scarecrow.transcriber import Transcriber, TranscriberBindings

    losses: list[str] = []
    engine = Transcriber(
        TranscriberBindings(on_loss=lambda _source, bucket, _n: losses.append(bucket))
    )

    def transcribe(audio: np.ndarray, source: str, elapsed: int) -> str:
        losses.clear()
        text = engine.transcribe_batch(
            audio, elapsed, source=source, emit_callback=False, max_retries=0
        )
        if losses or text is None:
            raise GapSttError(losses[-1] if losses else "failed_drops")
        return text

    return transcribe


def _model_name() -> str:
    from scarecrow.config import config

    return str(config.PARAKEET_MODEL)


def _identity_valid(gap: dict) -> bool:
    """Whether a window has the fields every sidecar row must carry."""
    return (
        gap.get("source") in ("mic", "sys")
        and store.valid_seconds(gap.get("start_s"))
        and store.valid_seconds(gap.get("duration_s"))
    )


def _range_seconds(ranges: list[dict]) -> float:
    return sum((r["end_frame"] - r["start_frame"]) / r["sample_rate"] for r in ranges)


def _skip_reason(gap: dict) -> str | None:
    """Why a window cannot be re-transcribed safely, else None."""
    ranges = gap["ranges"]
    if not ranges:
        return "no_audio_position"
    if gap["ranges_rejected"]:
        return "range_rejected"
    if gap["bounds"] == "audio":
        return None
    if gap["bounds"] == "job":
        whole = abs(_range_seconds(ranges) - gap["duration_s"])
        if whole <= _JOB_TOLERANCE_SECONDS and not gap["unlocated"]:
            return None
        return "partial_job_loss"
    return "no_audio_position"


def _unlocated_seconds(gap: dict) -> float:
    """Seconds the archive never received; malformed extents count as none."""
    total = 0.0
    for item in gap.get("unlocated") or []:
        if not isinstance(item, dict):
            continue
        frames, rate = item.get("frames"), item.get("sample_rate")
        if store.valid_seconds(frames) and store.valid_seconds(rate) and rate:
            total += frames / rate
    return round(total, 3)


def _pcm_pieces(audio_map, gap: dict) -> list[np.ndarray]:
    """Mono 16 kHz audio of a window: one piece, or one per range if frames are gone.

    Contiguous audio across a segment rotation stays one stream so a word at the
    seam is not split; a window with missing frames is not joined across them.
    """
    from scarecrow.roster_replay import cut_turn_pcm

    if gap["unlocated"]:
        pieces = [
            cut_turn_pcm(audio_map, {"ranges": [r]}, apply_gain=True)
            for r in gap["ranges"]
        ]
    else:
        pieces = [cut_turn_pcm(audio_map, {"ranges": gap["ranges"]}, apply_gain=True)]
    return [p for p in pieces if p is not None and len(p)]


def _row(gap: dict, gaps_sha: str, status: str, **extra) -> dict:
    row = {
        "schema": store.SCHEMA,
        "interval_id": store.interval_id(gap),
        "gaps_sha256": gaps_sha,
        "source": gap["source"],
        "start_s": gap["start_s"],
        "duration_s": gap["duration_s"],
        "bucket": gap["bucket"],
        "bounds": gap["bounds"],
        "status": status,
        "reason": None,
        "text": "",
        "ranges": [
            {
                "audio_asset_id": r["audio_asset_id"],
                "segment_id": r.get("segment_id"),
                "start_frame": r["start_frame"],
                "end_frame": r["end_frame"],
                "sample_rate": r["sample_rate"],
            }
            for r in gap["ranges"]
        ],
        "audio_seconds": 0.0,
        "truncated_seconds": 0.0,
        "unlocated_seconds": _unlocated_seconds(gap),
        "provenance": {
            "kind": "after_stop_stt",
            "engine": ENGINE,
            "model": _model_name(),
            "attempted_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        },
    }
    row.update(extra)
    return row


class _Run:
    """One bounded pass over a recording's dropped windows."""

    def __init__(
        self,
        session: Path,
        transcribe: Transcribe,
        *,
        max_intervals: int,
        max_interval_seconds: float,
        deadline_seconds: float,
        clock: Callable[[], float],
        progress: Callable[[str], None] | None,
        cancelled: Callable[[], bool] | None,
    ) -> None:
        self.session = session
        self.transcribe = transcribe
        self.max_intervals = max_intervals
        self.max_interval_seconds = max_interval_seconds
        self.cutoff = clock() + deadline_seconds
        self.clock = clock
        self.progress = progress
        self.cancelled = cancelled
        self.outcome = GapFillOutcome()
        self.stop_reason: str | None = None

    def _halted(self) -> str | None:
        if self.stop_reason is None:
            if self._cancel_requested():
                self.stop_reason = "cancelled"
            elif self.clock() >= self.cutoff:
                self.stop_reason = "deadline"
        return self.stop_reason

    def _cancel_requested(self) -> bool:
        """Poll the owner's control; one that cannot be read means stop."""
        if self.cancelled is None:
            return False
        try:
            return bool(self.cancelled())
        except Exception:
            log.warning("Gap fill control unreadable; stopping", exc_info=True)
            return True

    def _transcribe_gap(self, audio_map, gap: dict, gaps_sha: str) -> dict:
        """Transcribe one eligible window into a row; failures stay in the row."""
        try:
            pieces = _pcm_pieces(audio_map, gap)
        except Exception as exc:
            # A short, missing or damaged WAV is this window's failure only;
            # ``failed`` lets a later run retry it without a daemon call first.
            log.warning("Gap fill audio unreadable: %s", type(exc).__name__)
            return _row(gap, gaps_sha, store.FAILED, reason="audio_unreadable")
        total = sum(len(p) for p in pieces) / STT_RATE
        if not pieces:
            return _row(gap, gaps_sha, store.SKIPPED, reason="audio_unreadable")
        budget = int(self.max_interval_seconds * STT_RATE)
        chunk = int(CHUNK_SECONDS * STT_RATE)
        texts: list[str] = []
        used = 0
        try:
            for piece in pieces:
                for start in range(0, len(piece), chunk):
                    take = min(chunk, budget - used, len(piece) - start)
                    if take <= 0:
                        break
                    if self._halted():
                        return _row(
                            gap, gaps_sha, store.NOT_ATTEMPTED, reason=self.stop_reason
                        )
                    self.outcome.calls += 1
                    text = self.transcribe(
                        piece[start : start + take], gap["source"], int(gap["start_s"])
                    )
                    used += take
                    if text and text.strip():
                        texts.append(text.strip())
        except GapSttError as exc:
            if exc.bucket == "unavailable_drops":
                self.stop_reason = "daemon_unavailable"
            return _row(gap, gaps_sha, store.FAILED, reason=exc.bucket)
        except Exception as exc:
            log.warning("Gap fill transcription failed: %s", type(exc).__name__)
            return _row(gap, gaps_sha, store.FAILED, reason=type(exc).__name__)
        text = " ".join(texts)[: store.MAX_TEXT_CHARS]
        return _row(
            gap,
            gaps_sha,
            store.FILLED if text else store.EMPTY,
            text=text,
            audio_seconds=round(used / STT_RATE, 3),
            truncated_seconds=round(max(0.0, total - used / STT_RATE), 3),
        )

    def run(self) -> GapFillOutcome:
        audio_map = build_turn_audio_map(self.session)
        gaps_sha = store.gaps_digest(self.session)
        if not audio_map.available or gaps_sha is None or not audio_map.gaps:
            self.outcome.available = False
            return self.outcome
        # A window without a valid identity cannot be a row; an identical
        # repeat is one window. Neither may make the sidecar unreadable.
        gaps = list(
            {
                store.interval_id(g): g for g in audio_map.gaps if _identity_valid(g)
            }.items()
        )
        # Rows answering this exact stt_gaps.json stay in place until replaced,
        # so readers never lose a recovered window while a later one is redone.
        rows = {
            r["interval_id"]: r
            for r in store.load_rows(self.session) or []
            if r["gaps_sha256"] == gaps_sha
        }
        todo = [
            (key, gap)
            for key, gap in gaps
            if rows.get(key, {}).get("status") not in store.TERMINAL
        ]
        attempts = 0
        for key, gap in todo:
            prior = rows.get(key, {})
            prior_attempts = prior.get("provenance", {}).get("retry_attempts", 0)
            if type(prior_attempts) is not int or prior_attempts < 0:
                prior_attempts = 0
            if (
                prior.get("status") == store.FAILED
                and prior_attempts >= MAX_RETRY_ATTEMPTS
            ):
                continue
            try:
                reason = _skip_reason(gap)
                if reason is not None:
                    row = _row(gap, gaps_sha, store.SKIPPED, reason=reason)
                elif self._halted():
                    row = _row(
                        gap, gaps_sha, store.NOT_ATTEMPTED, reason=self.stop_reason
                    )
                elif attempts >= self.max_intervals:
                    row = _row(
                        gap, gaps_sha, store.NOT_ATTEMPTED, reason="interval_cap"
                    )
                else:
                    attempts += 1
                    if self.progress is not None:
                        self.progress(
                            "Re-transcribing skipped audio "
                            f"({attempts} of {min(len(todo), self.max_intervals)})"
                        )
                    row = self._transcribe_gap(audio_map, gap, gaps_sha)
            except Exception as exc:
                # Content-free: the class name, never the message.
                log.warning("Gap fill window failed: %s", type(exc).__name__)
                malformed = isinstance(exc, (KeyError, TypeError, ValueError))
                row = _row(
                    {**gap, "ranges": [], "unlocated": []},
                    gaps_sha,
                    store.FAILED,
                    reason=(
                        "malformed"
                        if malformed
                        else exc.bucket
                        if isinstance(exc, GapSttError)
                        else type(exc).__name__
                    ),
                    interval_id=key,
                )
            if row["status"] == store.FAILED:
                attempts_used = prior_attempts + 1
                row["provenance"]["retry_attempts"] = attempts_used
                if attempts_used >= MAX_RETRY_ATTEMPTS:
                    row["provenance"]["retry_exhausted"] = True
            elif row["status"] == store.NOT_ATTEMPTED and prior_attempts:
                row["provenance"]["retry_attempts"] = prior_attempts
            rows[key] = row
            self._persist([rows[k] for k, _ in gaps if k in rows])
        for key, _ in gaps:
            if key in rows:
                self.outcome.add(rows[key]["status"])
        return self.outcome

    def _persist(self, rows: list[dict]) -> None:
        try:
            store.write_rows(self.session, rows)
        except (OSError, ValueError):
            log.warning("Could not write gap fills", exc_info=True)


def run_gap_fill(
    session_dir: Path | str,
    transcribe: Transcribe,
    *,
    max_intervals: int = MAX_INTERVALS,
    max_interval_seconds: float = MAX_INTERVAL_SECONDS,
    deadline_seconds: float = DEADLINE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    progress: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> GapFillOutcome:
    """Re-transcribe a stopped recording's dropped windows; record each outcome.

    Args:
        session_dir: The recording folder; only ``stt_gap_fills.jsonl`` is written.
        transcribe: ``(mono 16 kHz float32, source, window start second) -> text``;
            raises ``GapSttError`` on a failed call.
        max_intervals: Windows attempted in this run; the rest are retried later.
        max_interval_seconds: Audio transcribed per window (extra is counted).
        deadline_seconds: Wall-clock bound, checked before every daemon call.
        clock: Monotonic clock (injectable for tests).
        progress: Receives short status lines.
        cancelled: Polled between calls; true ends the run.

    Returns:
        Counts by status. Terminal rows from an earlier run are kept untouched
        and cost no daemon call; ``failed`` and ``not_attempted`` rows are retried.
    """
    return _Run(
        Path(session_dir),
        transcribe,
        max_intervals=max_intervals,
        max_interval_seconds=max_interval_seconds,
        deadline_seconds=deadline_seconds,
        clock=clock,
        progress=progress,
        cancelled=cancelled,
    ).run()


def run_after_stop_hook(
    session_dir: Path | str,
    *,
    progress: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> GapFillOutcome | None:
    """Post-session entry point: never raises, returns None on any failure."""
    try:
        if not STT_GAPS.at(Path(session_dir)).is_file():
            return None
        outcome = run_gap_fill(
            session_dir,
            _default_transcriber(),
            progress=progress,
            cancelled=cancelled,
        )
        filled = outcome.counts.get(store.FILLED, 0)
        if progress is not None and (outcome.calls or filled):
            progress(f"Recovered text for {filled} skipped stretch(es) of audio")
        return outcome
    except Exception:
        log.warning("Gap fill after Stop failed", exc_info=True)
        return None


def _default_transcriber() -> Transcribe:
    return daemon_transcriber()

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
from scarecrow.transcription_models import (
    COHERE_KEY,
    UPDATE_REQUIRED_CODE,
    InvalidTranscriptionSnapshotError,
    TranscriptionModelSnapshot,
    cohere_not_ready_code,
    load_session_transcription_model,
    snapshot_for_daemon_model,
)
from scarecrow.turn_audio_map import build_turn_audio_map

log = logging.getLogger(__name__)

MAX_INTERVALS = 32
MAX_INTERVAL_SECONDS = 180.0
CHUNK_SECONDS = 30.0  # one daemon call; the daemon's steady-state deadline
DEADLINE_SECONDS = 240.0
MAX_RETRY_ATTEMPTS = store.MAX_SLICE_ATTEMPTS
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


class GapNotReadyError(GapSttError):
    """The selected model cannot run yet; ``bucket`` is the recovery code.

    Raised for a missing Cohere runtime, missing or invalid assets, a worker
    that needs an update, or an unreadable session snapshot. The owner fixes
    these, so repair defers the slice without spending a retry attempt.
    """


@dataclass
class GapFillOutcome:
    """Counts of what one run did, by interval status."""

    available: bool = True
    counts: dict[str, int] = field(default_factory=dict)
    calls: int = 0
    yielded: bool = False

    def add(self, status: str) -> None:
        self.counts[status] = self.counts.get(status, 0) + 1


def daemon_transcriber(
    model: str | TranscriptionModelSnapshot | None = None,
    *,
    session_dir: Path | str | None = None,
) -> Transcribe:
    """The production transcriber: ``Transcriber`` over the resident daemon.

    It keeps the batch path's per-call deadline and hallucination filter but
    makes no retry, so one call costs at most one daemon deadline (a failed
    window is retried by the next run). Any loss it reports raises
    ``GapSttError`` with the loss bucket, so a busy or failed call is never
    mistaken for silence.
    """
    from speech_stack import client

    from scarecrow.transcriber import Transcriber, TranscriberBindings

    losses: list[str] = []
    failures: list[BaseException] = []
    state: dict[str, object] = {}

    def resolve() -> tuple[Transcriber, TranscriptionModelSnapshot | None]:
        """Build the engine on first use so a bad snapshot is a typed result."""
        if "engine" not in state:
            if isinstance(model, TranscriptionModelSnapshot):
                snapshot: TranscriptionModelSnapshot | None = model
            elif isinstance(model, str):
                snapshot = snapshot_for_daemon_model(model)
            elif session_dir is not None:
                snapshot = load_session_transcription_model(session_dir)
            else:
                snapshot = None  # no session given: the Parakeet default
            state["snapshot"] = snapshot
            state["engine"] = Transcriber(
                TranscriberBindings(
                    on_loss=lambda _source, bucket, _n: losses.append(bucket),
                    on_failure=lambda _source, exc: failures.append(exc),
                ),
                model_snapshot=snapshot,
            )
        return state["engine"], state["snapshot"]  # type: ignore[return-value]

    def transcribe(audio: np.ndarray, source: str, elapsed: int) -> str:
        try:
            engine, snapshot = resolve()
        except InvalidTranscriptionSnapshotError as exc:
            raise GapNotReadyError(exc.code) from exc
        losses.clear()
        failures.clear()
        text = engine.transcribe_batch(
            audio, elapsed, source=source, emit_callback=False, max_retries=0
        )
        if losses or text is None:
            cause = failures[-1] if failures else None
            code = cohere_not_ready_code(cause) if cause is not None else None
            if (
                code is None
                and isinstance(cause, client.ProtocolMismatch)
                and snapshot is not None
                and snapshot.key == COHERE_KEY
            ):
                code = UPDATE_REQUIRED_CODE
            if code is not None:
                raise GapNotReadyError(code)
            raise GapSttError(losses[-1] if losses else "failed_drops")
        return text

    return transcribe


def _model_name(session_dir: Path | str) -> str:
    """Daemon model id recorded for the session (Parakeet when legacy)."""
    return load_session_transcription_model(session_dir).model


def _identity_valid(gap: dict) -> bool:
    """Whether a window has the fields every sidecar row must carry."""
    return (
        gap.get("source") in ("mic", "sys")
        and store.valid_seconds(gap.get("start_s"))
        and store.valid_seconds(gap.get("duration_s"))
    )


def _range_seconds(ranges: list[dict]) -> float:
    return sum((r["end_frame"] - r["start_frame"]) / r["sample_rate"] for r in ranges)


def _slice_key(piece: int, start: int, end: int) -> str:
    """Stable identity for a bounded chunk of one parent gap interval."""
    return f"{piece}:{start}:{end}"


def _incomplete_audio(gap: dict) -> dict | None:
    """Fixed reason and notice when part of a dropped window is unavailable."""
    if gap.get("ranges_truncated") or gap.get("unlocated_truncated"):
        reason = "range_capacity"
    elif gap.get("unlocated"):
        reason = "audio_unarchived"
    elif gap.get("ranges_rejected"):
        reason = "archive_range_unavailable"
    elif gap.get("bounds") == "none" or not gap.get("ranges"):
        reason = "audio_unlocated"
    elif (
        gap.get("bounds") == "job"
        and abs(_range_seconds(gap["ranges"]) - gap["duration_s"])
        > _JOB_TOLERANCE_SECONDS
    ):
        reason = "loss_not_located"
    else:
        return None
    return {"reason": reason, "notice": store.INCOMPLETE_AUDIO_NOTICE}


def _needs_retry(row: dict | None) -> bool:
    """Resume pending rows and upgrade legacy rows without completeness data."""
    if row is None or row.get("status") not in store.TERMINAL:
        return True
    if row["status"] in (store.FILLED, store.EMPTY):
        truncated = row.get("truncated_seconds")
        return not store.valid_seconds(truncated) or truncated > 0
    if row["status"] == store.SKIPPED:
        return not isinstance(row.get("incomplete_audio"), dict)
    return False


def _skip_reason(gap: dict) -> str | None:
    """Why a window cannot be re-transcribed safely, else None."""
    ranges = gap["ranges"]
    if not ranges:
        return "range_capacity" if gap.get("ranges_truncated") else "no_audio_position"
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


def _row(model: str, gap: dict, gaps_sha: str, status: str, **extra) -> dict:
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
            "model": model,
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
        should_yield: Callable[[], bool] | None,
    ) -> None:
        self.session = session
        self.stop_reason: str | None = None
        try:
            self.model_name = _model_name(session)
        except InvalidTranscriptionSnapshotError as exc:
            # Never guess a model: every window stays pending with this code
            # and its audio stays on disk until the snapshot is repaired.
            self.model_name = "unavailable"
            self.stop_reason = exc.code
        self.transcribe = transcribe
        self.max_intervals = max_intervals
        self.max_interval_seconds = max_interval_seconds
        self.cutoff = clock() + deadline_seconds
        self.clock = clock
        self.progress = progress
        self.cancelled = cancelled
        self.should_yield = should_yield
        self.outcome = GapFillOutcome()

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

    def _yield_requested(self) -> bool:
        """Pause at a slice boundary when a new capture owns the runtime."""
        if self.should_yield is None:
            return False
        try:
            return bool(self.should_yield())
        except Exception:
            log.warning("Gap fill yield control unreadable; pausing", exc_info=True)
            return True

    def _transcribe_gap(
        self,
        audio_map,
        gap: dict,
        gaps_sha: str,
        prior: dict,
        save_progress: Callable[[dict], None],
    ) -> dict:
        """Transcribe stable PCM slices and persist each result immediately."""
        try:
            pieces = _pcm_pieces(audio_map, gap)
        except Exception as exc:
            # A short, missing or damaged WAV is this window's failure only;
            # ``failed`` lets a later run retry it without a daemon call first.
            log.warning("Gap fill audio unreadable: %s", type(exc).__name__)
            return _row(
                self.model_name, gap, gaps_sha, store.FAILED, reason="audio_unreadable"
            )
        total = sum(len(p) for p in pieces) / STT_RATE
        if not pieces:
            return _row(
                self.model_name,
                gap,
                gaps_sha,
                store.SKIPPED,
                reason="audio_unreadable",
                incomplete_audio={
                    "reason": "audio_unavailable",
                    "notice": store.INCOMPLETE_AUDIO_NOTICE,
                },
            )
        budget = max(0, int(self.max_interval_seconds * STT_RATE))
        slice_seconds = max(1.0, min(CHUNK_SECONDS, self.max_interval_seconds))
        chunk = int(slice_seconds * STT_RATE)
        progress = {
            item["key"]: dict(item)
            for item in prior.get("provenance", {}).get("slices", [])
            if isinstance(item, dict) and isinstance(item.get("key"), str)
        }
        row = _row(
            self.model_name, gap, gaps_sha, store.NOT_ATTEMPTED, reason="slice_pending"
        )
        row["provenance"]["slices"] = list(progress.values())
        row["provenance"]["retry_attempts"] = (
            max(0, prior.get("provenance", {}).get("retry_attempts", 0))
            if type(prior.get("provenance", {}).get("retry_attempts", 0)) is int
            else 0
        )
        prior_attempts = row["provenance"]["retry_attempts"]
        for item in progress.values():
            if item.get("status") == "running":
                item.update(status=store.FAILED, reason="interrupted", text="")
        if progress:
            row["provenance"]["slices"] = list(progress.values())

        plans: list[tuple[str, int, int, np.ndarray]] = []
        for piece_index, piece in enumerate(pieces):
            for start in range(0, len(piece), chunk):
                end = min(start + chunk, len(piece))
                key = _slice_key(piece_index, start, end)
                plans.append((key, piece_index, start, piece[start:end]))

        planned_keys = {entry[0] for entry in plans}
        progress = {key: item for key, item in progress.items() if key in planned_keys}
        row["provenance"]["slices"] = list(progress.values())

        def save_pending(reason: str, status: str = store.NOT_ATTEMPTED) -> dict:
            completed_samples = sum(
                len(audio)
                for key, _, _, audio in plans
                if progress.get(key, {}).get("status") in (store.FILLED, store.EMPTY)
            )
            row.update(
                status=status,
                reason=reason,
                text="",
                audio_seconds=round(completed_samples / STT_RATE, 3),
                truncated_seconds=round(
                    max(0.0, total - completed_samples / STT_RATE), 3
                ),
            )
            row["provenance"]["slices"] = list(progress.values())
            save_progress(row)
            return row

        run_samples = 0
        for key, piece_index, start, audio in plans:
            end = start + len(audio)
            item = progress.get(key)
            if item is not None and item.get("status") in (store.FILLED, store.EMPTY):
                continue
            attempts = item.get("attempts", 0) if item is not None else 0
            if type(attempts) is not int or attempts < 0:
                attempts = 0
            if item is None and not progress:
                attempts = prior_attempts
            if attempts >= MAX_RETRY_ATTEMPTS or (
                item is not None and item.get("reason") == "text_capacity"
            ):
                if item is not None:
                    row["provenance"]["retry_exhausted"] = True
                    return save_pending(
                        item.get("reason") or "failed_drops", store.FAILED
                    )
                attempts = 0
            if run_samples + len(audio) > budget:
                return save_pending("interval_cap")
            if self._halted() or self._yield_requested():
                reason = self.stop_reason or "capture_active"
                if reason == "capture_active":
                    self.outcome.yielded = True
                return save_pending(reason)

            item = {
                "key": key,
                "piece": piece_index,
                "start_sample": start,
                "end_sample": end,
                "status": "running",
                "text": "",
                "attempts": attempts + 1,
                "reason": None,
            }
            progress[key] = item
            row.update(status=store.NOT_ATTEMPTED, reason="slice_in_progress")
            row["provenance"]["slices"] = list(progress.values())
            save_progress(row)
            self.outcome.calls += 1
            try:
                text = self.transcribe(audio, gap["source"], int(gap["start_s"]))
                if not isinstance(text, str):
                    raise TypeError("transcriber returned non-text")
            except GapNotReadyError as exc:
                # Not a failed attempt: hand the attempt back, keep the code in
                # the persisted row, and stop this run (every later slice would
                # fail the same way) so a later run can finish once the owner
                # has installed the runtime or assets.
                item.update(status=store.FAILED, reason=exc.bucket, attempts=attempts)
                self.stop_reason = exc.bucket
                return save_pending(exc.bucket)
            except GapSttError as exc:
                item.update(status=store.FAILED, reason=exc.bucket)
                self._count_failed_attempt(row)
                if exc.bucket == "unavailable_drops":
                    self.stop_reason = "daemon_unavailable"
                row.update(status=store.FAILED, reason=exc.bucket)
                row["provenance"]["slices"] = list(progress.values())
                if item["attempts"] >= MAX_RETRY_ATTEMPTS:
                    row["provenance"]["retry_exhausted"] = True
                return save_pending(exc.bucket, store.FAILED)
            except Exception as exc:
                log.warning("Gap fill transcription failed: %s", type(exc).__name__)
                item.update(status=store.FAILED, reason=type(exc).__name__)
                self._count_failed_attempt(row)
                row.update(status=store.FAILED, reason=type(exc).__name__)
                row["provenance"]["slices"] = list(progress.values())
                if item["attempts"] >= MAX_RETRY_ATTEMPTS:
                    row["provenance"]["retry_exhausted"] = True
                return save_pending(type(exc).__name__, store.FAILED)

            text = text.strip()
            if len(text) > store.MAX_TEXT_CHARS:
                item.update(status=store.FAILED, reason="text_capacity", text="")
                row["provenance"]["retry_exhausted"] = True
                return save_pending("text_capacity", store.FAILED)
            item.update(
                status=store.FILLED if text else store.EMPTY,
                text=text,
                reason=None,
            )
            run_samples += len(audio)
            row["provenance"]["slices"] = list(progress.values())
            save_pending("slice_pending")
            if self.progress is not None:
                self.progress("Recovered one saved speech slice")

        all_slices_complete = all(
            progress.get(key, {}).get("status") in (store.FILLED, store.EMPTY)
            for key, _, _, _ in plans
        )
        if not all_slices_complete:
            return save_pending("interval_cap")
        completed_samples = sum(
            len(audio)
            for key, _, _, audio in plans
            if progress[key].get("status") in (store.FILLED, store.EMPTY)
        )
        texts = [
            progress[key]["text"]
            for key, _, _, _ in plans
            if progress[key].get("status") == store.FILLED and progress[key].get("text")
        ]
        combined_text = " ".join(texts)
        if len(combined_text) > store.MAX_TEXT_CHARS:
            row.update(
                status=store.FAILED,
                reason="text_capacity",
                text="",
                audio_seconds=round(completed_samples / STT_RATE, 3),
                truncated_seconds=0.0,
            )
            row["provenance"]["retry_exhausted"] = True
            row["provenance"]["slices"] = list(progress.values())
            return row
        row.update(
            status=store.FILLED if combined_text else store.EMPTY,
            reason=None,
            text=combined_text,
            audio_seconds=round(completed_samples / STT_RATE, 3),
            truncated_seconds=round(max(0.0, total - completed_samples / STT_RATE), 3),
        )
        row["provenance"]["slices"] = list(progress.values())
        incomplete = _incomplete_audio(gap)
        if incomplete is not None:
            row["incomplete_audio"] = incomplete
        return row

    def _deferred_row(
        self, gap: dict, gaps_sha: str, prior: dict, halted: str | None
    ) -> dict:
        """A pending row for a window this run does not attempt.

        Saved slice text and per-slice attempts of the prior row are carried
        over: deferring must never erase recovered words or reset a retry
        budget, or the slice would run again after the owner fixes the cause.
        """
        row = _row(
            self.model_name,
            gap,
            gaps_sha,
            store.NOT_ATTEMPTED,
            reason=halted or "interval_cap",
        )
        slices = prior.get("provenance", {}).get("slices")
        if isinstance(slices, list) and slices:
            row["provenance"]["slices"] = [dict(s) for s in slices]
            for field in ("audio_seconds", "truncated_seconds"):
                if store.valid_seconds(prior.get(field)):
                    row[field] = prior[field]
        return row

    def _count_failed_attempt(self, row: dict) -> None:
        attempts = row["provenance"].get("retry_attempts", 0)
        if type(attempts) is not int or attempts < 0:
            attempts = 0
        row["provenance"]["retry_attempts"] = attempts + 1

    def run(self) -> GapFillOutcome:
        return self._run_session()

    def _run_session(self) -> GapFillOutcome:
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
        todo = [(key, gap) for key, gap in gaps if _needs_retry(rows.get(key))]
        attempts = 0
        for key, gap in todo:
            prior = rows.get(key, {})
            prior_attempts = prior.get("provenance", {}).get("retry_attempts", 0)
            if type(prior_attempts) is not int or prior_attempts < 0:
                prior_attempts = 0
            if (
                prior.get("status") == store.FAILED
                and prior_attempts >= MAX_RETRY_ATTEMPTS
                and not prior.get("provenance", {}).get("slices")
            ):
                continue
            try:
                reason = _skip_reason(gap)
                if reason is not None:
                    row = _row(
                        self.model_name, gap, gaps_sha, store.SKIPPED, reason=reason
                    )
                    incomplete = _incomplete_audio(gap)
                    if incomplete is not None:
                        row["incomplete_audio"] = incomplete
                elif (halted := self._halted()) or attempts >= self.max_intervals:
                    row = self._deferred_row(gap, gaps_sha, prior, halted)
                else:
                    attempts += 1
                    if self.progress is not None:
                        self.progress(
                            "Re-transcribing skipped audio "
                            f"({attempts} of {min(len(todo), self.max_intervals)})"
                        )

                    def save_progress(saved_row: dict, interval_key=key) -> None:
                        rows[interval_key] = saved_row
                        self._persist([rows[k] for k, _ in gaps if k in rows])

                    row = self._transcribe_gap(
                        audio_map, gap, gaps_sha, prior, save_progress
                    )
            except Exception as exc:
                # Content-free: the class name, never the message.
                log.warning("Gap fill window failed: %s", type(exc).__name__)
                malformed = isinstance(exc, (KeyError, TypeError, ValueError))
                row = _row(
                    self.model_name,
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
                row_attempts = row["provenance"].get("retry_attempts", prior_attempts)
                if (
                    type(row_attempts) is not int or row_attempts <= prior_attempts
                ) and not row["provenance"].get("retry_exhausted"):
                    row["provenance"]["retry_attempts"] = prior_attempts + 1
                slices = row["provenance"].get("slices", [])
                if (
                    slices
                    and any(
                        item.get("attempts", 0) >= MAX_RETRY_ATTEMPTS for item in slices
                    )
                ) or (
                    not slices
                    and row["provenance"]["retry_attempts"] >= MAX_RETRY_ATTEMPTS
                ):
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
    should_yield: Callable[[], bool] | None = None,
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
    session_path = Path(session_dir)
    return _Run(
        session_path,
        transcribe,
        max_intervals=max_intervals,
        max_interval_seconds=max_interval_seconds,
        deadline_seconds=deadline_seconds,
        clock=clock,
        progress=progress,
        cancelled=cancelled,
        should_yield=should_yield,
    ).run()


def run_after_stop_hook(
    session_dir: Path | str,
    *,
    progress: Callable[[str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    should_yield: Callable[[], bool] | None = None,
) -> GapFillOutcome | None:
    """Post-session entry point: never raises, returns None on any failure."""
    session_path = Path(session_dir)
    try:
        if not STT_GAPS.at(session_path).is_file():
            return None
        outcome = run_gap_fill(
            session_path,
            _default_transcriber(session_path),
            progress=progress,
            cancelled=cancelled,
            should_yield=should_yield,
        )
        filled = outcome.counts.get(store.FILLED, 0)
        if progress is not None and (outcome.calls or filled):
            progress(f"Recovered text for {filled} skipped stretch(es) of audio")
        return outcome
    except Exception:
        log.warning("Gap fill after Stop failed", exc_info=True)
        return None


def _default_transcriber(session_dir: Path | str) -> Transcribe:
    """Production transcriber bound to the session's saved model snapshot."""
    return daemon_transcriber(session_dir=session_dir)

"""Regressions for the second independent review of the transcription selector.

One section per finding: (1) a FIFO in place of a preference or snapshot file,
(2) a Parakeet-labelled snapshot naming the Cohere model, (3) deferral keeping
saved slice text, (4) startup repair naming the real blocker for a model that
is not installed.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from scarecrow import gap_fills
from scarecrow import transcriber as transcriber_module
from scarecrow.gap_fill_job import GapNotReadyError, GapSttError, run_gap_fill
from scarecrow.native_runtime.recording_repair_scheduler import (
    RecordingRepairScheduler,
)
from scarecrow.session_layout import TRANSCRIPTION_MODEL, create_state_dir
from scarecrow.transcription_models import (
    COHERE_KEY,
    COHERE_MODEL_ID,
    PARAKEET_KEY,
    InvalidTranscriptionSnapshotError,
    TranscriptionModelSnapshot,
    load_session_transcription_model,
    validate_stt_response,
)
from tests import test_gap_fill_job as _gap
from tests.test_stt_gap_auto_recovery import (
    _Runtime,
    _saved_gap_session,
    _wait_for,
)
from tests.test_transcription_model_concurrency import _runtime, _store

client = transcriber_module.client
recording = _gap.recording  # shared fixture: one real two-segment recording


def _returns_within(fn, fifo: Path, seconds: float = 3.0):
    """Run *fn* on a thread; fail (and unblock it) if it hangs on the FIFO."""
    box: list[object] = []

    def call() -> None:
        try:
            box.append(fn())
        except BaseException as exc:  # the caller inspects what was raised
            box.append(exc)

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    thread.join(seconds)
    if thread.is_alive():
        # A blocked read-open returns once any writer appears: free the thread.
        os.close(os.open(fifo, os.O_RDWR | os.O_NONBLOCK))
        thread.join(2)
        pytest.fail("open() blocked on a FIFO")
    return box[0]


# -- finding 1: a FIFO never hangs Start or repair ---------------------------


def test_a_fifo_preference_file_never_hangs_start_and_keeps_the_last_good_value(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    assert store.save_transcription_model(COHERE_KEY, expected_revision=0) == 1
    runtime = _runtime(tmp_path, store, "a")
    try:
        assert runtime.transcription_model_snapshot().key == COHERE_KEY
        path = store.transcription_model_path
        path.unlink()
        os.mkfifo(path)
        snapshot = _returns_within(runtime.transcription_model_snapshot, path)
        assert snapshot.key == COHERE_KEY  # the cached selection applies
        raised = _returns_within(
            lambda: store.transcription_model_snapshot(lock=False), path
        )
        assert isinstance(raised, (OSError, ValueError))
    finally:
        runtime.shutdown()


def test_a_fifo_session_snapshot_is_untrusted_and_never_hangs_repair(
    tmp_path: Path,
) -> None:
    session = tmp_path / "session"
    session.mkdir()
    create_state_dir(session)
    path = TRANSCRIPTION_MODEL.at(session)
    os.mkfifo(path)
    raised = _returns_within(lambda: load_session_transcription_model(session), path)
    assert isinstance(raised, InvalidTranscriptionSnapshotError)


# -- finding 2: the Parakeet key cannot name the Cohere model ----------------


def test_a_parakeet_snapshot_naming_the_cohere_model_is_never_accepted(
    tmp_path: Path,
) -> None:
    session = tmp_path / "session"
    session.mkdir()
    create_state_dir(session)
    TRANSCRIPTION_MODEL.at(session).write_text(
        json.dumps({"key": PARAKEET_KEY, "model": COHERE_MODEL_ID, "revision": None})
    )
    with pytest.raises(InvalidTranscriptionSnapshotError):
        load_session_transcription_model(session)


def test_reply_validation_rejects_a_mislabelled_snapshot() -> None:
    mislabelled = TranscriptionModelSnapshot(
        key=PARAKEET_KEY, model=COHERE_MODEL_ID, revision=None
    )
    with pytest.raises(client.WorkerError):
        validate_stt_response(
            {"text": "x", "model": COHERE_MODEL_ID, "model_revision": None},
            mislabelled,
        )


# -- finding 3: deferring a window keeps its saved slice text ----------------


def _gap_error(code: str):
    def raiser(_audio, _source, _elapsed):
        raise GapNotReadyError(code) if code.startswith("cohere") else GapSttError(code)

    return raiser


@pytest.mark.parametrize(
    ("second_run_error", "limits", "reason"),
    [
        ("cohere_assets_missing", {}, "cohere_assets_missing"),
        ("unavailable_drops", {}, "daemon_unavailable"),
        (None, {"max_intervals": 1}, "interval_cap"),
    ],
    ids=["not_ready", "daemon_outage", "interval_cap"],
)
async def test_deferring_a_window_keeps_its_saved_slice_text_and_attempts(
    recording, second_run_error, limits, reason
) -> None:
    _gap._add_cross_boundary_interval(recording)
    audio = np.zeros(65 * 16000, dtype=np.float32)
    calls: list[int] = []

    def partial_progress(_audio, _source, elapsed):
        calls.append(elapsed)
        if len(calls) == 2:
            return "saved-text"  # first slice of the second window
        raise GapSttError("timeout_drops")

    def window(start: int) -> dict:
        return next(
            r for r in gap_fills.load_rows(recording) if int(r["start_s"]) == start
        )

    def kept(row: dict) -> list[tuple]:
        return [
            (s["status"], s["text"], s["attempts"]) for s in row["provenance"]["slices"]
        ]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("scarecrow.gap_fill_job._pcm_pieces", lambda *_a: [audio])
        run_gap_fill(recording, partial_progress)
        first, second = calls[0], calls[1]
        assert first != second
        before = kept(window(second))
        assert [item[0] for item in before] == ["filled", "failed"]

        # The first window ends this run early; the second is only deferred.
        second_run = (
            _gap_error(second_run_error) if second_run_error else (lambda *_a: "more")
        )
        run_gap_fill(recording, second_run, **limits)
        deferred = window(second)
        assert deferred["status"] == "not_attempted"
        assert deferred["reason"] == reason
        assert kept(deferred) == before

        resumed: list[int] = []

        def finish(_audio, _source, elapsed):
            resumed.append(elapsed)
            return "more"

        run_gap_fill(recording, finish)
    assert window(second)["text"].startswith("saved-text")
    assert resumed.count(second) == 2  # the saved slice did not run again


# -- finding 4: startup repair names the saved readiness blocker -------------


@pytest.mark.parametrize(
    "reason",
    ["cohere_assets_missing", "update_required", "transcription_snapshot_invalid"],
)
def test_startup_repair_reports_the_blocker_not_exhausted_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    session = _saved_gap_session(tmp_path, "capture-not-ready")
    digest = gap_fills.gaps_digest(session.session_dir)
    gap_fills.write_rows(
        session.session_dir,
        [
            {
                "schema": gap_fills.SCHEMA,
                "interval_id": "sys:1.0:2.0:timeout_drops",
                "gaps_sha256": digest,
                "source": "sys",
                "start_s": 1.0,
                "duration_s": 2.0,
                "status": gap_fills.NOT_ATTEMPTED,
                "reason": reason,
                "text": "",
                "ranges": [],
                "provenance": {"retry_attempts": 0, "slices": []},
            }
        ],
    )
    monkeypatch.setattr(
        gap_fills,
        "recovery_status",
        lambda _path: {"pending": True, "capacity_blocked": False},
    )
    runtime = _Runtime()
    calls: list[str] = []

    def repair(session_dir, **_kwargs):
        calls.append(Path(session_dir).name)
        return SimpleNamespace(available=True, yielded=False)

    scheduler = RecordingRepairScheduler(
        runtime, tmp_path, run_after_stop=repair, wait_interval=0.02
    )
    try:
        assert scheduler.schedule()
        assert _wait_for(
            lambda: any(f.get("recovery_cause") for _m, f in runtime.statuses)
        )
        causes = {f.get("recovery_cause") for _m, f in runtime.statuses} - {None}
        assert causes == {reason}
        assert len(calls) == 1  # deferred at once; no retry budget was spent
    finally:
        scheduler.stop()

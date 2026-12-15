"""A recording's transcription model is never guessed, and repair never starves.

Review round 1 (findings 4 and 5): only an ABSENT snapshot means legacy
Parakeet, and "the selected model is not installed yet" defers repair without
spending its persisted retry attempts.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scarecrow import gap_fills, transcription_models
from scarecrow import transcriber as transcriber_module
from scarecrow.audio_import_chunking import SAMPLE_RATE
from scarecrow.capture_executor.gap_recovery import _retry_exhaustion_cause
from scarecrow.config import Config
from scarecrow.gap_fill_job import run_after_stop_hook
from scarecrow.native_runtime.audio_import_storage import import_error_code
from scarecrow.native_runtime.components_transcription import evaluate_cohere_readiness
from scarecrow.recording_recovered_intervals import (
    read_recording_recovered_intervals,
)
from scarecrow.session_layout import TRANSCRIPTION_MODEL, create_state_dir
from scarecrow.transcriber import Transcriber
from scarecrow.transcription_models import (
    COHERE_KEY,
    COHERE_MODEL_ID,
    COHERE_REVISION,
    PARAKEET_KEY,
    InvalidTranscriptionSnapshotError,
    load_session_transcription_model,
    resolve_transcription_model,
    write_session_transcription_model,
)
from tests import test_transcription_model_replay as _replay
from tests._transcription_model_helpers import ready_caps
from tests.test_transcription_model_replay import (
    _cohere_stt,
    _real_gap_fill_transcriber,
)

client = transcriber_module.client
recording = _replay.recording  # shared fixture: one real two-segment recording

_GOOD_COHERE = {
    "key": COHERE_KEY,
    "model": COHERE_MODEL_ID,
    "revision": COHERE_REVISION,
}
BAD_SNAPSHOTS: dict[str, bytes] = {
    "corrupt_json": b"{not json",
    "deeply_nested": b"[" * 4000 + b"]" * 4000,
    "empty_file": b"",
    "not_an_object": b"[]",
    "unknown_key": json.dumps(
        {"key": "whisper-large", "model": "x", "revision": None}
    ).encode(),
    "wrong_revision_format": json.dumps({**_GOOD_COHERE, "revision": "main"}).encode(),
    "wrong_model_for_key": json.dumps({**_GOOD_COHERE, "model": "other"}).encode(),
    "parakeet_key_naming_the_cohere_model": json.dumps(
        {"key": PARAKEET_KEY, "model": COHERE_MODEL_ID, "revision": None}
    ).encode(),
    "parakeet_key_with_an_unknown_model": json.dumps(
        {"key": PARAKEET_KEY, "model": "some-other/daemon-model", "revision": None}
    ).encode(),
    "parakeet_with_revision": json.dumps(
        {"key": PARAKEET_KEY, "model": Config.PARAKEET_MODEL, "revision": "abc"}
    ).encode(),
}


def _session(tmp_path: Path) -> Path:
    session = tmp_path / "session"
    session.mkdir()
    create_state_dir(session)
    return session


def test_absent_snapshot_is_the_only_legacy_parakeet(tmp_path: Path) -> None:
    snap = load_session_transcription_model(_session(tmp_path))
    assert (snap.key, snap.model, snap.revision) == (
        PARAKEET_KEY,
        Config.PARAKEET_MODEL,
        None,
    )


@pytest.mark.parametrize("name", sorted(BAD_SNAPSHOTS))
def test_present_but_untrusted_snapshot_is_a_typed_error(
    tmp_path: Path, name: str
) -> None:
    session = _session(tmp_path)
    TRANSCRIPTION_MODEL.at(session).write_bytes(BAD_SNAPSHOTS[name])
    with pytest.raises(InvalidTranscriptionSnapshotError) as caught:
        load_session_transcription_model(session)
    assert caught.value.code == "transcription_snapshot_invalid"
    assert import_error_code(caught.value) == "transcription_snapshot_invalid"


class _RecursingJson:
    """``json`` whose parser overflows its stack, as deeply nested input can."""

    dumps = staticmethod(json.dumps)

    @staticmethod
    def loads(_raw):
        raise RecursionError("maximum recursion depth exceeded")


def test_a_parser_stack_overflow_is_a_typed_invalid_snapshot(tmp_path: Path) -> None:
    session = _session(tmp_path)
    write_session_transcription_model(session, resolve_transcription_model(COHERE_KEY))
    with (
        patch.object(transcription_models, "json", _RecursingJson),
        pytest.raises(InvalidTranscriptionSnapshotError) as caught,
    ):
        load_session_transcription_model(session)
    assert caught.value.code == "transcription_snapshot_invalid"


async def test_recovery_defers_when_the_snapshot_parser_overflows(
    recording: Path,
) -> None:
    write_session_transcription_model(
        recording, resolve_transcription_model(COHERE_KEY)
    )
    with (
        _real_gap_fill_transcriber(),
        patch.object(client, "stt_pcm", side_effect=AssertionError("no model run")),
        patch.object(transcription_models, "json", _RecursingJson),
    ):
        run_after_stop_hook(recording)
    rows = gap_fills.load_rows(recording)
    assert {r["status"] for r in rows} == {gap_fills.NOT_ATTEMPTED}
    assert {r["reason"] for r in rows} == {"transcription_snapshot_invalid"}


def test_a_symlinked_snapshot_is_untrusted(tmp_path: Path) -> None:
    session = _session(tmp_path)
    target = tmp_path / "elsewhere.json"
    write_session_transcription_model(session, resolve_transcription_model(COHERE_KEY))
    target.write_bytes(TRANSCRIPTION_MODEL.at(session).read_bytes())
    TRANSCRIPTION_MODEL.at(session).unlink()
    TRANSCRIPTION_MODEL.at(session).symlink_to(target)
    with pytest.raises(InvalidTranscriptionSnapshotError):
        load_session_transcription_model(session)


@pytest.mark.parametrize(
    "name", ["corrupt_json", "deeply_nested", "unknown_key", "wrong_revision_format"]
)
async def test_recovery_with_untrusted_snapshot_keeps_audio_and_runs_no_model(
    recording: Path, name: str
) -> None:
    TRANSCRIPTION_MODEL.at(recording).write_bytes(BAD_SNAPSHOTS[name])
    audio_before = sorted(p.name for p in recording.rglob("*.wav"))
    assert audio_before
    calls: list[object] = []

    def daemon(audio, **kwargs):
        calls.append(kwargs["model"])
        return {"text": "parakeet words"}

    with (
        _real_gap_fill_transcriber(),
        patch.object(client, "stt_pcm", side_effect=daemon),
    ):
        run_after_stop_hook(recording)

    assert calls == []
    rows = gap_fills.load_rows(recording)
    assert rows
    assert {r["status"] for r in rows} == {gap_fills.NOT_ATTEMPTED}
    assert {r["reason"] for r in rows} == {"transcription_snapshot_invalid"}
    assert not any(r.get("text") for r in rows)
    assert sorted(p.name for p in recording.rglob("*.wav")) == audio_before
    assert _retry_exhaustion_cause(recording) == "transcription_snapshot_invalid"

    # Repairing the snapshot lets the same retained audio be recovered.
    write_session_transcription_model(
        recording, resolve_transcription_model(COHERE_KEY)
    )
    with (
        _real_gap_fill_transcriber(),
        patch.object(client, "stt_pcm", side_effect=_cohere_stt),
    ):
        outcome = run_after_stop_hook(recording)
    assert outcome is not None and outcome.counts.get(gap_fills.FILLED) == 1


def _word_counts(recording: Path) -> list[int]:
    live = [
        str(row["text"])
        for row in map(
            json.loads, (recording / "transcript.jsonl").read_text().splitlines()
        )
        if row.get("type") == "transcript"
    ]
    recovered = [
        i.text for i in read_recording_recovered_intervals(recording).intervals
    ]
    words = " ".join(live + recovered).split()
    return [words.count(n) for n in ("10000", "11000", "12000")]


@pytest.mark.parametrize(
    "error",
    [
        client.WorkerError("cohere_assets_missing: model files are not installed"),
        client.WorkerError("cohere_assets_invalid: checksum mismatch"),
        client.WorkerError("cohere_runtime_missing: runtime not installed"),
        client.WorkerError("cohere_unknown_model: worker does not know the model"),
        client.WorkerError("cohere_worker_failed: decode crashed"),
        client.ProtocolMismatch("daemon lacks the capability"),
        "wrong_model",
        "wrong_revision",
    ],
    ids=[
        "assets_missing",
        "assets_invalid",
        "runtime_missing",
        "unknown_model",
        "worker_failed",
        "no_capability",
        "wrong_model",
        "wrong_revision",
    ],
)
async def test_a_worker_that_cannot_serve_the_model_never_spends_repair_attempts(
    recording: Path, error: object
) -> None:
    """One classifier: every such cause defers, then recovery fills once."""

    def unavailable(audio, **kwargs):
        if error == "wrong_model":
            return {"text": "x", "model": "parakeet", "model_revision": COHERE_REVISION}
        if error == "wrong_revision":
            return {"text": "x", "model": COHERE_MODEL_ID, "model_revision": "other"}
        raise error

    with (
        _real_gap_fill_transcriber(),
        patch.object(client, "stt_pcm", side_effect=unavailable),
    ):
        for _ in range(5):  # more runs than the three persisted attempts
            run_after_stop_hook(recording)

    (row,) = gap_fills.load_rows(recording)
    assert row["status"] == gap_fills.NOT_ATTEMPTED
    assert row["reason"].startswith("cohere_") or row["reason"] == "update_required"
    assert row["provenance"]["retry_attempts"] == 0
    assert not row["provenance"].get("retry_exhausted")
    assert all(s.get("attempts", 0) == 0 for s in row["provenance"]["slices"])
    assert _retry_exhaustion_cause(recording) == row["reason"]

    # Assets restored: the very same slices fill with the snapshot model.
    with (
        _real_gap_fill_transcriber(),
        patch.object(client, "stt_pcm", side_effect=_cohere_stt) as stt,
    ):
        outcome = run_after_stop_hook(recording)
    assert outcome is not None and outcome.counts.get(gap_fills.FILLED) == 1
    assert {c.kwargs["model"] for c in stt.call_args_list} == {COHERE_MODEL_ID}
    (row,) = gap_fills.load_rows(recording)
    assert row["text"] == "burst 11000"
    assert _word_counts(recording) == [1, 1, 1]


async def test_an_unclassified_worker_failure_still_spends_attempts(
    recording: Path,
) -> None:
    def broken(audio, **kwargs):
        raise client.WorkerError("decode crashed")

    with (
        _real_gap_fill_transcriber(),
        patch.object(client, "stt_pcm", side_effect=broken),
    ):
        for _ in range(4):
            run_after_stop_hook(recording)
    (row,) = gap_fills.load_rows(recording)
    assert row["status"] == gap_fills.FAILED
    assert row["reason"] == "worker_drops"
    assert row["provenance"].get("retry_exhausted") is True


@pytest.mark.parametrize(
    ("state", "availability"),
    [
        ("installed", "ready"),
        ("partial", "partial"),
        ("missing", "not_installed"),
        ("invalid", "invalid"),
    ],
)
def test_asset_state_maps_to_one_availability(state: str, availability: str) -> None:
    result = evaluate_cohere_readiness(ready_caps(asset_state=state))
    assert result == (
        availability,
        state,
        None if state == "installed" else "install_model",
    )


@pytest.mark.parametrize(
    "caps",
    [None, {"schema": 2}, ready_caps(runtime_ready=False)],
    ids=["older_daemon", "unknown_schema", "runtime_not_ready"],
)
def test_a_daemon_that_cannot_report_cohere_needs_an_update(caps) -> None:
    assert evaluate_cohere_readiness(caps) == (
        "update_required",
        "unknown",
        "update_worker",
    )


def _transcriber(model_key: str) -> Transcriber:
    engine = Transcriber(model_snapshot=resolve_transcription_model(model_key))
    engine._ready = True
    engine._model_manager = MagicMock()
    return engine


def test_empty_cohere_buffer_is_a_normal_empty_result() -> None:
    engine = _transcriber(COHERE_KEY)
    reply = {
        "text": "",
        "tokens": [],
        "model": COHERE_MODEL_ID,
        "model_revision": COHERE_REVISION,
    }
    with patch.object(client, "stt_pcm", return_value=reply):
        result = engine.transcribe_batch(np.zeros(0, dtype=np.float32), 5)
    assert result == ""
    assert result is not None
    assert engine.consecutive_failures == 0


def test_empty_cohere_reply_with_the_wrong_identity_is_still_rejected() -> None:
    engine = _transcriber(COHERE_KEY)
    reply = {"text": "", "tokens": [], "model": "other", "model_revision": "abc"}
    with patch.object(client, "stt_pcm", return_value=reply):
        result = engine.transcribe_batch(
            np.zeros(SAMPLE_RATE // 20, dtype=np.float32), 5
        )
    assert result is None


def test_a_not_installed_model_keeps_its_own_import_error_code() -> None:
    error = client.WorkerError("cohere_assets_missing: model files are not installed")
    assert import_error_code(error) == "cohere_assets_missing"

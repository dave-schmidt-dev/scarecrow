"""AEC support frames retain exact near-input writer-ticket provenance."""

from __future__ import annotations

import json
import threading
import time

import numpy as np
import pytest
import soundfile as sf

from scarecrow.aec_capture import EchoCancelledCapture
from scarecrow.aec_capture.components import AECTerminalError
from scarecrow.config import Config
from scarecrow.session import Session
from scarecrow.session.archive_spans import (
    load_archive_spans,
    validate_archive_interval,
)
from tests._aec_capture_support import TOTAL_CHANNELS, _drain_queue, _get_callback
from tests._aec_capture_support import aec_env as aec_env


def _session_and_bind(cap, tmp_path):
    session = Session(base_dir=tmp_path)
    registry = session.begin_archive_spans("recording")
    cap.bind_support_archive(session.session_dir, "recording", registry, 1)
    return session


def _input(value: float, frames: int = 480) -> np.ndarray:
    result = np.zeros((frames, TOTAL_CHANNELS), dtype=np.float32)
    result[:, 0] = value
    return result


def _finish_session(session):
    session.drain_archive_spans(time.monotonic() + 3)


def _rows(session, asset):
    path = session.session_dir / asset["provenance_file"]
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_cleaned_frames_use_their_acknowledged_tickets_across_dsp_failure(
    tmp_path, aec_env
):
    cap = EchoCancelledCapture(cfg=Config())
    session = _session_and_bind(cap, tmp_path)
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])
    process = cap._apm.process_stream
    calls = 0

    def fail_second(frame):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("synthetic second-frame APM failure")
        process(frame)

    cap._apm.process_stream = fail_second
    for value in (0.1, 0.2, 0.3):
        block = _input(value)
        callback(block, len(block), None, None)
    _drain_queue(cap)

    with pytest.raises(AECTerminalError, match="synthetic second-frame APM failure"):
        cap.stop()

    try:
        assert cap._support_archive.complete
        drain = cap.drain_buffer_with_spans()
        assert drain is not None and len(drain.audio) == 320
        assert [
            (span.archive_sample_start, span.sample_count)
            for span in drain.span_map.spans
        ] == [(0, 160), (160, 160)]

        registry = load_archive_spans(session.session_dir, "recording")
        asset = registry["assets"][0]
        spans = cap._support_archive.resolve(drain).span_map.spans
        assert [
            validate_archive_interval(session.session_dir, registry, span)[1:]
            for span in spans
        ] == [(0, 160), (160, 320)]
        rows = _rows(session, asset)
        callbacks = {
            row["callback_id"]: row for row in rows if row["type"] == "callback_extent"
        }
        assert set(callbacks) == {"cb-1", "cb-2", "cb-3"}
        failed = next(row for row in rows if row["type"] == "dsp_frame_failure")
        assert failed["callback_extents"] == [["cb-2", 160]]
        tickets = {
            row["callback_extents"][0][0]: row["writer_ticket"]
            for row in rows
            if row["type"] == "apm_near_frame"
        }
        acks = {
            row["writer_ticket"]: row for row in rows if row["type"] == "writer_ack"
        }
        assert set(tickets) == {"cb-1", "cb-3"}
        assert [acks[tickets[key]]["archive_start"] for key in ("cb-1", "cb-3")] == [
            0,
            160,
        ]
        audio, rate = sf.read(session.session_dir / "aec_near_input.wav", dtype="int16")
        assert rate == 16000
        assert np.all(audio[:160] == np.int16(0.1 * 32767))
        assert np.all(audio[160:] == np.int16(0.3 * 32767))
    finally:
        _finish_session(session)


def test_muted_near_frame_archives_zero_and_does_not_claim_cleaned_audio(
    tmp_path, aec_env
):
    cap = EchoCancelledCapture(cfg=Config())
    session = _session_and_bind(cap, tmp_path)
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])

    cap.pause(mic=True, far=False)
    block = _input(0.9)
    callback(block, len(block), None, None)
    _drain_queue(cap)
    cap.resume(mic=True, far=False)
    for value in (0.25, 0.5):
        block = _input(value)
        callback(block, len(block), None, None)
    _drain_queue(cap)
    cap.stop()

    try:
        drain = cap.drain_buffer_with_spans()
        assert drain is not None and len(drain.audio) == 320
        assert drain.span_map.spans[0].archive_sample_start is None
        assert drain.span_map.spans[1].archive_sample_start == 320
        registry = load_archive_spans(session.session_dir, "recording")
        asset = registry["assets"][0]
        audio, rate = sf.read(
            session.session_dir / "aec_near_input.wav",
            dtype="int16",
            always_2d=True,
        )
        assert rate == 16000 and len(audio) == 480
        assert np.count_nonzero(audio[:160]) == 0
        assert np.all(audio[160:320, 0] == np.int16(0.25 * 32767))
        assert np.all(audio[320:, 0] == np.int16(0.5 * 32767))
        rows = _rows(session, asset)
        first_frame = next(
            row for row in rows if row["type"] == "apm_near_frame" and row["muted"]
        )
        assert first_frame["callback_extents"] == [["cb-1", 160]]
        first_callback = next(
            row
            for row in rows
            if row["type"] == "callback_extent" and row["callback_id"] == "cb-1"
        )
        assert first_callback["mic_muted"] is True
    finally:
        _finish_session(session)


def test_dsp_queue_drop_and_portaudio_overflow_keep_distinct_evidence(
    tmp_path, aec_env
):
    cap = EchoCancelledCapture(cfg=Config())
    session = _session_and_bind(cap, tmp_path)
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])
    entered, release = threading.Event(), threading.Event()
    process = cap._apm.process_stream

    def delayed(frame):
        entered.set()
        assert release.wait(timeout=2)
        process(frame)

    cap._apm.process_stream = delayed
    cap._queue.maxsize = 1
    try:
        block = _input(0.1)
        callback(block, len(block), None, None)
        assert entered.wait(timeout=1)
        for value in (0.2, 0.3):
            block = _input(value)
            callback(
                block, len(block), None, "input overflow" if value == 0.3 else None
            )
        assert cap.drop_counts == {"input_overflow": 1, "queue_full": 1}
    finally:
        release.set()
    _drain_queue(cap)
    cap.stop()

    try:
        registry = load_archive_spans(session.session_dir, "recording")
        rows = _rows(session, registry["assets"][0])
        extent = next(
            row
            for row in rows
            if row["type"] == "callback_extent" and row["callback_id"] == "cb-3"
        )
        drop = next(row for row in rows if row["type"] == "dsp_queue_drop")
        assert extent["frames"] == 480
        assert extent["overflow_reported"] is True
        assert extent["overflow_missing_frames"] is None
        assert drop["callback_id"] == "cb-3"
        assert drop["callback_frames"] == 480
        assert drop["resampled_output_frames"] is None
    finally:
        _finish_session(session)


@pytest.mark.parametrize("input_rate", [48000, 44100], ids=["integer", "fractional"])
@pytest.mark.parametrize("bind_support", [False, True], ids=["unbound", "bound"])
def test_start_and_reopen_process_with_optional_support(
    tmp_path, aec_env, input_rate, bind_support
):
    """Support eligibility cannot break DSP or retain carry across a fresh start."""
    aec_env["handle"].sample_rate = float(input_rate)
    cap = EchoCancelledCapture(cfg=Config())
    session = _session_and_bind(cap, tmp_path) if bind_support else None
    try:
        for _ in range(2):
            cap.start()
            try:
                support_expected = bind_support and input_rate == 48000
                assert (cap._support_archive is not None) == support_expected
                block = _input(0.2, frames=input_rate // 100)
                callback = _get_callback(aec_env["fake_sd"])
                callback(block, len(block), None, None)
                _drain_queue(cap)
                assert not cap._callback_errors and not cap._dsp_errors
                audio = cap.drain_buffer()
                assert audio is not None and len(audio) == 160 and np.any(audio)
                # Leave an incomplete APM frame at close. A fresh start must
                # reset both audio and callback provenance carry together.
                tail = _input(0.3, frames=input_rate // 200)
                callback(tail, len(tail), None, None)
                _drain_queue(cap)
            finally:
                outcome = cap.stop()
                assert outcome.ok
    finally:
        if session is not None:
            _finish_session(session)


def test_fractional_input_rate_keeps_transcription_but_has_no_support_asset(
    tmp_path, aec_env
):
    aec_env["handle"].sample_rate = 44100.0
    cap = EchoCancelledCapture(cfg=Config())
    session = _session_and_bind(cap, tmp_path)
    cap.start()
    block = _input(0.2, frames=441)
    _get_callback(aec_env["fake_sd"])(block, len(block), None, None)
    _drain_queue(cap)
    assert cap._support_archive is None
    cap.stop()

    try:
        audio = cap.drain_buffer()
        assert audio is not None and len(audio) == 160
        assert not list(session.session_dir.glob("aec_near_input*"))
    finally:
        _finish_session(session)

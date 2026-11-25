"""
_stt_mic_source routing chokepoint (aec-alive/dead/never-warmed-up/none),
_discard_raw_if_aec_alive's bounded buffer and flush-on-handoff, the _pending_raw_flush
handoff-flag semantics, and _shutdown_context's stt_mic_source resolution.
"""

from __future__ import annotations

import threading
from unittest.mock import patch

import numpy as np

from scarecrow.audio_util import ChunkBuffer
from scarecrow.source_sample_clock import ClockContext, ClockEnvelope
from scarecrow.source_span_buffer import SourceSpan
from tests._app_aec_routing_support import _native_aec_observation
from tests.helpers import (
    _read_jsonl,
)
from tests.native_pipeline_harness import is_transcript, native_pipeline, wait_for_event

# _install_sync_teardown moved to tests/helpers.py (shared with
# test_app_sys_audio.py, which also exercises off-loop-dispatched recovery
# paths since the 2026-08-01 TUI-freeze fix).


# ---------------------------------------------------------------------------
# _stt_mic_source — the routing chokepoint (CR-3)
# ---------------------------------------------------------------------------


async def test_stt_mic_source_returns_aec_when_alive() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is aec


async def test_stt_mic_source_falls_back_to_raw_when_aec_dead() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner)
        assert not aec.is_alive
        assert owner._stt_source() is owner._audio_recorder


async def test_stt_mic_source_raw_when_aec_alive_but_never_warmed_up() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner, callback=False)
        assert aec.is_alive and not aec.has_received_callback
        assert owner._stt_source() is owner._audio_recorder


async def test_stt_mic_source_falls_back_to_raw_when_aec_capture_is_none() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        owner._aec_capture.stop()
        owner._aec_capture = None
        assert owner._stt_source() is owner._audio_recorder


# ---------------------------------------------------------------------------
# _discard_raw_if_aec_alive — PM-3 bounded raw buffer while AEC is live
# ---------------------------------------------------------------------------


async def test_discard_raw_calls_drain_buffer_once_when_aec_alive() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is owner._aec_capture  # the poll routes first
        raw = owner._audio_recorder
        with patch.object(
            raw,
            "discard_buffer_after_callback",
            wraps=raw.discard_buffer_after_callback,
        ) as drain:
            owner._discard_raw_if_aec_alive()
        assert drain.call_count == 1


async def test_discard_raw_noop_when_aec_dead() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _native_aec_observation(owner)
        raw = owner._audio_recorder
        with patch.object(raw, "drain_buffer", wraps=raw.drain_buffer) as drain:
            owner._discard_raw_if_aec_alive()
        assert drain.call_count == 0


async def test_discard_raw_noop_when_aec_alive_but_never_warmed_up() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner, callback=False)
        assert aec.is_alive and not aec.has_received_callback
        raw = owner._audio_recorder
        with patch.object(raw, "drain_buffer", wraps=raw.drain_buffer) as drain:
            owner._discard_raw_if_aec_alive()
        assert drain.call_count == 0


async def test_discard_raw_noop_when_mic_muted() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _native_aec_observation(owner, stale=False)
        owner.set_muted("mic", True)
        raw = owner._audio_recorder
        with patch.object(raw, "drain_buffer", wraps=raw.drain_buffer) as drain:
            owner._discard_raw_if_aec_alive()
        assert drain.call_count == 0


# ---------------------------------------------------------------------------
# _discard_raw_if_aec_alive — flush-on-handoff (2026-08-01 bugfix)
#
# Regression (owner manual test, 2026-08-01, ~/recordings/2026-08-01_17-23-35):
# during a cold-start AEC warm-up window, STT falls back to the raw recorder
# (see _stt_mic_source), which accumulates real speech in its own STT
# buffer. The instant AEC becomes alive, _discard_raw_if_aec_alive used to
# call rec.drain_buffer() and throw the return value away every tick,
# including the FIRST tick after the handoff — silently discarding whatever
# raw-mic audio had accumulated during the fallback window (AEC never
# captured it). The owner lost ~20s of speech this way. Fix: _stt_mic_source
# sets a one-shot _pending_raw_flush flag on the raw->aec transition;
# _discard_raw_if_aec_alive consumes it exactly once, submitting the drained
# buffer through the normal mic path instead of discarding it. Every
# subsequent tick (flag already consumed) goes back to a plain discard.
# ---------------------------------------------------------------------------


async def test_discard_raw_flushes_pending_buffer_on_handoff() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw = owner._audio_recorder
        assert owner._stt_source() is raw
        pcm = np.full((48000, 1), 16384, dtype=np.int16)
        raw._stream.feed(pcm)
        _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is raw
        assert owner._pending_raw_flush
        actual_drains = []
        original_drain = raw.drain_buffer_before_callback

        def record_drain(boundary_ns):
            result = original_drain(boundary_ns)
            actual_drains.append(result[0])
            return result

        with (
            patch.object(
                raw, "drain_buffer_before_callback", side_effect=record_drain
            ) as drain,
            patch.object(owner._batch, "submit", wraps=owner._batch.submit) as submit,
        ):
            owner._discard_raw_if_aec_alive()
        assert drain.call_count == 1 and submit.call_count == 1
        source, audio, _elapsed, spans = submit.call_args.args
        assert source == "mic"
        assert np.array_equal(audio, np.full(16000, 0.5, dtype=np.float32))
        assert audio is actual_drains[0].audio
        assert spans is actual_drains[0].span_map
        assert not owner._pending_raw_flush
        event = await wait_for_event(owner, is_transcript("mic"))
        assert is_transcript("mic")(event)
        owner.session.force_flush()
        assert (
            sum(
                is_transcript("mic")(event)
                for event in _read_jsonl(owner.session.transcript_path)
            )
            == 1
        )


async def test_handoff_tail_is_stamped_at_its_window_start_and_advances_it() -> None:
    # Owner recording 2026-10-21_13-50-29: the tail submitted at elapsed 28
    # began at the window start (0), and leaving the window at 0 stamped the
    # next 30 s AEC batch at 0 as well.
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw = owner._audio_recorder
        impl = owner._batch._impl
        impl._batch_window_start = 3
        owner._elapsed = 28
        assert owner._stt_source() is raw
        raw._stream.feed(np.full((48000, 1), 16384, dtype=np.int16))
        _native_aec_observation(owner, stale=False)
        owner._stt_source()
        with patch.object(impl, "_submit", wraps=impl._submit) as submit:
            owner._discard_raw_if_aec_alive()
        assert submit.call_count == 1
        source, _audio, stamp, _spans = submit.call_args.args
        assert (source, stamp) == ("mic", 3)
        assert impl._batch_window_start == 28


async def test_handoff_tail_queues_behind_a_running_mic_job() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw = owner._audio_recorder
        impl = owner._batch._impl
        assert owner._stt_source() is raw
        raw._stream.feed(np.full((48000, 1), 16384, dtype=np.int16))
        _native_aec_observation(owner, stale=False)
        owner._stt_source()
        with patch.object(impl, "_reap_source_future", return_value=False):
            owner._discard_raw_if_aec_alive()
        assert impl._loss.inflight_skips == 0


async def test_aec_ready_mid_poll_keeps_raw_tail_for_the_handoff() -> None:
    # The raw-only prefix is submitted from shared callback time, then the
    # AEC source becomes eligible on the following poll.
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw = owner._audio_recorder
        assert owner._stt_source() is raw
        raw._stream.feed(np.full((48000, 1), 16384, dtype=np.int16))
        aec = _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is raw
        assert owner._pending_raw_flush
        with patch.object(owner._batch, "submit", wraps=owner._batch.submit) as submit:
            owner._discard_raw_if_aec_alive()
        assert submit.call_count == 1
        assert len(submit.call_args.args[1]) == 16000
        assert not owner._pending_raw_flush
        assert owner._stt_source() is aec


async def test_first_poll_waits_for_inflight_raw_callback_before_aec_handoff() -> None:
    from tests.native_pipeline_harness import _bounded_wait, _settle_aec

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _bounded_wait(
            lambda: owner._runtime.lifecycle.active is None,
            "capture startup lease",
        )
        assert owner._recording and not owner._paused
        assert owner._session is not None
        raw = owner._audio_recorder
        aec = owner._aec_capture
        entered, release = threading.Event(), threading.Event()
        original_inner = raw._callback_inner

        def held_inner(*args, **kwargs):
            entered.set()
            assert release.wait(2)
            return original_inner(*args, **kwargs)

        pcm = np.full((4800, 1), 16384, dtype=np.int16)
        with patch.object(raw, "_callback_inner", side_effect=held_inner):
            worker = threading.Thread(target=lambda: raw._stream.feed(pcm), daemon=True)
            worker.start()
            try:
                assert entered.wait(2)
                assert raw.buffer_seconds == 0
                aec._stream.feed(np.zeros((480, 2), dtype=np.float32))
                _settle_aec(owner)
                assert aec.first_callback_monotonic_ns is not None

                submissions = []
                original_submit = owner._batch.submit

                def record_submit(*args, **kwargs):
                    submissions.append(args)
                    return original_submit(*args, **kwargs)

                source_results = []
                original_source = owner._stt_source

                def record_source():
                    result = original_source()
                    source_results.append(result)
                    return result

                with patch.object(owner._batch, "submit", side_effect=record_submit):
                    assert owner._runtime.lifecycle.active is None
                    with patch.object(owner, "_stt_source", side_effect=record_source):
                        owner.poll()
                        assert source_results == [raw]
                    assert owner._pending_raw_flush
                    assert not submissions
                    release.set()
                    worker.join(timeout=2)
                    assert not worker.is_alive()
                    assert raw.buffer_seconds > 0
                    owner.poll()

                assert submissions and submissions[0][0] == "mic"
                assert len(submissions[0][1]) == 1600
                assert np.allclose(submissions[0][1], 0.5)
                assert not owner._pending_raw_flush
                assert owner._stt_source_kind == "aec"
            finally:
                release.set()
                worker.join(timeout=2)
                assert not worker.is_alive()


async def test_rejected_raw_prefix_releases_bounded_fallback_to_raw_stt() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw = owner._audio_recorder
        assert owner._stt_source() is raw
        raw._stream.feed(np.full((4800, 1), 16384, dtype=np.int16))
        aec = _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is raw

        with patch.object(owner._batch, "submit", return_value=False) as submit:
            owner._discard_raw_if_aec_alive()
        assert submit.call_count == 1
        assert owner._pending_raw_handoff_drain is None
        assert not owner._pending_raw_flush
        assert owner._aec_handoff_blocked_boundary_ns == aec.first_callback_monotonic_ns

        raw._stream.feed(np.full((4800, 1), 8192, dtype=np.int16))
        assert owner._stt_source() is raw
        assert raw.buffer_seconds > 0


async def test_aec_loss_before_handoff_keeps_raw_stt_draining() -> None:
    from types import SimpleNamespace

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw = owner._audio_recorder
        assert owner._stt_source() is raw
        raw._stream.feed(np.full((4800, 1), 16384, dtype=np.int16))
        _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is raw and owner._pending_raw_flush

        system_boundary = owner._system_boundary
        owner._system_boundary = SimpleNamespace(reference_ready=False)
        assert owner._stt_source() is raw
        assert not owner._pending_raw_flush
        assert raw.buffer_seconds > 0
        owner._system_boundary = system_boundary

        submitted = []
        original_submit = owner._batch._impl._submit

        def record_submit(source, audio, elapsed, span_map=None):
            submitted.append((source, np.array(audio, copy=True)))
            return original_submit(source, audio, elapsed, span_map)

        with patch.object(owner._batch._impl, "_submit", side_effect=record_submit):
            owner._batch.pause_drain(raw, None, owner.elapsed)
        assert submitted and submitted[0][0] == "mic"
        assert np.allclose(submitted[0][1], 0.5)


async def test_mic_mute_cancels_pending_handoff_and_drains_raw_buffer() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw = owner._audio_recorder
        assert owner._stt_source() is raw
        raw._stream.feed(np.full((4800, 1), 16384, dtype=np.int16))
        _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is raw and owner._pending_raw_flush

        owner.set_muted("mic", True)
        assert not owner._pending_raw_flush
        assert owner._pending_raw_boundary_ns is None
        assert owner._pending_raw_handoff_drain is None
        assert raw.buffer_seconds == 0


async def test_stop_owns_raw_buffer_while_handoff_is_pending() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw = owner._audio_recorder
        aec = owner._aec_capture
        raw._stream.feed(np.full((4800, 1), 16384, dtype=np.int16))
        _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is raw and owner._pending_raw_flush

        submissions = []
        original_submit = owner._batch.submit

        def record_submit(*args, **kwargs):
            submissions.append(args)
            return original_submit(*args, **kwargs)

        with (
            patch.object(owner._batch, "submit", side_effect=record_submit),
            patch.object(
                owner._batch, "terminate", wraps=owner._batch.terminate
            ) as terminate,
        ):
            owner.stop()
        assert submissions and submissions[0][0] == "mic"
        assert len(submissions[0][1]) == 1600
        assert np.allclose(submissions[0][1], 0.5)
        assert terminate.call_args.args[0] is aec
        assert terminate.call_count == 1
        assert terminate.call_args.kwargs["flush"] is True


def _feed_aggregate_callback(owner, amplitude: float) -> None:
    aec = owner._aec_capture
    frames = aec._handle.sample_rate // 10
    block = np.zeros((frames, aec._handle.mic_channels + aec._handle.tap_channels))
    block[:, 0] = amplitude
    aec._stream.feed(block.astype(np.float32))


def _feed_raw_callback(owner, amplitude: int) -> None:
    raw = owner._audio_recorder
    frames = raw._sample_rate // 10
    raw._stream.feed(np.full((frames, 1), amplitude, dtype=np.int16))


def _poll_handoff_submissions(owner):
    from tests.native_pipeline_harness import _settle_aec

    for amplitude in (4096, 8192, 4096, 8192, 4096, 8192):
        _feed_raw_callback(owner, amplitude)

    _feed_aggregate_callback(owner, 0.375)
    _settle_aec(owner)
    for amplitude in (0.375,) * 5 + (0.0,) * 2:
        _feed_aggregate_callback(owner, amplitude)
        _settle_aec(owner)
        _feed_raw_callback(owner, 16384)

    owner._cfg.VAD_MIN_SILENCE_MS = 100
    submissions = []
    original_submit = owner._batch._impl._submit

    def record_submit(source, audio, elapsed, span_map=None):
        submissions.append((source, np.array(audio, copy=True)))
        return original_submit(source, audio, elapsed, span_map)

    with (
        patch.object(owner._batch._impl, "_submit", side_effect=record_submit),
        patch.object(owner._batch._impl, "_reap_source_future", return_value=True),
    ):
        owner.poll()
        assert owner._stt_source_kind == "aec"
        owner.poll()
    return submissions


def _assert_raw_then_aec(submissions) -> None:
    mic_audio = [audio for source, audio in submissions if source == "mic"]
    assert len(mic_audio) >= 2
    assert np.allclose(mic_audio[0][:3], 4096 / 32768)
    assert np.allclose(mic_audio[0][1600:1603], 8192 / 32768)
    assert np.allclose(mic_audio[1][:3], 0.375, atol=1e-4)


async def test_start_poll_submits_raw_prefix_before_newer_aec_audio() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw = owner._audio_recorder
        assert owner._stt_source() is raw
        submissions = _poll_handoff_submissions(owner)
        _assert_raw_then_aec(submissions)
        assert raw.buffer_seconds == 0


async def test_resume_poll_submits_raw_prefix_before_newer_aec_audio() -> None:
    from scarecrow.native_runtime import CommandName, RuntimeCommand

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is aec
        for name in (CommandName.PAUSE, CommandName.RESUME):
            assert owner._runtime.dispatch(RuntimeCommand(name, name.value, {})).ok
        assert owner._stt_source() is owner._audio_recorder
        submissions = _poll_handoff_submissions(owner)
        _assert_raw_then_aec(submissions)
        assert owner._audio_recorder.buffer_seconds == 0


async def test_discard_raw_flush_clears_flag_when_buffer_empty() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert owner._stt_source() is owner._audio_recorder
        _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is owner._aec_capture
        owner._pending_raw_flush = True
        owner._pending_raw_boundary_ns = owner._aec_capture.first_callback_monotonic_ns
        with (
            patch.object(
                owner._audio_recorder,
                "drain_buffer_before_callback",
                wraps=owner._audio_recorder.drain_buffer_before_callback,
            ) as drain,
            patch.object(owner._batch, "submit", wraps=owner._batch.submit) as submit,
        ):
            owner._discard_raw_if_aec_alive()
        assert drain.call_count == 1 and submit.call_count == 0
        assert not owner._pending_raw_flush


async def test_discard_raw_steady_state_discards_after_flush_consumed() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw = owner._audio_recorder
        owner._stt_source()
        pcm = np.full((48000, 1), 16384, dtype=np.int16)
        raw._stream.feed(pcm)
        _native_aec_observation(owner, stale=False)
        owner._stt_source()
        with (
            patch.object(
                raw,
                "drain_buffer_before_callback",
                wraps=raw.drain_buffer_before_callback,
            ) as handoff,
            patch.object(
                raw,
                "discard_buffer_after_callback",
                wraps=raw.discard_buffer_after_callback,
            ) as discard,
            patch.object(owner._batch, "submit", wraps=owner._batch.submit) as submit,
        ):
            owner._discard_raw_if_aec_alive()
            raw._stream.feed(pcm)
            owner._discard_raw_if_aec_alive()
        assert handoff.call_count == 1 and discard.call_count == 1
        assert submit.call_count == 1, "second tick must not submit again"
        assert raw.buffer_seconds == 0 and not owner._pending_raw_flush


# ---------------------------------------------------------------------------
# _stt_mic_source — _pending_raw_flush handoff-flag semantics
# ---------------------------------------------------------------------------


async def test_stt_mic_source_skips_empty_raw_handoff() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert owner._stt_source() is owner._audio_recorder
        assert not owner._pending_raw_flush
        _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is owner._aec_capture
        assert not owner._pending_raw_flush


async def test_stt_mic_source_no_pending_flush_on_initial_resolution() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is aec
        assert not owner._pending_raw_flush


async def test_stt_mic_source_no_pending_flush_when_staying_on_raw() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _native_aec_observation(owner)
        for _ in range(2):
            assert owner._stt_source() is owner._audio_recorder
        assert not owner._pending_raw_flush


async def test_handoff_without_timing_keeps_buffer_and_routes_raw(caplog) -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw = owner._audio_recorder
        assert owner._stt_source() is raw
        raw._buffer.append(np.full((48000, 1), 16384, dtype=np.int16), 0.5)
        _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is raw
        with patch.object(owner._batch, "submit", wraps=owner._batch.submit) as submit:
            owner._discard_raw_if_aec_alive()
        assert submit.call_count == 0
        assert raw.buffer_seconds == 1.0
        assert owner._stt_source() is raw
        assert any("reason=untimed" in row.getMessage() for row in caplog.records)


def test_callback_prefix_split_preserves_source_clock_mapping() -> None:
    context = ClockContext(
        "recording",
        1,
        "mic",
        "1",
        "audio_mic",
        "epoch",
        1000,
        ("mono",),
        "b" * 64,
        None,
        None,
        "mic-resource",
    )
    first = ClockEnvelope(context, 4, 0, 0, 4_000_000, "available")
    second = ClockEnvelope(context, 4, 4, 4_000_000, 8_000_000, "available")
    buffer = ChunkBuffer(1000, 1000, input_format="float32")
    buffer.append_with_spans(
        np.ones(4, dtype=np.float32),
        0.5,
        SourceSpan((first,)),
        callback_entry_ns=100,
    )
    buffer.append_with_spans(
        np.ones(4, dtype=np.float32) * 2,
        0.5,
        SourceSpan((second,)),
        callback_entry_ns=200,
    )

    assert buffer.callback_relation(150) == "older"
    assert buffer.callback_relation(50) == "newer"
    assert buffer.callback_relation(100) == "boundary"
    prefix, status = buffer.drain_before_callback(150)
    remainder = buffer.drain_buffer_with_spans()
    assert status == "proven"
    assert prefix.span_map.spans == (first,)
    assert remainder.span_map.spans == (second,)


# ---------------------------------------------------------------------------
# _shutdown_context — stt_mic_source resolution (CR-4)
# ---------------------------------------------------------------------------


async def test_shutdown_context_stt_mic_source_is_aec_when_live() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        aec = _native_aec_observation(owner, stale=False)
        batch = owner._batch
        with patch.object(
            owner._batch, "terminate", wraps=owner._batch.terminate
        ) as flush:
            owner.stop()
        assert flush.call_args.args[0] is aec
        assert flush.call_count == 1 and flush.call_args.kwargs["flush"] is True
        assert batch._impl._terminal_outcome.ok and aec._terminal_outcome.ok
        assert owner._aec_capture is None


async def test_shutdown_context_stt_mic_source_is_raw_when_aec_dead() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _native_aec_observation(owner)
        raw = owner._audio_recorder
        batch = owner._batch
        with patch.object(
            owner._batch, "terminate", wraps=owner._batch.terminate
        ) as flush:
            owner.stop()
        assert flush.call_args.args[0] is raw
        assert flush.call_count == 1 and flush.call_args.kwargs["flush"] is True
        assert batch._impl._terminal_outcome.ok and raw.is_durably_closed
        assert owner._audio_recorder is None


async def test_bound_reference_unready_keeps_raw_mic_fallback_tail():
    from types import SimpleNamespace

    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _native_aec_observation(owner, stale=False)
        owner._system_boundary = SimpleNamespace(reference_ready=False)
        raw = owner._audio_recorder
        assert owner._stt_source() is raw
        with patch.object(raw, "drain_buffer", wraps=raw.drain_buffer) as drain:
            owner._discard_raw_if_aec_alive()
            drain.assert_not_called()
        owner._system_boundary = None

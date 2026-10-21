"""
_stt_mic_source routing chokepoint (aec-alive/dead/never-warmed-up/none),
_discard_raw_if_aec_alive's bounded buffer and flush-on-handoff, the _pending_raw_flush
handoff-flag semantics, and _shutdown_context's stt_mic_source resolution.
"""

from __future__ import annotations

from unittest.mock import patch

import numpy as np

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
        with patch.object(raw, "drain_buffer", wraps=raw.drain_buffer) as drain:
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
        assert owner._stt_source() is owner._aec_capture
        assert owner._pending_raw_flush
        actual_drains = []
        original_drain = raw.drain_buffer_with_spans

        def record_drain():
            result = original_drain()
            actual_drains.append(result)
            return result

        with (
            patch.object(
                raw, "drain_buffer_with_spans", side_effect=record_drain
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
    # Owner recording 2026-10-21_15-17-38: AEC came alive after the poll had
    # routed STT to raw, and the discard then threw away 26 s of raw speech.
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        raw = owner._audio_recorder
        assert owner._stt_source() is raw
        raw._stream.feed(np.full((48000, 1), 16384, dtype=np.int16))
        _native_aec_observation(owner, stale=False)
        owner._discard_raw_if_aec_alive()  # same poll, routing still raw
        assert raw.buffer_seconds > 0.9
        assert owner._stt_source() is owner._aec_capture
        with patch.object(owner._batch, "submit", wraps=owner._batch.submit) as submit:
            owner._discard_raw_if_aec_alive()
        assert submit.call_count == 1
        assert len(submit.call_args.args[1]) == 16000


async def test_discard_raw_flush_clears_flag_when_buffer_empty() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert owner._stt_source() is owner._audio_recorder
        _native_aec_observation(owner, stale=False)
        owner._stt_source()
        assert owner._pending_raw_flush
        with (
            patch.object(
                owner._audio_recorder,
                "drain_buffer_with_spans",
                wraps=owner._audio_recorder.drain_buffer_with_spans,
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
                raw, "drain_buffer_with_spans", wraps=raw.drain_buffer_with_spans
            ) as handoff,
            patch.object(raw, "drain_buffer", wraps=raw.drain_buffer) as discard,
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


async def test_stt_mic_source_sets_pending_flush_on_raw_to_aec_transition() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert owner._stt_source() is owner._audio_recorder
        assert not owner._pending_raw_flush
        aec = _native_aec_observation(owner, stale=False)
        assert owner._stt_source() is aec
        assert owner._pending_raw_flush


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

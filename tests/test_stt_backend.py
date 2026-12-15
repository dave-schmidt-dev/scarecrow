"""Tests for scarecrow's daemon-only batch STT backend (M1 cutover).

The speech-stack daemon client is mocked at ``scarecrow.transcriber.client``.
These tests cover routing, error handling, warm-up, and worker-thread contracts;
the repository policy gate separately enforces the daemon-only architecture.

Taxonomy under test:
  * daemon routing — stt_pcm called with float32 audio + sample_rate=16000 +
    model; returned {"text": ...} is unwrapped.
  * Busy -> logged tick-skip (PM-3): no retry, no consecutive_failures bump, no
    circuit-breaker trip, but on_busy(source) still fires (INV-6 visibility).
  * INV-6 — every other typed daemon error (DaemonUnavailable mid-session,
    Timeout/GpuAborted/GpuSegfault/WorkerError/ConnectionLost) flows through the
    existing retry/failure path and is surfaced, never masked, never silently
    dropped.
  * DaemonUnavailable at preload -> fails loudly.
  * INV-3/INV-6 backend-switch gate — the daemon's blocking client call runs on
    the batch executor worker (never the caller/event-loop thread) and daemon
    failures stay surfaced through that path.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scarecrow import transcriber as transcriber_module
from scarecrow.config import Config
from scarecrow.transcriber import Transcriber, TranscriberBindings
from tests.native_pipeline_harness import native_pipeline

# The re-exported typed errors live on the real client module (imported
# unconditionally by transcriber.py). Reference them from there so patches
# target the same object.
client = transcriber_module.client


def _daemon_transcriber(bindings: TranscriberBindings | None = None) -> Transcriber:
    """Return a ready Transcriber isolated from runtime bootstrap details."""
    t = Transcriber(bindings, cfg=Config())
    t._model_manager = MagicMock()
    t._ready = True
    return t


# ---------------------------------------------------------------------------
# 2. Daemon routing — stt_pcm called correctly and result unwrapped
# ---------------------------------------------------------------------------


class TestDaemonRouting:
    def test_transcribe_parakeet_routes_through_stt_pcm(self) -> None:
        t = _daemon_transcriber()
        audio = np.zeros(16000, dtype=np.float32)
        captured: dict = {}

        def _fake_stt_pcm(a, **kwargs):
            captured["audio"] = a
            captured["kwargs"] = kwargs
            return {"text": "hello daemon"}

        with patch.object(client, "stt_pcm", side_effect=_fake_stt_pcm):
            text = t._transcribe_parakeet(audio)

        assert text == "hello daemon"  # unwrapped from {"text": ...}
        assert captured["audio"] is audio
        assert captured["audio"].dtype == np.float32
        assert captured["kwargs"]["sample_rate"] == 16000
        assert captured["kwargs"]["model"] == "mlx-community/parakeet-tdt-1.1b"

    def test_daemon_backend_transcribe_batch_emits_callback(self) -> None:
        results: list[tuple[str, int]] = []
        t = _daemon_transcriber(
            TranscriberBindings(
                on_batch_result=lambda text, elapsed: results.append((text, elapsed))
            )
        )
        with patch.object(client, "stt_pcm", return_value={"text": "routed text"}):
            text = t.transcribe_batch(
                np.zeros(16000, dtype=np.float32), batch_elapsed=30
            )

        assert text == "routed text"
        assert results == [("routed text", 30)]

    def test_snapshot_routes_cohere_model_and_preload(self) -> None:
        from scarecrow.transcription_models import (
            COHERE_KEY,
            COHERE_MODEL_ID,
            COHERE_REVISION,
            resolve_transcription_model,
        )

        snapshot = resolve_transcription_model(COHERE_KEY)
        t = Transcriber(cfg=Config(), model_snapshot=snapshot)
        t._model_manager = MagicMock()
        calls: list[dict] = []

        def _fake_stt_pcm(_audio, **kwargs):
            calls.append(kwargs)
            return {
                "text": "cohere text",
                "model": COHERE_MODEL_ID,
                "model_revision": COHERE_REVISION,
            }

        with patch.object(client, "stt_pcm", side_effect=_fake_stt_pcm):
            t.preload_batch_model()
            out = t._transcribe_parakeet(np.zeros(16000, dtype=np.float32))

        assert out == "cohere text"
        assert [c["model"] for c in calls] == [COHERE_MODEL_ID, COHERE_MODEL_ID]


# ---------------------------------------------------------------------------
# 3. Busy -> logged tick-skip (PM-3): no retry, no failure, no breaker trip
# ---------------------------------------------------------------------------


class TestBusyTickSkip:
    def test_busy_is_a_skip_not_a_failure(self) -> None:
        errors: list[tuple[str, str]] = []
        t = _daemon_transcriber(
            TranscriberBindings(on_error=lambda s, m: errors.append((s, m)))
        )

        with (
            patch.object(
                client, "stt_pcm", side_effect=client.Busy("broker at capacity")
            ) as mock_pcm,
            patch("scarecrow.transcriber.time.sleep") as mock_sleep,
        ):
            result = t.transcribe_batch(
                np.zeros(16000, dtype=np.float32), batch_elapsed=12
            )

        # "nothing this tick" sentinel, not None (which would be a failure).
        assert result == ""
        # No retry — exactly one attempt.
        assert mock_pcm.call_count == 1
        mock_sleep.assert_not_called()
        # Not counted as a failure -> circuit breaker never trips.
        assert t.consecutive_failures == 0
        # No error surfaced to the user.
        assert errors == []

    def test_busy_does_not_reset_prior_failures(self) -> None:
        """A Busy skip must leave an existing failure count untouched."""
        t = _daemon_transcriber()
        t._consecutive_failures = 3

        with (
            patch.object(client, "stt_pcm", side_effect=client.Busy("busy")),
            patch("scarecrow.transcriber.time.sleep"),
        ):
            result = t.transcribe_batch(np.zeros(16000, dtype=np.float32), 12)

        assert result == ""
        assert t.consecutive_failures == 3  # unchanged: neither success nor failure

    def test_busy_fires_on_busy_binding(self) -> None:
        """Busy invokes on_busy(source) exactly once — distinct from on_error
        (CR-1/INV-6: the skip stays visible instead of vanishing silently)."""
        busy_calls: list[str] = []
        errors: list[tuple[str, str]] = []
        t = _daemon_transcriber(
            TranscriberBindings(
                on_busy=lambda source: busy_calls.append(source),
                on_error=lambda s, m: errors.append((s, m)),
            )
        )

        with (
            patch.object(client, "stt_pcm", side_effect=client.Busy("busy")),
            patch("scarecrow.transcriber.time.sleep"),
        ):
            result = t.transcribe_batch(
                np.zeros(16000, dtype=np.float32), batch_elapsed=12, source="sys"
            )

        assert result == ""
        assert busy_calls == ["sys"]
        assert errors == []  # Busy is never an error


# ---------------------------------------------------------------------------
# 4. INV-6 — typed daemon errors surface through the existing failure path.
# ---------------------------------------------------------------------------


class TestTypedErrorsSurface:
    """INV-6 plus the task 1.5 per-exception policy (contract §3.2).

    The blanket "every typed error costs 3 attempts and counts toward the
    breaker" behavior this class used to assert is exactly what the contract
    replaces: a Timeout at three full deadlines was the dominant stall, and
    counting a DaemonUnavailable turned a 2 s daemon blip into a 60 s cooldown.
    The retry counts below are the client's own documented contract, not a
    local preference — see the ``_ERROR_POLICY`` comment.
    """

    @pytest.mark.parametrize(
        ("daemon_exc", "calls", "counts", "bucket"),
        [
            (client.Timeout("daemon worker timed out"), 2, True, "timeout_drops"),
            (client.GpuAborted("worker died: SIGABRT"), 1, True, "gpu_drops"),
            (client.GpuSegfault("worker died: SIGSEGV"), 1, True, "gpu_drops"),
            (client.WorkerError("worker failed: ValueError"), 3, True, "worker_drops"),
            (
                client.ConnectionLost("broker died mid-request"),
                2,
                True,
                "transport_drops",
            ),
            (
                client.DaemonUnavailable("broker vanished"),
                1,
                False,
                "unavailable_drops",
            ),
            (
                client.ProtocolMismatch("client 3 != daemon 4"),
                1,
                True,
                "protocol_drops",
            ),
        ],
    )
    def test_typed_error_follows_the_per_exception_policy(
        self, daemon_exc, calls: int, counts: bool, bucket: str
    ) -> None:
        errors: list[tuple[str, str]] = []
        losses: list[tuple[str, str, int]] = []
        t = _daemon_transcriber(
            TranscriberBindings(
                on_error=lambda s, m: errors.append((s, m)),
                on_loss=lambda s, b, n: losses.append((s, b, n)),
            )
        )

        with (
            patch.object(client, "stt_pcm", side_effect=daemon_exc) as mock_pcm,
            patch("scarecrow.transcriber.time.sleep"),
        ):
            result = t.transcribe_batch(np.zeros(16000, dtype=np.float32), 30)

        assert result is None
        assert mock_pcm.call_count == calls
        assert t.consecutive_failures == (1 if counts else 0)
        assert errors and errors[0][1] == (
            "Live transcription missed some audio. Recording continues; "
            "missed audio is retried after Stop."
        )
        # Every discarded batch is accounted, never only logged (INV-1).
        assert losses == [("mic", bucket, 16000)]

    def test_daemon_unavailable_sets_a_short_reprobe_backoff(self) -> None:
        """A blip must cost one skipped tick, not a breaker cooldown."""
        t = _daemon_transcriber()
        with (
            patch.object(
                client, "stt_pcm", side_effect=client.DaemonUnavailable("gone")
            ),
            patch("scarecrow.transcriber.time.sleep"),
            patch("scarecrow.transcriber.time.monotonic", return_value=100.0),
        ):
            t.transcribe_batch(np.zeros(16000, dtype=np.float32), 30)
        assert t.unavailable_until == 100.0 + transcriber_module.UNAVAILABLE_BACKOFF

    def test_explicit_max_retries_still_caps_the_policy(self) -> None:
        """Shutdown passes max_retries=0; the policy may not out-vote it."""
        t = _daemon_transcriber()
        with (
            patch.object(
                client, "stt_pcm", side_effect=client.WorkerError("boom")
            ) as mock_pcm,
            patch("scarecrow.transcriber.time.sleep"),
        ):
            t.transcribe_batch(np.zeros(160, dtype=np.float32), 30, max_retries=0)
        assert mock_pcm.call_count == 1


class TestBoundedDeadline:
    """Contract §3.1: the caller sets the deadline, never the 600 s default."""

    def test_first_call_gets_the_warmup_deadline_then_steady_state(self) -> None:
        t = _daemon_transcriber()
        seen: list[float] = []

        def _fake(audio, **kwargs):
            seen.append(kwargs["timeout"])
            return {"text": "ok"}

        with patch.object(client, "stt_pcm", side_effect=_fake):
            t.transcribe_batch(np.zeros(160, dtype=np.float32), 1)
            t.transcribe_batch(np.zeros(160, dtype=np.float32), 2)

        assert seen == [
            transcriber_module.STT_WARMUP_DEADLINE,
            transcriber_module.STT_DEADLINE,
        ]
        assert transcriber_module.STT_DEADLINE < 600.0  # not the client default

    def test_a_failed_first_call_does_not_spend_the_warmup_allowance(self) -> None:
        """The failure may have BEEN the model load; the next call still needs
        the wider allowance."""
        t = _daemon_transcriber()
        seen: list[float] = []

        def _fake(audio, **kwargs):
            seen.append(kwargs["timeout"])
            raise client.Timeout("still loading")

        with (
            patch.object(client, "stt_pcm", side_effect=_fake),
            patch("scarecrow.transcriber.time.sleep"),
        ):
            t.transcribe_batch(np.zeros(160, dtype=np.float32), 1)

        assert set(seen) == {transcriber_module.STT_WARMUP_DEADLINE}


# 5. Preload — warm ping; DaemonUnavailable fails loudly.
# ---------------------------------------------------------------------------


class TestPreload:
    def test_warm_ping_forces_daemon_load_without_local_model(self) -> None:
        t = _daemon_transcriber()
        captured: dict = {}

        def _fake_stt_pcm(a, **kwargs):
            captured["audio"] = a
            captured["kwargs"] = kwargs
            return {"text": ""}

        with patch.object(client, "stt_pcm", side_effect=_fake_stt_pcm):
            t.preload_batch_model()

        # A silence-buffer warm request at the 16kHz contract rate.
        assert captured["audio"].dtype == np.float32
        assert not np.any(captured["audio"])  # all-zero warm ping
        assert captured["kwargs"]["sample_rate"] == 16000
        assert captured["kwargs"]["model"] == "mlx-community/parakeet-tdt-1.1b"

    def test_daemon_unavailable_at_preload_fails_loudly(self) -> None:
        t = _daemon_transcriber()
        with (
            patch.object(
                client, "stt_pcm", side_effect=client.DaemonUnavailable("no broker")
            ),
            pytest.raises(RuntimeError) as excinfo,
        ):
            t.preload_batch_model()

        # Actionable message that __main__'s handler surfaces before sys.exit(1).
        assert "speech daemon is not running" in str(excinfo.value)
        assert excinfo.value.__cause__.__class__ is client.DaemonUnavailable


# ---------------------------------------------------------------------------
# 6. INV-3 / INV-6 backend-switch gate — the daemon's blocking call runs on the
#    batch executor worker (off the caller/event-loop thread) and failures stay
#    surfaced. This mirrors the app's _submit_batch_transcription dispatch.
# ---------------------------------------------------------------------------


class TestBackendSwitchGate:
    def test_daemon_call_runs_off_caller_thread(self) -> None:
        """The blocking stt_pcm executes on the batch worker, not the caller.

        In production every batch is submitted to the single-worker
        'batch-transcribe' executor, so the daemon I/O never runs on the Textual
        event-loop thread (INV-3). This asserts that dispatch boundary directly.
        """
        t = _daemon_transcriber()
        seen: dict = {}
        caller_thread = threading.current_thread().name

        def _record_thread(a, **kwargs):
            seen["thread"] = threading.current_thread().name
            return {"text": "ok"}

        with (
            patch.object(client, "stt_pcm", side_effect=_record_thread),
            ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="batch-transcribe"
            ) as ex,
        ):
            text = ex.submit(
                t.transcribe_batch,
                np.zeros(16000, dtype=np.float32),
                30,
                emit_callback=False,
            ).result(timeout=5)

        assert text == "ok"
        assert seen["thread"].startswith("batch-transcribe")
        assert seen["thread"] != caller_thread

    def test_daemon_failure_stays_surfaced_through_executor(self) -> None:
        """A daemon failure on the worker still surfaces via on_error (INV-6)."""
        errors: list[tuple[str, str]] = []
        t = _daemon_transcriber(
            TranscriberBindings(on_error=lambda s, m: errors.append((s, m)))
        )

        with (
            patch.object(client, "stt_pcm", side_effect=client.WorkerError("boom")),
            patch("scarecrow.transcriber.time.sleep"),
            ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="batch-transcribe"
            ) as ex,
        ):
            result = ex.submit(
                t.transcribe_batch,
                np.zeros(16000, dtype=np.float32),
                30,
                emit_callback=False,
            ).result(timeout=5)

        assert result is None
        assert t.consecutive_failures == 1
        assert errors and errors[0][1] == (
            "Live transcription missed some audio. Recording continues; "
            "missed audio is retried after Stop."
        )


# ---------------------------------------------------------------------------
# 7. INV-6 gate — canonical proof a daemon STT failure is surfaced (M1).
# scarecrow's STT is daemon-only, so transcriber.py is an INV-6 area (a
# dropped/failed transcription must never be silently swallowed). This is the
# gate test referenced from INVARIANTS.md.
# ---------------------------------------------------------------------------


def test_daemon_stt_failure_is_surfaced() -> None:
    """INV-6 gate: a daemon STT failure must reach on_error, never be swallowed.

    This is the canonical proof that a daemon-side WorkerError is surfaced to
    the user instead of being silently dropped.
    """
    errors: list[tuple[str, str]] = []
    t = _daemon_transcriber(
        TranscriberBindings(on_error=lambda s, m: errors.append((s, m)))
    )

    with (
        patch.object(client, "stt_pcm", side_effect=client.WorkerError("boom")),
        patch("scarecrow.transcriber.time.sleep"),
    ):
        result = t.transcribe_batch(np.zeros(16000, dtype=np.float32), batch_elapsed=30)

    assert result is None
    assert errors and errors[0][1] == (
        "Live transcription missed some audio. Recording continues; "
        "missed audio is retried after Stop."
    )


class TestContractConstants:
    """The numbers in reports/functionality-recovery-contract.md §3.1-§3.3 and
    the code must not drift apart. Values are asserted literally so that
    changing one without re-deriving it from a measurement fails here."""

    def test_stt_deadlines(self) -> None:
        assert transcriber_module.STT_DEADLINE == 30.0
        assert transcriber_module.STT_WARMUP_DEADLINE == 60.0
        assert transcriber_module.STT_TIMEOUT_RETRIES == 1
        assert transcriber_module.UNAVAILABLE_BACKOFF == 2.0
        # Worst case per batch, warm: deadline + retry delay + deadline.
        retries = transcriber_module.STT_TIMEOUT_RETRIES
        worst = transcriber_module.STT_DEADLINE * (retries + 1) + (
            transcriber_module._RETRY_DELAY * retries
        )
        assert worst < 90.0

    def test_breaker_lease(self) -> None:
        from scarecrow.batching import BatchCoordinator

        assert BatchCoordinator._BREAKER_COOLDOWN_START == 60.0
        assert BatchCoordinator._BREAKER_COOLDOWN_MAX == 300.0
        assert BatchCoordinator._MAX_CONSECUTIVE_FAILURES == 3

    def test_every_policy_row_names_a_real_loss_bucket(self) -> None:
        from scarecrow.batching import BatchLossLedger

        ledger = BatchLossLedger()
        for _kind, retries, _counts, bucket in transcriber_module._ERROR_POLICY:
            assert hasattr(ledger, bucket), bucket
            assert 0 <= retries <= transcriber_module._MAX_RETRIES


def test_busy_skip_is_counted_as_lost_audio() -> None:
    """A Busy tick drops an already-drained window, so it lands in busy_skips."""
    losses: list[tuple[str, str, int]] = []
    t = _daemon_transcriber(
        TranscriberBindings(on_loss=lambda s, b, n: losses.append((s, b, n)))
    )
    with (
        patch.object(client, "stt_pcm", side_effect=client.Busy("busy")),
        patch("scarecrow.transcriber.time.sleep"),
    ):
        result = t.transcribe_batch(
            np.zeros(16000, dtype=np.float32), batch_elapsed=12, source="sys"
        )
    assert result == ""
    assert losses == [("sys", "busy_skips", 16000)]


async def test_archive_writer_keeps_recording_during_retry_backoff() -> None:
    """A stalled STT retry must not pause the independent audio writer."""
    retry_waiting = threading.Event()
    release_retry = threading.Event()
    attempts = 0

    def stt_rpc(_audio, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise client.Timeout("synthetic worker timeout")
        return {"text": "retry completed"}

    def hold_backoff(_seconds):
        retry_waiting.set()
        assert release_retry.wait(10)

    async with native_pipeline(raw_only=True) as owner:
        recorder = owner.audio_recorder
        stream = recorder._stream
        batch = owner._batch
        with (
            patch.object(client, "stt_pcm", side_effect=stt_rpc),
            patch("scarecrow.transcriber.time.sleep", side_effect=hold_backoff),
        ):
            for _ in range(5):
                stream.feed(np.full((4800, 1), 5000, dtype=np.int16))

            def written_frames():
                with recorder._progress_lock:
                    return recorder._write_count

            deadline = time.monotonic() + 5
            while written_frames() < 5 and time.monotonic() < deadline:
                threading.Event().wait(0.01)
            assert written_frames() >= 5
            drained = recorder.drain_buffer_with_spans()
            assert drained is not None and len(drained.audio) > 0
            assert batch.submit("mic", drained.audio, 1, drained.span_map)
            assert retry_waiting.wait(5)

            writes_before_retry_audio = written_frames()
            for _ in range(3):
                stream.feed(np.full((4800, 1), 5000, dtype=np.int16))

            deadline = time.monotonic() + 5
            while (
                written_frames() < writes_before_retry_audio + 3
                and time.monotonic() < deadline
            ):
                threading.Event().wait(0.01)
            assert written_frames() >= writes_before_retry_audio + 3

            release_retry.set()
            future = batch.snapshot.pending_futures[0]
            assert "retry completed" in str(future.result(timeout=5))
            owner.stop()

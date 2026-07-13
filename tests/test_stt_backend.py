"""Tests for scarecrow's daemon-only batch STT backend (M1 cutover).

All model-free: the speech-stack daemon client is mocked at
``scarecrow.transcriber.client``. STT is daemon-only — there is no in-process
fallback to exercise separately (see HISTORY.md M1 for the cutover rationale:
mx.fft.rfft has no Metal kernel and crashes when the model is loaded on one
thread and generate() runs on another).

Taxonomy under test:
  * daemon routing — stt_pcm called with float32 audio + sample_rate=16000 +
    model; returned {"text": ...} is unwrapped; the in-process model is never
    loaded.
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
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scarecrow import transcriber as transcriber_module
from scarecrow.config import Config
from scarecrow.transcriber import Transcriber, TranscriberBindings

# The re-exported typed errors live on the real client module (imported
# unconditionally by transcriber.py). Reference them from there so patches
# target the same object.
client = transcriber_module.client


def _daemon_transcriber(bindings: TranscriberBindings | None = None) -> Transcriber:
    """A Transcriber whose model_manager is a mock (must never be touched —
    STT is daemon-only)."""
    t = Transcriber(bindings, cfg=Config())
    t._model_manager = MagicMock()
    t._ready = True
    return t


# ---------------------------------------------------------------------------
# 2. Daemon routing — stt_pcm called correctly; result unwrapped; no local load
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
        # Daemon mode must never load the in-process model.
        t._model_manager.get_parakeet_model.assert_not_called()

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
        t._model_manager.get_parakeet_model.assert_not_called()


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
# 4. INV-6 — typed daemon errors surface through the existing failure path,
#    never masked, never auto-fallen-back to in-process.
# ---------------------------------------------------------------------------


class TestTypedErrorsSurface:
    @pytest.mark.parametrize(
        "daemon_exc",
        [
            client.Timeout("daemon worker timed out"),
            client.GpuAborted("daemon worker died: SIGABRT"),
            client.GpuSegfault("daemon worker died: SIGSEGV"),
            client.WorkerError("daemon worker failed: ValueError"),
            client.ConnectionLost("broker died mid-request"),
            client.DaemonUnavailable("broker vanished mid-session"),
        ],
    )
    def test_typed_error_uses_existing_retry_and_failure_path(self, daemon_exc) -> None:
        errors: list[tuple[str, str]] = []
        t = _daemon_transcriber(
            TranscriberBindings(on_error=lambda s, m: errors.append((s, m)))
        )

        with (
            patch.object(client, "stt_pcm", side_effect=daemon_exc) as mock_pcm,
            patch("scarecrow.transcriber.time.sleep"),
        ):
            result = t.transcribe_batch(np.zeros(16000, dtype=np.float32), 30)

        # Handled exactly like an in-process failure today: retried 3x, then the
        # failure is surfaced and counted (so the breaker can eventually trip).
        assert result is None
        assert mock_pcm.call_count == 3  # 1 initial + 2 retries (not a Busy skip)
        assert t.consecutive_failures == 1
        assert errors and "after retries" in errors[0][1]
        # INV-6: NEVER auto-fall-back to the in-process model.
        t._model_manager.get_parakeet_model.assert_not_called()


# ---------------------------------------------------------------------------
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

        # A silence buffer at the 16kHz contract rate; never the local model.
        assert captured["audio"].dtype == np.float32
        assert not np.any(captured["audio"])  # all-zero warm ping
        assert captured["kwargs"]["sample_rate"] == 16000
        assert captured["kwargs"]["model"] == "mlx-community/parakeet-tdt-1.1b"
        t._model_manager.get_parakeet_model.assert_not_called()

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
        t._model_manager.get_parakeet_model.assert_not_called()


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
        assert errors and "after retries" in errors[0][1]


# ---------------------------------------------------------------------------
# 7. INV-6 gate — canonical proof a daemon STT failure is surfaced (M1).
# scarecrow's STT is daemon-only, so transcriber.py is an INV-6 area (a
# dropped/failed transcription must never be silently swallowed). This is the
# gate test referenced from INVARIANTS.md.
# ---------------------------------------------------------------------------


def test_daemon_stt_failure_is_surfaced() -> None:
    """INV-6 gate: a daemon STT failure must reach on_error, never be swallowed.

    scarecrow's STT is daemon-only (M1) — this is the canonical proof that a
    daemon-side failure (here, WorkerError) is surfaced to the user exactly
    like the old in-process failure path was, never silently dropped.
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
    assert errors and "after retries" in errors[0][1]

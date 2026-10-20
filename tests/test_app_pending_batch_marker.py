"""Actual batch ownership and native next-launch pending transcription warnings.

Native WARNING events replace on_mount toast presentation. Healthy STOP waits
for jobs; a batch deadline failure retains jobs and writes the legacy sentinel.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from concurrent.futures import CancelledError
from pathlib import Path
from unittest.mock import patch

import numpy as np

from scarecrow.batch_jobs.models import BatchTerminalError
from scarecrow.native_runtime import CommandName, RuntimeCommand
from scarecrow.pending_batch import MARKER_NAME
from tests._native_runtime_support import _MIC_AMPLITUDE, _fake_stt
from tests.native_pipeline_harness import (
    _bounded_wait,
    inject_mic_burst,
    native_pipeline,
)


def _marker(owner):
    return owner._cfg.DEFAULT_RECORDINGS_DIR / MARKER_NAME


@contextlib.contextmanager
def _blocked_jobs(owner, count):
    """Admit real coordinator futures; the synthetic neural RPC alone waits."""
    entered, release = threading.Event(), threading.Event()
    batch = owner._batch

    def rpc(audio, **kwargs):
        entered.set()
        assert release.wait(4), "Test did not release neural RPC"
        return _fake_stt(audio, **kwargs)

    with patch("scarecrow.transcriber.client.stt_pcm", side_effect=rpc):
        futures = ()
        try:
            audio = np.full(16000, _MIC_AMPLITUDE / 32768, np.float32)
            for index in range(min(count, 2)):
                assert batch.submit("mic" if index == 0 else "sys", audio, index)
            assert entered.wait(1)
            if count == 3:
                # Actual PAUSE is the production boundary allowed to queue a
                # further accepted mic tail behind the active per-source job.
                inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)
                assert owner._runtime.dispatch(
                    RuntimeCommand(CommandName.PAUSE, "queued-pause", {})
                ).ok
                deadline = time.monotonic() + 1
                while batch.snapshot.active_count != 3:
                    assert time.monotonic() < deadline, "Pause tail was not queued"
                    time.sleep(0.005)
            futures = batch.snapshot.pending_futures
            assert batch.snapshot.active_count == count
            yield batch, release
        finally:
            release.set()
            futures = futures or batch.snapshot.pending_futures
            for future in futures:
                with contextlib.suppress(CancelledError):
                    future.result(timeout=2)
            resources = batch._impl._terminal_resources
            if resources is not None:
                for thread in resources.executor._threads:
                    thread.join(timeout=2)
                    assert not thread.is_alive()
                shutdown_thread = batch._impl._terminal_outcome.shutdown_thread
                if shutdown_thread is not None:
                    shutdown_thread.join(timeout=2)
                    assert not shutdown_thread.is_alive()
                # The failed owner deliberately retains its Session. Once all
                # owned jobs have exited, close only this test's open file;
                # do not finalize or change the failed terminal receipt.
                transcript = owner.session._transcript_file
                if transcript is not None:
                    transcript.close()


def _failed_batch_stop(owner):
    """Expire the real batch only after actual source closure has succeeded."""
    batch = owner._batch
    terminate = batch.terminate

    def expired_batch(mic, system, *, deadline, **kwargs):
        # A tiny whole-Stop budget can expire during source fsync on a loaded
        # host. This test needs a batch failure, not an earlier source failure.
        assert owner.aec_capture._terminal_outcome.ok and system.terminal_outcome.ok
        assert owner.audio_recorder.is_durably_closed
        assert time.monotonic() < deadline
        return terminate(mic, system, deadline=time.monotonic(), **kwargs)

    with patch.object(batch, "terminate", side_effect=expired_batch):
        handle = owner._runtime.dispatch_operation(
            RuntimeCommand(CommandName.STOP, "pending-stop", {})
        )
        _bounded_wait(handle.future.done, "batch failure response")
        assert not handle.wait(0).ok
        _bounded_wait(lambda: owner._terminal_done, "terminal failure retention")
        assert isinstance(owner._terminal_error, BatchTerminalError)
        _bounded_wait(
            lambda: batch._impl._terminal_resources.executor._shutdown,
            "retained batch executor shutdown admission",
        )
    return owner._terminal_error


def _warnings(owner):
    return [
        event
        for event in owner._runtime.drain_events()
        if event.name.value == "warning"
    ]


async def test_count_pending_batch_futures_uses_snapshot_active_count(tmp_path) -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        with _blocked_jobs(owner, 3) as (batch, _release):
            with patch.object(batch, "reap", wraps=batch.reap) as reap:
                assert batch.snapshot.active_count == 3
            reap.assert_not_called()


async def test_count_pending_batch_futures_zero_when_all_done(tmp_path) -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        with _blocked_jobs(owner, 2) as (batch, release):
            release.set()
            for future in batch.snapshot.pending_futures:
                future.result(timeout=2)
            with patch.object(batch, "reap", wraps=batch.reap) as reap:
                assert batch.snapshot.active_count == 0
            reap.assert_not_called()


async def test_count_pending_batch_futures_zero_when_none_pending(tmp_path) -> None:
    async with native_pipeline(with_runtime=True) as owner:
        with patch.object(owner._batch, "reap", wraps=owner._batch.reap) as reap:
            assert owner._batch.snapshot.active_count == 0
        reap.assert_not_called()


async def test_on_unmount_writes_marker_when_batch_work_pending(tmp_path) -> None:
    async with native_pipeline(
        sys_audio=True, with_runtime=True, recordings_dir=tmp_path
    ) as owner:
        with _blocked_jobs(owner, 2) as (batch, _release):
            error = _failed_batch_stop(owner)
            assert isinstance(error, BatchTerminalError)
            assert batch._impl._terminal_resources.executor._shutdown
            data = json.loads(_marker(owner).read_text(encoding="utf-8"))
            assert data["pending_count"] == 2
            assert "timestamp" in data
            assert not batch._impl._terminal_outcome.ok


async def test_on_unmount_writes_no_marker_when_nothing_pending(tmp_path) -> None:
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        batch = owner._batch
        assert owner._runtime.dispatch(RuntimeCommand(CommandName.STOP, "stop", {})).ok
        assert (
            batch._impl._terminal_outcome.ok
            and batch._impl._terminal_outcome.executor_terminated
        )
        assert not _marker(owner).exists()


async def test_on_unmount_marker_write_is_best_effort(tmp_path) -> None:
    actual_write = Path.write_text

    def disk_full(path, *args, **kwargs):
        if path.name == MARKER_NAME:
            raise OSError("disk full")
        return actual_write(path, *args, **kwargs)

    async with native_pipeline(
        sys_audio=True, with_runtime=True, recordings_dir=tmp_path
    ) as owner:
        with _blocked_jobs(owner, 1) as (batch, _release):
            with patch.object(Path, "write_text", new=disk_full):
                error = _failed_batch_stop(owner)
            assert isinstance(error, BatchTerminalError)
            assert batch._impl._terminal_resources.executor._shutdown
            assert not _marker(owner).exists()
            assert not any(
                "disk full" in str(error)
                for error in batch._impl._terminal_outcome.errors
            )


async def test_check_pending_batch_marker_notifies_and_clears(tmp_path) -> None:
    marker = tmp_path / MARKER_NAME
    marker.write_text(
        json.dumps({"pending_count": 3, "timestamp": "2026-08-01T12:00:00"})
    )
    async with native_pipeline(
        with_runtime=True, start=False, recordings_dir=tmp_path
    ) as owner:
        assert not marker.exists()
        warnings = _warnings(owner)
        assert len(warnings) == 1
        assert "3 recordings were pending" in warnings[0].payload["message"]
        assert warnings[0].name.value == "warning"


async def test_check_pending_batch_marker_singular_grammar(tmp_path) -> None:
    marker = tmp_path / MARKER_NAME
    marker.write_text(
        json.dumps({"pending_count": 1, "timestamp": "2026-08-01T12:00:00"})
    )
    async with native_pipeline(
        with_runtime=True, start=False, recordings_dir=tmp_path
    ) as owner:
        warnings = _warnings(owner)
        assert (
            len(warnings) == 1
            and "1 recording was pending" in warnings[0].payload["message"]
        )
        assert not marker.exists()


async def test_check_pending_batch_marker_noop_when_absent(tmp_path) -> None:
    async with native_pipeline(
        with_runtime=True, start=False, recordings_dir=tmp_path
    ) as owner:
        assert _warnings(owner) == []
        assert not _marker(owner).exists()


async def test_check_pending_batch_marker_handles_malformed_json(tmp_path) -> None:
    marker = tmp_path / MARKER_NAME
    marker.write_text("not valid json {{{")
    async with native_pipeline(
        with_runtime=True, start=False, recordings_dir=tmp_path
    ) as owner:
        assert _warnings(owner) == []
        assert not marker.exists()


async def test_on_mount_surfaces_prior_run_marker(tmp_path) -> None:
    async with native_pipeline(
        sys_audio=True, with_runtime=True, recordings_dir=tmp_path
    ) as owner:
        with _blocked_jobs(owner, 2):
            _failed_batch_stop(owner)
            assert _marker(owner).exists()
    async with native_pipeline(
        with_runtime=True, start=False, recordings_dir=tmp_path
    ) as owner:
        assert not _marker(owner).exists()
        assert any(
            "2 recordings were pending" in event.payload["message"]
            for event in _warnings(owner)
        )


async def test_default_native_composition_consumes_marker_without_explicit_config(
    tmp_path,
):
    from scarecrow.config import Config
    from scarecrow.native_runtime import (
        RuntimeCoordinator,
        ScarecrowHeadlessCaptureOwner,
    )

    marker = tmp_path / MARKER_NAME
    marker.write_text(json.dumps({"pending_count": 1}))
    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path)
    with patch("scarecrow.config.config", cfg):
        before_binding = marker.read_bytes()
        owner = ScarecrowHeadlessCaptureOwner()
        assert owner._cfg is cfg
        assert marker.exists() and marker.read_bytes() == before_binding
        assert owner.session is owner.audio_recorder is owner.aec_capture is None
        runtime = RuntimeCoordinator(capture=owner, recordings_root=tmp_path)
        try:
            assert owner._cfg is cfg and owner.session is None
            assert not marker.exists()
            warnings = _warnings(owner)
            assert len(warnings) == 1
            assert warnings[0].payload["message"] == (
                "1 recording was pending when you last quit"
            )
            assert owner.audio_recorder is owner.aec_capture is None
        finally:
            runtime.shutdown()
            runtime.lifecycle.close()
            owner.close_capture_controls()

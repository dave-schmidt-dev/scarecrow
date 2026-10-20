"""Actual native in-flight result provenance and discard relocation ownership."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from unittest.mock import patch

from scarecrow.native_runtime import CommandName, RuntimeCommand, RuntimeState
from tests._native_runtime_support import (
    _MIC_AMPLITUDE,
    _MIC_TEXT,
    _SYS_AMPLITUDE,
    _SYS_TEXT,
    _fake_stt,
)
from tests.helpers import _read_jsonl, timeout_scale
from tests.native_pipeline_harness import (
    inject_mic_burst,
    inject_sys_burst,
    native_pipeline,
)

# Stop legitimately spends >= 1 s joining the live-speaker worker (its embedder
# child is still loading), so a 2 s bound is a load-dependent race on the test
# host, not a property under test. The bound only has to be finite.
_DEADLINE = 20.0 * timeout_scale()


def _command(owner, name):
    return owner._runtime.dispatch(RuntimeCommand(name, name.value, {}))


def _transcripts(session):
    session.force_flush()
    return [
        e for e in _read_jsonl(session.transcript_path) if e.get("type") == "transcript"
    ]


async def test_in_flight_sys_result_keeps_source_and_elapsed(tmp_path: Path) -> None:
    entered, release = threading.Event(), threading.Event()
    async with native_pipeline(
        with_runtime=True, sys_audio=True, recordings_dir=tmp_path
    ) as owner:
        session = owner.session
        inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE, silent_chunks=0)
        drain = owner.sys_capture.drain_buffer_with_spans()

        def rpc(audio, **kwargs):
            entered.set()
            assert release.wait(_DEADLINE)
            assert _fake_stt(audio, **kwargs)["text"] == _SYS_TEXT
            return {"text": "sys in-flight text"}

        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=rpc):
            try:
                assert owner._batch.submit("sys", drain.audio, 42, drain.span_map)
                assert entered.wait(_DEADLINE)
                handle = owner._runtime.dispatch_operation(
                    RuntimeCommand(CommandName.STOP), deadline=_DEADLINE
                )
                release.set()
                assert (await asyncio.to_thread(handle.wait, _DEADLINE)).ok
            finally:
                release.set()
        matching = [
            e for e in _transcripts(session) if e["text"] == "sys in-flight text"
        ]
        assert (
            len(matching) == 1
            and matching[0]["source"] == "sys"
            and matching[0]["elapsed"] == 42
        )


async def test_already_recorded_future_not_written_twice(tmp_path: Path) -> None:
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        session = owner.session
        inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE, silent_chunks=0)
        drain = owner.audio_recorder.drain_buffer_with_spans()
        with patch(
            "scarecrow.transcriber.client.stt_pcm",
            side_effect=lambda audio, **kw: {
                "text": "dedup text"
                if _fake_stt(audio, **kw)["text"] == _MIC_TEXT
                else ""
            },
        ):
            assert owner._batch.submit("mic", drain.audio, 10, drain.span_map)
            owner._on_batch_transcript("dedup text", 10, source="mic", include_ui=False)
            assert _command(owner, CommandName.STOP).ok
        assert [e["text"] for e in _transcripts(session)].count("dedup text") == 1


async def test_execute_discard_quit_reports_failure_when_relocation_fails(
    tmp_path: Path, monkeypatch
) -> None:
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        session, raw = owner.session, owner.audio_recorder
        transcript = session._transcript_file
        original_dir, rename = session.session_dir, Path.rename

        def fail(path, target):
            if path == original_dir:
                raise OSError("Simulated relocation failure (disk full)")
            return rename(path, target)

        monkeypatch.setattr(Path, "rename", fail)
        result = _command(owner, CommandName.DISCARD)
        assert not result.ok and "disk full" in result.error
        assert owner._runtime.state is RuntimeState.ERROR and not owner._discarded
        assert (
            original_dir.exists()
            and not (original_dir.parent / ".discarded" / original_dir.name).exists()
        )
        assert owner.session is session and raw.is_durably_closed
        assert any(
            item.resource is session
            for item in owner._resource_graph.quarantined().values()
        )
        errors = [e for e in owner._runtime.drain_events() if e.name.value == "error"]
        assert errors and any("disk full" in e.payload["message"] for e in errors)
        assert any(
            "Discard failed" in e.payload["message"]
            and str(original_dir) in e.payload["message"]
            for e in errors
        )
        # Native retains the exact session graph instead of a TUI completed slot.
        assert (
            transcript.closed
            and session._transcript_file is None
            and session._finalized
        )


async def test_execute_discard_quit_sets_discard_mode_on_success(
    tmp_path: Path,
) -> None:
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        session, raw = owner.session, owner.audio_recorder
        transcript = session._transcript_file
        original_dir = session.session_dir
        assert _command(owner, CommandName.DISCARD).ok
        assert owner._discarded and not owner.post_processing_pending
        assert owner._runtime.state is RuntimeState.DISCARDED
        assert (
            not original_dir.exists()
            and (original_dir.parent / ".discarded" / original_dir.name).exists()
        )
        assert raw.is_durably_closed and owner.audio_recorder is None
        assert (
            transcript.closed
            and session._transcript_file is None
            and session._finalized
        )


async def test_execute_discard_quit_releases_active_marker_on_success(
    tmp_path: Path,
) -> None:
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        session = owner.session
        transcript = session._transcript_file
        original_dir = session.session_dir
        assert session.active_marker_path.exists()
        assert _command(owner, CommandName.DISCARD).ok
        target = original_dir.parent / ".discarded" / original_dir.name
        assert target.exists() and not (target / ".active").exists()
        assert not owner.post_processing_pending
        assert (
            transcript.closed
            and session._transcript_file is None
            and session._finalized
        )


async def test_execute_discard_quit_relocation_failure_keeps_marker_live(
    tmp_path: Path, monkeypatch
) -> None:
    async with native_pipeline(with_runtime=True, recordings_dir=tmp_path) as owner:
        session = owner.session
        transcript = session._transcript_file
        original_dir, rename = session.session_dir, Path.rename

        def fail(path, target):
            if path == original_dir:
                raise OSError("Simulated relocation failure (disk full)")
            return rename(path, target)

        monkeypatch.setattr(Path, "rename", fail)
        result = _command(owner, CommandName.DISCARD)
        assert not result.ok and session.active_marker_path.exists()
        assert owner.session is session and not owner._discarded
        assert owner.resource_snapshot.state.value == "quarantined"
        assert (
            transcript.closed
            and session._transcript_file is None
            and session._finalized
        )

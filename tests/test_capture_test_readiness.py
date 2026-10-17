"""Real bridge/capture lifecycle with synthetic devices and model responses.

Unix socketpair exercises the supported production connection loop without a
Darwin pathname limit. Post-session model work is held at its launch seam;
audio closure is proved before the real marker-release completion is called.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import threading
import time
import wave
from pathlib import Path

import numpy as np
import pytest

from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    NativeBridgeServer,
    decode_frame,
    encode_frame,
)
from scarecrow.native_runtime import RuntimeState
from tests._native_runtime_support import _MIC_AMPLITUDE, _SYS_AMPLITUDE
from tests.helpers import _read_jsonl
from tests.native_pipeline_harness import (
    inject_mic_burst,
    inject_sys_burst,
    native_pipeline,
)
from tests.test_native_pipeline_harness import assert_source_pair


def _receive(sock, predicate):
    deadline = time.monotonic() + 5
    while True:
        data = bytearray()
        while not data.endswith(b"\n"):
            remaining = deadline - time.monotonic()
            assert remaining > 0, "bridge response deadline expired"
            sock.settimeout(remaining)
            chunk = sock.recv(1)
            assert chunk, "bridge closed before response"
            data.extend(chunk)
            assert len(data) <= 256 * 1024, "oversized bridge response"
        frame = decode_frame(bytes(data))
        if predicate(frame):
            return frame


class BridgeClient:
    """Drive serialized production commands over an owned Unix socketpair."""

    def __init__(self, server):
        self.server = server
        self.peer, self.sock = socket.socketpair()
        self.thread = threading.Thread(
            target=server.serve_connection, args=(self.peer,), daemon=True
        )

    def open(self):
        self.thread.start()
        self.sock.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "versions": [BRIDGE_VERSION],
                    "type": "hello",
                }
            )
        )
        assert _receive(self.sock, lambda frame: frame.get("type") == "hello_ack")

    def send(self, command, request_id, **payload):
        self.sock.sendall(
            encode_frame(
                {
                    "type": "command",
                    "command": command,
                    "request_id": request_id,
                    **payload,
                }
            )
        )
        response = _receive(
            self.sock, lambda frame: frame.get("request_id") == request_id
        )
        assert response["ok"], response.get("error")
        return response

    def close(self):
        with contextlib.suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()
        self.thread.join(timeout=2)
        self.server.close()
        self.peer.close()
        assert not self.thread.is_alive(), "test bridge connection leaked"


def _events(owner):
    owner.poll()
    owner.session.force_flush()
    return [
        event
        for event in _read_jsonl(owner.session.transcript_path)
        if event.get("type") == "transcript"
    ]


async def _new_pair(owner, baseline):
    deadline = time.monotonic() + 3
    while True:
        events = _events(owner)
        fresh = events[baseline:]
        by_source = {event.get("source"): event for event in fresh}
        if "mic" in by_source and "sys" in by_source:
            assert_source_pair(by_source["mic"], by_source["sys"])
            return by_source["mic"], by_source["sys"]
        source_times = [(event.get("source"), event.get("elapsed")) for event in events]
        assert time.monotonic() < deadline, (
            "fresh mic/system transcripts missing; "
            f"fresh_sources={[event.get('source') for event in fresh]}; "
            f"all_source_times={source_times}"
        )
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("initial_mode", ["include", "all"])
async def test_capture_readiness_bridge_lifecycle(
    tmp_path: Path, monkeypatch, initial_mode
):
    """Selection, two sources, pause/resume and terminal archives compose."""
    # Keep this capture acceptance hermetic: post-session completion is injected
    # below, and live summary/formatting must not load a real local model.
    monkeypatch.setenv("SCARECROW_LIVE_SUMMARY", "false")
    prefs_path = tmp_path / "prefs.json"
    prefs_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "revision": 0,
                "routing_mode": initial_mode,
                "include_bundle_ids": [],
                "exclude_bundle_ids": [],
                "mic_gain": "normal",
                "sys_gain": "normal",
            }
        )
    )
    async with native_pipeline(
        sys_audio=True,
        with_runtime=True,
        start=False,
        preferences_store=CapturePreferencesStore(prefs_path),
    ) as owner:
        runtime = owner._runtime
        assert owner.live_summary_scheduler is None
        model_completions = []

        def defer_model(on_complete):
            model_completions.append(on_complete)
            return True

        monkeypatch.setattr(owner, "begin_postprocessing", defer_model)
        client = BridgeClient(
            NativeBridgeServer(tmp_path / "unused.sock", runtime=runtime)
        )
        try:
            client.open()
            assert runtime.state is RuntimeState.IDLE and owner.session is None
            client.send(
                "start",
                "start",
                recordings_dir=str(owner._default_cfg().DEFAULT_RECORDINGS_DIR),
                name="fixture",
            )
            assert runtime.state is RuntimeState.RECORDING
            assert owner._preferences_store.snapshot().routing_mode == initial_mode
            fenced_count = 0
            if initial_mode == "include":
                assert owner._system_boundary is not None
                inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE)
                deadline = time.monotonic() + 0.2
                while time.monotonic() < deadline:
                    assert not any(
                        event.get("source") == "sys" for event in _events(owner)
                    )
                    await asyncio.sleep(0.01)
                system = owner.sys_capture
                fenced_count = system.routing_writer_barrier(
                    current=lambda: True, deadline=time.monotonic() + 2
                )
                assert fenced_count > 0
            client.send(
                "capture_preferences_update",
                "all",
                changes={"routing_mode": "all"},
                expected_revision=0,
            )
            assert owner._preferences_store.snapshot().routing_mode == "all"
            assert owner._system_boundary is None
            assert owner._system_capture_mode == "legacy_unqualified"
            assert not owner._tap_routing._filter_attempted
            assert not owner._cfg.ROUTING_HOST_GATE_OPEN

            # Real polling settles the raw-to-AEC handoff before speech arrives.
            # Without this, several virtual seconds injected before the first
            # poll can replay raw and cleaned copies with identical text keys.
            inject_sys_burst(owner, amplitude=0, loud_chunks=0, silent_chunks=1)
            deadline = time.monotonic() + 2
            while owner._pending_raw_flush or owner._stt_source_kind != "aec":
                assert time.monotonic() < deadline
                owner.poll()
                await asyncio.sleep(0.005)
            assert not _events(owner)
            # PCM injection runs faster than wall time. Let the first VAD drain
            # advance its real window stamp before later replaying identical text.
            deadline = time.monotonic() + 2
            while int(owner.elapsed) == 0:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.01)
            baseline = len(_events(owner))
            inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE)
            inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
            mic_event, sys_event = await _new_pair(owner, baseline)
            for mic, system in ((sys_event, mic_event), (None, sys_event)):
                with pytest.raises(AssertionError):
                    assert_source_pair(mic, system)

            raw_callback = owner.audio_recorder._stream.callback
            aggregate_callback = owner.aec_capture._stream.callback
            prior_second = int(owner.elapsed)
            client.send("pause", "pause")
            assert runtime.state is RuntimeState.PAUSED
            baseline = len(_events(owner))
            raw_callback(np.full((4800, 1), _MIC_AMPLITUDE, np.int16), 4800, None, None)
            late = np.full((4800, 2), _SYS_AMPLITUDE / 32768, np.float32)
            aggregate_callback(late, 4800, None, None)
            deadline = time.monotonic() + 0.2
            while time.monotonic() < deadline:
                assert len(_events(owner)) == baseline, (
                    "paused callback advanced transcript"
                )
                await asyncio.sleep(0.01)

            client.send("resume", "resume")
            assert runtime.state is RuntimeState.RECORDING
            # Identical source/text in the same recording second is deliberately
            # deduplicated. Wait for a new real recording second, never replay an
            # old event as evidence of resumed capture.
            deadline = time.monotonic() + 2
            while int(owner.elapsed) <= prior_second:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.01)
            # Replay the same source sequence used before Pause, so source
            # ordering is not an extra changing variable in this lifecycle check.
            inject_sys_burst(owner, amplitude=_SYS_AMPLITUDE)
            inject_mic_burst(owner, amplitude=_MIC_AMPLITUDE)
            await _new_pair(owner, baseline)

            raw, system, aec, session = (
                owner.audio_recorder,
                owner.sys_capture,
                owner.aec_capture,
                owner.session,
            )
            threads = [
                raw._writer_thread,
                system._writer_thread,
                aec._processing_thread,
                owner._poll_thread,
            ]
            client.send("stop", "stop")
            assert raw.is_durably_closed and system.is_durably_closed
            assert all(thread is None or not thread.is_alive() for thread in threads)
            for path, amplitude in (
                (raw._output_path, _MIC_AMPLITUDE),
                (system._output_path, _SYS_AMPLITUDE),
            ):
                assert not path.with_name(path.name + ".incomplete").exists()
                with wave.open(str(path)) as wav:
                    pcm = np.frombuffer(wav.readframes(wav.getnframes()), np.int16)
                assert len(pcm) > 0 and int(pcm.max()) == amplitude
                if path == system._output_path and fenced_count:
                    assert not np.any(pcm[:fenced_count])
                    assert len(pcm) > fenced_count
            # The active marker belongs to deferred model work until that work
            # completes; audio closure above is never inferred from this marker.
            deadline = time.monotonic() + 2
            while not model_completions:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.005)
            assert runtime.state is RuntimeState.PROCESSING
            assert session.active_marker_path.exists()
            owner.complete_postprocessing()
            model_completions.pop()(True, None)
            assert runtime.state is RuntimeState.STOPPED
            assert not session.active_marker_path.exists()
            assert not owner.post_processing_pending
        finally:
            client.close()

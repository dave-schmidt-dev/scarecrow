"""
Wire framing bounds and the core lifecycle/meter/transcript/decision socket protocol.
"""

from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import pytest

from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    BridgeProtocolError,
    NativeBridgeServer,
    decode_frame,
    encode_frame,
)
from scarecrow.native_runtime import (
    RuntimeCoordinator,
)
from tests._native_bridge_support import (
    _BridgeCapture,
    bridge_socket_path,
    recv_frame,
    recv_until,
)


def test_framing_is_versioned_and_bounded() -> None:
    encoded = encode_frame({"version": 1, "type": "status", "text": "ready"})
    assert encoded.endswith(b"\n")
    assert decode_frame(encoded)["type"] == "status"
    with pytest.raises(BridgeProtocolError):
        encode_frame({"text": "x" * 20}, max_bytes=10)
    with pytest.raises(BridgeProtocolError):
        decode_frame(b"[]\n")


def test_socket_bridge_handles_lifecycle_meters_transcripts_and_decision() -> None:
    path = bridge_socket_path(f"scarecrow-test-{time.time_ns()}.sock")
    server = NativeBridgeServer(
        path,
        runtime=RuntimeCoordinator(capture=_BridgeCapture()),
        handshake_timeout=1.0,
        idle_timeout=2.0,
    )
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2.0)
    client.connect(str(path))
    try:
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "versions": [BRIDGE_VERSION],
                    "type": "hello",
                }
            )
        )
        hello = recv_frame(client)
        assert hello["type"] == "hello_ack"
        assert {
            "commands",
            "events",
            "decisions",
            "audio_controls",
            "input_devices",
            "processing_recovery",
            "meters",
            "transcripts",
            "quick_stop",
            "speaker_recall",
        } <= set(hello["capabilities"])

        client.sendall(
            encode_frame(
                {
                    "type": "command",
                    "command": "start",
                    "request_id": "start-1",
                    "payload": {},
                }
            )
        )
        start = recv_until(client, lambda frame: frame.get("type") == "response")
        assert start["type"] == "response" and start["ok"] is True

        client.sendall(
            encode_frame(
                {"type": "command", "command": "status", "request_id": "status-1"}
            )
        )
        status = recv_until(client, lambda frame: frame.get("request_id") == "status-1")
        assert status["payload"]["state"] == "recording"

        server.runtime.emit_meter(0.5, 0.25, elapsed=1.0)
        server.runtime.emit_transcript("local words", final=True)
        # Runtime events are sent asynchronously by the single writer.
        events = [recv_frame(client), recv_frame(client)]
        assert {event["event"] for event in events} >= {"meter", "transcript"}

        client.sendall(
            encode_frame({"type": "command", "command": "stop", "request_id": "stop-1"})
        )
        stop = recv_until(client, lambda frame: frame.get("request_id") == "stop-1")
        assert stop["type"] == "response" and stop["ok"] is True
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_same_session_stop_replay_preserves_each_wire_request_id() -> None:
    """A replayed stop is correlated to its own socket request exactly once."""

    class CountingStopCapture(_BridgeCapture):
        def __init__(self) -> None:
            self.stop_calls = 0

        def stop(self):
            self.stop_calls += 1
            return "closed"

    path = bridge_socket_path(f"scarecrow-stop-replay-{time.time_ns()}.sock")
    capture = CountingStopCapture()
    server = NativeBridgeServer(
        path,
        runtime=RuntimeCoordinator(capture=capture),
        handshake_timeout=1.0,
        idle_timeout=2.0,
    )
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(1.0)
    client.connect(str(path))
    try:
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "versions": [BRIDGE_VERSION],
                    "type": "hello",
                }
            )
        )
        assert recv_frame(client)["type"] == "hello_ack"
        client.sendall(
            encode_frame({"type": "command", "command": "start", "request_id": "start"})
        )
        assert recv_until(client, lambda frame: frame.get("request_id") == "start")[
            "ok"
        ]

        client.sendall(
            encode_frame({"type": "command", "command": "stop", "request_id": "stop-1"})
        )
        first = recv_until(client, lambda frame: frame.get("request_id") == "stop-1")
        assert first["type"] == "response" and first["ok"] is True
        # The dedicated bridge stop path sends before clearing its busy flag.
        deadline = time.monotonic() + 1.0
        while server._stop_finalizing.is_set() and time.monotonic() < deadline:
            time.sleep(0.005)
        assert not server._stop_finalizing.is_set()

        client.sendall(
            encode_frame({"type": "command", "command": "stop", "request_id": "stop-2"})
        )
        second = recv_until(client, lambda frame: frame.get("request_id") == "stop-2")
        assert second["type"] == "response" and second["ok"] is True
        assert capture.stop_calls == 1
        client.settimeout(0.3)
        with pytest.raises(TimeoutError):
            recv_until(
                client,
                lambda frame: (
                    frame.get("type") == "response"
                    and frame.get("request_id") in {"stop-1", "stop-2"}
                ),
            )
    finally:
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


def test_socket_bridge_returns_busy_for_back_to_back_lifecycle_commands() -> None:
    class BlockingCapture(_BridgeCapture):
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()

        def start(self, _payload):
            self.started.set()
            self.release.wait(1.0)
            return "test-session"

    path = bridge_socket_path(f"scarecrow-busy-{time.time_ns()}.sock")
    capture = BlockingCapture()
    server = NativeBridgeServer(
        path,
        runtime=RuntimeCoordinator(capture=capture),
        handshake_timeout=1.0,
        idle_timeout=2.0,
    )
    server.start()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(2.0)
    client.connect(str(path))
    try:
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "versions": [BRIDGE_VERSION],
                    "type": "hello",
                }
            )
        )
        assert recv_frame(client)["type"] == "hello_ack"
        client.sendall(
            encode_frame(
                {"type": "command", "command": "start", "request_id": "start-1"}
            )
        )
        assert capture.started.wait(1.0)
        client.sendall(
            encode_frame(
                {"type": "command", "command": "pause", "request_id": "pause-1"}
            )
        )

        busy = recv_until(client, lambda frame: frame.get("request_id") == "pause-1")
        assert busy["ok"] is False
        assert busy["error_code"] == "busy"
        assert busy["request_id"] == "pause-1"

        capture.release.set()
        assert recv_until(client, lambda frame: frame.get("request_id") == "start-1")[
            "ok"
        ]
    finally:
        capture.release.set()
        client.close()
        server.close()
        thread.join(timeout=1.0)
        path.unlink(missing_ok=True)


# Synthetic fixture provenance: generated tones only, never recorded/user audio.
def _write_synthetic_tone_flac(
    path: Path, rate: int, channels: int, frames: int = 20500
):
    """Create deterministic PCM16 tone FLAC and its exact canonical samples."""
    import numpy as np
    import soundfile as sf

    clock = np.arange(frames, dtype=np.float64)
    tone = np.rint(12000 * np.sin(2 * np.pi * 440 * clock / rate)).astype(np.int16)
    samples = tone[:, None] if channels == 1 else np.column_stack((tone, -tone))
    sf.write(path, samples, rate, format="FLAC", subtype="PCM_16")
    return samples.astype("<f4") / np.float32(32768)


@pytest.mark.parametrize("rate", [16000, 24000, 44100, 48000])
@pytest.mark.parametrize("channels", [1, 2])
def test_synthetic_flac_explicit_span_decodes_once_and_pages_exactly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rate: int, channels: int
) -> None:
    import base64
    import hashlib
    import json

    import soundfile as sf

    from scarecrow.voice_clip_transport import (
        MAX_FRAME_BYTES,
        MAX_PAGE_BYTES,
        PCMPageAssembler,
        PCMPageProducer,
    )
    from scarecrow.voice_excerpt_audio import PCM_FORMAT, PCM_SPEC, decode_source_span

    path = tmp_path / "synthetic-tone-fixture.flac"
    expected_samples = _write_synthetic_tone_flac(path, rate, channels)
    original_read = sf.SoundFile.read
    reads = []

    def counted_read(source, *args, **kwargs):
        reads.append((source.tell(), args, kwargs.copy()))
        return original_read(source, *args, **kwargs)

    monkeypatch.setattr(sf.SoundFile, "read", counted_read)
    pcm = decode_source_span(path, start_frame=137, frame_count=20000)
    assert reads == [
        (
            137,
            (),
            {
                "frames": 20000,
                "dtype": "float32",
                "always_2d": True,
            },
        )
    ]
    expected = expected_samples[137:20137].astype("<f4").tobytes(order="C")
    assert pcm.data == expected
    assert pcm.metadata.source_start_frame == 137
    assert pcm.metadata.frame_count == 20000
    assert pcm.metadata.sample_rate == rate
    assert pcm.metadata.channels == channels
    assert pcm.metadata.total_bytes == len(expected) == 20000 * channels * 4
    assert pcm.metadata.sha256 == hashlib.sha256(expected).hexdigest()
    assert (pcm.metadata.format, pcm.metadata.spec) == (PCM_FORMAT, PCM_SPEC)

    producer = PCMPageProducer(pcm)
    assembler = PCMPageAssembler(producer.manifest)
    offset = 0
    cursor = producer.manifest.cursor(0)
    pages = []
    while offset < len(expected):
        page = producer.page(offset, cursor=cursor)
        assert page == producer.page(offset, cursor=cursor)
        assert 0 < len(page.data) <= MAX_PAGE_BYTES
        assert len(page.data) % (channels * 4) == 0
        encoded = page.encode()
        assert len(encoded) < MAX_FRAME_BYTES
        wire = json.loads(encoded)
        assert base64.b64decode(wire["data"], validate=True) == page.data
        assert wire["manifest_id"] == producer.manifest.identity
        assembler.accept(page)
        pages.append(page.data)
        offset += len(page.data)
        cursor = page.next_cursor
    assert len(pages) >= 2
    assert b"".join(pages) == expected
    assert assembler.finish() == pcm
    assert reads == [
        (
            137,
            (),
            {
                "frames": 20000,
                "dtype": "float32",
                "always_2d": True,
            },
        )
    ]


def _synthetic_transport_pcm():
    """In-memory synthetic PCM provenance for transport mutation tests."""
    import hashlib

    import numpy as np

    from scarecrow.voice_excerpt_audio import CanonicalPCM, PCMMetadata

    data = np.linspace(-0.25, 0.25, 40000, dtype="<f4").tobytes()
    metadata = PCMMetadata(
        17, 20000, 16000, 2, len(data), hashlib.sha256(data).hexdigest()
    )
    return CanonicalPCM(metadata, data)


@pytest.mark.parametrize(
    "fault",
    [
        "misaligned",
        "short",
        "oversized",
        "offset",
        "index",
        "manifest",
        "cursor",
        "next_cursor",
        "digest",
        "payload",
        "mutable",
    ],
)
def test_pcm_pages_reject_malformed_without_advancing(fault: str) -> None:
    from dataclasses import replace

    from scarecrow.voice_clip_transport import (
        PageError,
        PCMPageAssembler,
        PCMPageProducer,
    )

    producer = PCMPageProducer(_synthetic_transport_pcm())
    assembler = PCMPageAssembler(producer.manifest)
    first = producer.page()
    changes = {
        "misaligned": {"data": first.data[:-1]},
        "short": {"data": first.data[:-8]},
        "oversized": {"data": first.data + b"\0" * 8},
        "offset": {"offset": 8},
        "index": {"index": 1},
        "manifest": {"manifest_id": "0" * 64},
        "cursor": {"cursor": "0" * 64},
        "next_cursor": {"next_cursor": "0" * 64},
        "digest": {"sha256": "0" * 64},
        "payload": {"data": b"\0" * len(first.data)},
        "mutable": {"data": bytearray(first.data)},
    }
    with pytest.raises(PageError):
        assembler.accept(replace(first, **changes[fault]))
    assembler.accept(first)
    with pytest.raises(PageError, match="incomplete"):
        assembler.finish()


def test_pcm_pages_reject_duplicate_skipped_reordered_and_final_digest() -> None:
    import hashlib
    from dataclasses import replace

    from scarecrow.voice_clip_transport import (
        PageError,
        PCMPageAssembler,
        PCMPageProducer,
    )

    pcm = _synthetic_transport_pcm()
    producer = PCMPageProducer(pcm)
    first, second, last = (producer.page(offset) for offset in (0, 65536, 131072))
    assembler = PCMPageAssembler(producer.manifest)
    for page in (second, last):
        with pytest.raises(PageError, match="out-of-order"):
            assembler.accept(page)
    assembler.accept(first)
    for page in (first, last):
        with pytest.raises(PageError, match="out-of-order"):
            assembler.accept(page)
    assembler.accept(second)
    corrupt = b"\0" * len(last.data)
    with pytest.raises(PageError, match="whole-buffer digest"):
        assembler.accept(
            replace(last, data=corrupt, sha256=hashlib.sha256(corrupt).hexdigest())
        )
    assembler.accept(last)
    assert assembler.finish() == pcm
    with pytest.raises(PageError, match="duplicate"):
        assembler.accept(last)


def test_pcm_manifest_binds_all_metadata_and_partition_settings() -> None:
    from dataclasses import replace

    from scarecrow.voice_clip_transport import PageError, PageManifest, PCMPageProducer

    pcm = _synthetic_transport_pcm()
    manifest = PageManifest(pcm.metadata)
    variants = [
        replace(manifest, pcm=replace(pcm.metadata, source_start_frame=18)),
        replace(manifest, pcm=replace(pcm.metadata, sample_rate=24000)),
        replace(manifest, pcm=replace(pcm.metadata, channels=1, frame_count=40000)),
        replace(manifest, pcm=replace(pcm.metadata, sha256="0" * 64)),
        replace(
            manifest, pcm=replace(pcm.metadata, frame_count=10000, total_bytes=80000)
        ),
        replace(manifest, page_bytes=32768),
    ]
    assert len({manifest.identity, *(v.identity for v in variants)}) == 7
    assert all(v.cursor(0) != manifest.cursor(0) for v in variants)
    for size in (0, 7, 65537, 65544):
        with pytest.raises(ValueError):
            PageManifest(pcm.metadata, page_bytes=size)
    producer = PCMPageProducer(pcm)
    for offset in (-1, True, 1.5, 8, len(pcm.data) + 8, len(pcm.data)):
        with pytest.raises(ValueError):
            producer.page(offset)
    with pytest.raises(PageError, match="cursor"):
        producer.page(cursor=variants[0].cursor(0))
    with pytest.raises(PageError, match="spec"):
        replace(manifest, spec="future")


@pytest.mark.parametrize(
    "start,count",
    [
        (-1, 1),
        (True, 1),
        (0.5, 1),
        (0, False),
        (0, 0),
        (0, -1),
        (0, 1.5),
        (20499, 2),
        (20501, 1),
        (0, 480001),
    ],
)
def test_source_span_rejects_invalid_bounds_before_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start, count
) -> None:
    import soundfile as sf

    from scarecrow.voice_excerpt_audio import PCMError, decode_source_span

    path = tmp_path / "synthetic-bounds-fixture.flac"
    _write_synthetic_tone_flac(path, 16000, 1)

    def forbidden_read(*args, **kwargs):
        pytest.fail("invalid span must not decode samples")

    monkeypatch.setattr(sf.SoundFile, "read", forbidden_read)
    with pytest.raises(PCMError):
        decode_source_span(path, start_frame=start, frame_count=count)


@pytest.mark.parametrize("rate,channels", [(8000, 1), (22050, 2), (48000, 3)])
def test_source_span_rejects_unsupported_source_before_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rate: int, channels: int
) -> None:
    import numpy as np
    import soundfile as sf

    from scarecrow.voice_excerpt_audio import PCMError, decode_source_span

    path = tmp_path / "synthetic-unsupported-fixture.flac"
    sf.write(
        path,
        np.zeros((10, channels), dtype=np.int16),
        rate,
        format="FLAC",
        subtype="PCM_16",
    )

    def forbidden_read(*args, **kwargs):
        pytest.fail("unsupported source must not decode samples")

    monkeypatch.setattr(sf.SoundFile, "read", forbidden_read)
    with pytest.raises(PCMError):
        decode_source_span(path, start_frame=0, frame_count=10)


def test_pcm_v1_metadata_and_buffer_are_strictly_validated() -> None:
    from dataclasses import replace

    from scarecrow.voice_excerpt_audio import CanonicalPCM, PCMError

    pcm = _synthetic_transport_pcm()
    for changes in (
        {"sample_rate": 22050},
        {"channels": 3},
        {"channels": True},
        {"frame_count": 480001, "total_bytes": 480001 * 8},
        {"frame_count": 0},
        {"frame_count": 1.5},
        {"source_start_frame": -1},
        {"total_bytes": pcm.metadata.total_bytes - 1},
        {"format": "s16le"},
        {"spec": "resampling.v2"},
        {"sha256": "G" * 64},
        {"sha256": "0" * 63},
    ):
        with pytest.raises(PCMError):
            replace(pcm.metadata, **changes)
    for data in (pcm.data[:-8], b"\0" * len(pcm.data), bytearray(pcm.data)):
        with pytest.raises(PCMError):
            CanonicalPCM(pcm.metadata, data)
    # Exactly 30 seconds is permitted; one source frame longer is rejected above.
    exact_limit = replace(pcm.metadata, frame_count=480000, total_bytes=480000 * 8)
    assert exact_limit.frame_count == 30 * exact_limit.sample_rate


@pytest.mark.parametrize("fault", ["short", "nonfinite"])
def test_source_decode_rejects_short_or_nonfinite_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    import numpy as np
    import soundfile as sf

    from scarecrow.voice_excerpt_audio import PCMError, decode_source_span

    path = tmp_path / "synthetic-invalid-decode-fixture.flac"
    _write_synthetic_tone_flac(path, 16000, 1, frames=20)
    reads = []

    def invalid_read(source, *, frames, dtype, always_2d):
        reads.append((source.tell(), frames, dtype, always_2d))
        if fault == "short":
            return np.zeros((frames - 1, 1), dtype=np.float32)
        return np.full((frames, 1), np.nan, dtype=np.float32)

    monkeypatch.setattr(sf.SoundFile, "read", invalid_read)
    with pytest.raises(PCMError, match=r"short|non-finite"):
        decode_source_span(path, start_frame=3, frame_count=10)
    assert reads == [(3, 10, "float32", True)]


def test_domain_page_encoding_enforces_raw_and_strict_frame_bounds() -> None:
    from dataclasses import replace

    from scarecrow.voice_clip_transport import (
        MAX_FRAME_BYTES,
        MAX_PAGE_BYTES,
        PageError,
        PCMPageProducer,
    )

    page = PCMPageProducer(_synthetic_transport_pcm()).page()
    for data in (b"", b"\0" * (MAX_PAGE_BYTES + 1), bytearray(page.data)):
        with pytest.raises(PageError, match="raw page"):
            replace(page, data=data).encode()
    encoded_size = len(page.encode())
    # Construct an encoding exactly at the limit; strict inequality rejects it.
    huge_identity = page.manifest_id + "x" * (MAX_FRAME_BYTES - encoded_size)
    with pytest.raises(PageError, match="strictly below"):
        replace(page, manifest_id=huge_identity).encode()


def test_voice_clip_frames_enforce_strict_limit_and_correlated_socket_cancel(tmp_path):
    """Synthetic blocked decoder leaves the socket reader responsive to Cancel."""
    from scarecrow.runtime_protocol import CommandName
    from tests.test_voice_clip_transport import fixture_runtime

    for command in CommandName.VOICE_CLIP_OPEN, CommandName.VOICE_CLIP_PAGE:
        message = {"command": command.value, "payload": {"data": ""}}
        padding = 262144 - len(encode_frame(message))
        message["payload"]["data"] = "x" * padding
        with pytest.raises(BridgeProtocolError, match="exceeds"):
            encode_frame(message)
        import json

        raw = (
            json.dumps(message, sort_keys=True, separators=(",", ":")).encode() + b"\n"
        )
        assert len(raw) == 262144
        with pytest.raises(BridgeProtocolError, match="strictly below"):
            decode_frame(raw)

    entered, release = threading.Event(), threading.Event()

    def block(span):
        entered.set()
        assert release.wait(2)
        return span

    runtime, payload, _, _ = fixture_runtime(tmp_path, provider_hook=block)
    server = NativeBridgeServer(tmp_path / "unused.sock", runtime=runtime)
    client, connection = socket.socketpair()
    client.settimeout(1)
    worker = threading.Thread(target=server.serve_connection, args=(connection,))
    worker.start()
    try:
        client.sendall(encode_frame({"type": "hello", "versions": [BRIDGE_VERSION]}))
        hello = recv_frame(client)
        assert "voice_clip_transport_v1" in hello["capabilities"]
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "type": "command",
                    "command": "voice_clip_open",
                    "request_id": "open",
                    "payload": payload,
                }
            )
        )
        assert entered.wait(1)
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "type": "command",
                    "command": "voice_clip_open",
                    "request_id": "busy",
                    "payload": payload,
                }
            )
        )
        busy = recv_until(client, lambda value: value.get("request_id") == "busy")
        assert busy["error_code"] == "busy"
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "type": "command",
                    "command": "voice_clip_cancel",
                    "request_id": "cancel",
                    "payload": {"clip_request_id": "open"},
                }
            )
        )
        terminal = [recv_frame(client), recv_frame(client)]
        replies = {value["request_id"]: value for value in terminal}
        assert (
            replies["cancel"]["ok"]
            and replies["cancel"]["command"] == "voice_clip_cancel"
        )
        assert not replies["open"]["ok"] and replies["open"]["error_code"] == "stale"
        assert runtime.lifecycle.active is None
        release.set()
        client.sendall(encode_frame({"type": "ping", "request_id": "responsive"}))
        assert (
            recv_until(client, lambda value: value.get("request_id") == "responsive")[
                "type"
            ]
            == "pong"
        )
    finally:
        release.set()
        client.close()
        worker.join(2)
        server.close()
        assert not worker.is_alive()
        assert not runtime._voice_clip_owners


def test_operation_writer_compatibility_preserves_explicit_none_and_old_writer():
    from types import SimpleNamespace

    from scarecrow.native_bridge.connection import ConnectionMixin
    from scarecrow.runtime_protocol import RuntimeResponse, RuntimeState

    class Writer:
        def __init__(self):
            self.messages = []

        def send(self, message, **_kwargs):
            self.messages.append(message)
            return True

    old, current = Writer(), Writer()
    connection = ConnectionMixin()
    connection._shutdown_condition = threading.Condition()
    connection._writer = current
    outcome = SimpleNamespace(
        response=RuntimeResponse(
            "request", True, RuntimeState.IDLE, command="recording_document"
        )
    )
    connection._send_operation_outcome(outcome)
    assert current.messages[0]["request_id"] == "request"
    current.messages.clear()
    connection._send_operation_outcome(outcome, None)
    assert not current.messages
    connection._send_operation_outcome(outcome, old)
    assert old.messages[0]["request_id"] == "request" and not current.messages

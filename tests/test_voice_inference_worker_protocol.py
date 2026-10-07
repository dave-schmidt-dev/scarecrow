"""Raw child protocol: bad input yields a bounded error frame, never a hang."""

import json
import queue
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from scarecrow.voice_inference_protocol import encode
from tests._voice_inference_support import make_pcm, make_pin

ROOT = Path(__file__).parents[1]


@pytest.fixture
def child():
    proc = subprocess.Popen(
        [sys.executable, "-m", "scarecrow.voice_inference_worker"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=ROOT,
    )
    frames: queue.Queue = queue.Queue()
    threading.Thread(
        target=lambda: [frames.put(json.loads(ln)) for ln in proc.stdout], daemon=True
    ).start()

    def send(raw: bytes) -> None:
        proc.stdin.write(raw)
        proc.stdin.flush()

    def recv() -> dict:
        return frames.get(timeout=10)

    yield send, recv
    proc.kill()
    proc.wait(timeout=5)


def load(send, recv):
    send(encode({"type": "load", "job_id": "l", "pin": make_pin().as_dict()}))
    assert recv()["type"] == "loaded"


def test_malformed_and_oversize_frames_get_bad_request(child):
    send, recv = child
    send(b"not json\n")
    assert recv()["code"] == "bad_request"
    send(b"x" * 200_000 + b"\n")
    assert recv()["code"] == "bad_request"
    send(b"[1,2]\n")
    assert recv()["code"] == "bad_request"
    load(send, recv)  # still serving afterwards


def test_unknown_op_and_infer_before_load_are_bounded_errors(child):
    send, recv = child
    send(encode({"type": "frobnicate", "job_id": "x"}))
    assert recv()["code"] == "bad_request"
    pcm = make_pcm()
    path = ROOT / ".logs" / "unused"  # never read: not loaded yet
    send(
        encode(
            {
                "type": "infer",
                "job_id": "j0",
                "pcm_path": str(path),
                "pcm_sha256": pcm.metadata.sha256,
                "sample_rate": 16000,
                "channels": 1,
            }
        )
    )
    assert recv()["code"] == "bad_request"


def test_pcm_digest_mismatch_is_rejected(child, tmp_path):
    send, recv = child
    load(send, recv)
    pcm = make_pcm()
    path = tmp_path / "pcm.bin"
    path.write_bytes(pcm.data[:-4] + b"\x00\x00\x00\x00")  # tampered
    send(
        encode(
            {
                "type": "infer",
                "job_id": "j1",
                "pcm_path": str(path),
                "pcm_sha256": pcm.metadata.sha256,
                "sample_rate": 16000,
                "channels": 1,
            }
        )
    )
    frame = recv()
    assert frame == {"type": "error", "code": "digest_mismatch", "job_id": "j1"}

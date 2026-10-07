"""Declared live-job IPC: only local declared jobs; callbacks and env are guarded."""

import os
import subprocess
import sys
import threading

import pytest

from scarecrow.live_diarization_ipc import (
    REJECT_CALLBACK,
    REJECT_ENVIRONMENT,
    REJECT_UNDECLARED,
    IPCError,
    LiveJob,
    capture_callback,
    in_capture_callback,
    validate_frame,
    validate_job,
)
from scarecrow.live_diarization_supervisor import LiveDiarizationScheduler
from scarecrow.voice_inference_protocol import JOB_EXCERPT, JOB_LIVE
from tests._voice_inference_support import make_pcm


def job(**over):
    base = dict(
        run_id="run-1",
        turn_id="t0",
        source="mic",
        config_digest="c" * 8,
        pcm=make_pcm(),
    )
    return LiveJob(**{**base, **over})


def test_job_validation_accepts_declared_and_rejects_everything_else():
    validate_job(job())
    for bad in (
        dict(kind=JOB_EXCERPT),
        dict(kind="shell"),
        dict(source="net"),
        dict(run_id=""),
        dict(turn_id="x" * 300),
        dict(human_revision=-1),
    ):
        with pytest.raises(IPCError):
            validate_job(job(**bad))


def test_frame_validation_declares_shapes_local_paths_and_kinds(tmp_path):
    sha = "a" * 64
    ok = {
        "type": "infer",
        "job_id": "job-1",
        "job_kind": JOB_LIVE,
        "pcm_path": str(tmp_path / "job-1-1.pcm"),
        "pcm_sha256": sha,
        "sample_rate": 16000,
        "channels": 1,
    }
    validate_frame(ok, tmp_path)
    validate_frame({"type": "cancel", "job_id": "job-1"})
    for bad in (
        {**ok, "job_kind": "other"},
        {**ok, "pcm_path": "https://example.com/a.pcm"},
        {**ok, "pcm_path": "relative.pcm"},
        {**ok, "pcm_sha256": "nope"},
        {**ok, "extra": 1},
        {"type": "exec", "cmd": "x"},
    ):
        with pytest.raises(IPCError):
            validate_frame(bad, tmp_path)
    with pytest.raises(IPCError):
        validate_frame(ok, tmp_path / "elsewhere")


def test_callback_marker_is_thread_local_and_nested():
    assert not in_capture_callback()
    with capture_callback(), capture_callback():
        assert in_capture_callback()
        seen = []
        t = threading.Thread(target=lambda: seen.append(in_capture_callback()))
        t.start()
        t.join()
        assert seen == [False]
    assert not in_capture_callback()


def test_callback_thread_inference_and_environment_change_are_rejected():
    before = dict(os.environ)
    sched = LiveDiarizationScheduler(lambda: pytest.fail("loaded"), lambda r: None)
    try:
        with capture_callback():
            decision = sched.run_blocking(job(), 1.0)
            assert (decision.accepted, decision.reason) == (False, REJECT_CALLBACK)
            assert sched.wait_idle(0.1) is False
        env = sched.change_environment({"HF_HUB_OFFLINE": "0", "HTTP_PROXY": "x"})
        assert (env.accepted, env.reason) == (False, REJECT_ENVIRONMENT)
        assert sched.offer(job(kind="shell")).reason == REJECT_UNDECLARED
        assert sched.status()["offered"] == 0
    finally:
        sched.stop()
    assert dict(os.environ) == before


def test_importing_serving_modules_does_not_pull_the_child_adapter_code():
    code = (
        "import sys; import scarecrow.live_diarization_ipc, "
        "scarecrow.live_diarization_supervisor; "
        "bad=[m for m in ('scarecrow.live_diarization_worker',"
        "'scarecrow.voice_inference_worker','mlx','torch') if m in sys.modules]; "
        "print(','.join(bad))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == ""

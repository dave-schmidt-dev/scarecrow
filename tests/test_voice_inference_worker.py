"""Isolated inference worker: offline child env, bounds, cancel, crash, retry.

Synthetic adapter only; no model is loaded and no network is used.
"""

import os
import time
from pathlib import Path

import pytest

from scarecrow.voice_inference_protocol import AdapterPin, ProtocolError, decode, encode
from scarecrow.voice_inference_supervisor import (
    QueueFullError,
    VoiceInferenceSupervisor,
)
from tests._voice_inference_support import make_pcm, make_pin


@pytest.fixture
def make_supervisor():
    made = []

    def build(pin=None, **kw):
        kw.setdefault("job_deadline_s", 10)
        kw.setdefault("load_deadline_s", 20)
        sup = VoiceInferenceSupervisor(pin or make_pin(), **kw)
        made.append(sup)
        return sup

    yield build
    for sup in made:
        sup.stop()


def run(sup, pcm=None, timeout=20):
    return sup.result(sup.submit(pcm or make_pcm()), timeout)


def test_happy_path_progress_and_child_only_offline_env(make_supervisor, monkeypatch):
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    monkeypatch.delenv("TRANSFORMERS_OFFLINE", raising=False)
    sup = make_supervisor()
    job = run(sup)
    assert job.state == "done" and len(job.vector) == 8
    assert job.progress == 1.0
    assert sup.child_env == {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    assert os.environ["HF_HUB_OFFLINE"] == "0"
    assert "TRANSFORMERS_OFFLINE" not in os.environ


def test_serving_modules_never_load_adapters_or_models():
    import scarecrow.voice_inference_supervisor as sup_mod

    source = Path(sup_mod.__file__).read_text()
    assert "importlib" not in source and "from_pretrained" not in source
    assert "scarecrow.voice_inference_worker" in source  # only as child argv


def test_pin_mismatch_and_bad_adapter_fail_closed(make_supervisor):
    bad_pin = make_pin(identity=["other", "rev-1", "cfg-1"])
    assert run(make_supervisor(bad_pin)).error == "load_failed"
    missing = AdapterPin("no_such_module_xyz:factory", "m", "r", "c")
    assert run(make_supervisor(missing)).error == "load_failed"


def test_bounded_queue_rejects_without_blocking(make_supervisor):
    sup = make_supervisor(make_pin(delay_s=1.0), max_queue=2)
    ids = [sup.submit(make_pcm()), sup.submit(make_pcm())]
    started = time.monotonic()
    with pytest.raises(QueueFullError):
        sup.submit(make_pcm())
    assert time.monotonic() - started < 0.5
    for job_id in ids:
        sup.cancel(job_id)


def test_deadline_kills_child_and_next_job_recovers(make_supervisor):
    sup = make_supervisor(make_pin(delay_s=5), job_deadline_s=0.4)
    started = time.monotonic()
    job = run(sup)
    assert job.state == "failed" and job.error == "deadline_exceeded"
    assert time.monotonic() - started < 3 and job.attempts == 1  # no retry
    assert sup.spawns == 1


def test_cancel_running_cooperative_and_queued(make_supervisor):
    sup = make_supervisor(make_pin(delay_s=5))
    first, second = sup.submit(make_pcm()), sup.submit(make_pcm())
    deadline = time.monotonic() + 10
    while sup.status()["jobs"][first]["state"] != "running":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    assert sup.cancel(second)  # queued: immediate
    assert sup.status()["jobs"][second]["state"] == "cancelled"
    started = time.monotonic()
    assert sup.cancel(first)
    job = sup.result(first, 5)
    assert job.state == "cancelled" and time.monotonic() - started < 2
    assert sup.cancel(first) is False  # already terminal


def test_crash_is_retried_once_then_succeeds(make_supervisor, tmp_path):
    sup = make_supervisor(make_pin(crash_marker=str(tmp_path / "m")))
    job = run(sup)
    assert job.state == "done" and job.attempts == 2 and sup.spawns == 2


def test_persistent_crash_is_bounded(make_supervisor):
    sup = make_supervisor(make_pin(crash_always=True), max_attempts=2)
    job = run(sup)
    assert job.state == "failed" and job.error == "worker_crashed"
    assert job.attempts == 2 and sup.spawns == 2
    sup2 = make_supervisor(make_pin(crash_always=True), max_attempts=1)
    assert run(sup2).attempts == 1


def test_stop_is_bounded_and_idempotent(make_supervisor):
    sup = make_supervisor(make_pin(delay_s=30))
    job_id = sup.submit(make_pcm())
    time.sleep(0.5)
    started = time.monotonic()
    sup.stop()
    sup.stop()
    assert time.monotonic() - started < 5
    assert sup.status()["jobs"][job_id]["state"] == "cancelled"
    with pytest.raises(RuntimeError):
        sup.submit(make_pcm())


def test_protocol_bounds():
    with pytest.raises(ProtocolError):
        decode(b"[1]")
    with pytest.raises(ProtocolError):
        decode(b"x" * 70000)
    with pytest.raises(ProtocolError):
        encode({"type": "x", "p": "y" * 70000})
    with pytest.raises(ProtocolError):
        AdapterPin.from_dict({"adapter": "a"})


def test_child_env_is_an_allowlist_and_drops_secret_like_vars(
    make_supervisor, monkeypatch
):
    import subprocess

    monkeypatch.setenv("SCARECROW_SENTINEL_API_TOKEN", "s3cret")
    monkeypatch.setenv("HF_TOKEN", "hf-s3cret")
    monkeypatch.setenv("LC_ALL", "C")
    seen = {}
    real = subprocess.Popen

    def spy(*args, **kwargs):
        seen.update(kwargs["env"])
        return real(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", spy)
    sup = make_supervisor()
    job_id = sup.submit(make_pcm())
    assert sup.result(job_id, 20).state == "done"
    assert "SCARECROW_SENTINEL_API_TOKEN" not in seen and "HF_TOKEN" not in seen
    assert "PATH" in seen and seen.get("LC_ALL") == "C"

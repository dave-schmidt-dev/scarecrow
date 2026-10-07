"""Live scheduler on the one shared child: queue, deadline, cancel, crash, status.

Synthetic adapter only; no model is loaded, no network, no device.
"""

import os
import time

import pytest

from scarecrow import voice_inference_supervisor as sup_mod
from scarecrow.live_diarization_ipc import LiveJob, validate_frame
from scarecrow.live_diarization_supervisor import LiveDiarizationScheduler
from scarecrow.voice_inference_supervisor import VoiceInferenceSupervisor
from tests._voice_inference_support import make_pcm, make_pin


@pytest.fixture
def rig():
    made = []

    def build(pin=None, sup_kw=None, **sched_kw):
        sup = VoiceInferenceSupervisor(
            pin or make_pin(),
            **{
                "job_deadline_s": 10,
                "load_deadline_s": 20,
                "max_queue": 6,
                **(sup_kw or {}),
            },
        )
        results = []
        sched = LiveDiarizationScheduler(lambda: sup, results.append, **sched_kw)
        made.append((sup, sched))
        return sup, sched, results

    yield build
    for sup, sched in made:
        sched.stop()
        sup.stop()


def job(i=0, **kw):
    return LiveJob("run-1", f"t{i}", "mic", "cfg-1", make_pcm(seed=i + 1), **kw)


def wait(cond, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_live_job_runs_in_the_shared_child_with_exact_status(rig, monkeypatch):
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    sup, sched, results = rig()
    assert sched.offer(job()).accepted
    assert wait(lambda: len(results) == 1)
    r = results[0]
    assert r.status == "done" and len(r.vector) == 8 and not r.recovered
    st = sched.status()
    assert (st["done"], st["backlog"], st["inflight"], st["state"]) == (1, 0, 0, "idle")
    assert st["device"] == "cpu" and st["child_spawns"] == 1
    assert sup.child_env == {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    assert os.environ["HF_HUB_OFFLINE"] == "0"  # parent environment untouched


def test_one_child_serves_excerpt_and_live_jobs_and_frames_are_declared(
    rig, monkeypatch
):
    frames = []
    real = sup_mod.encode
    monkeypatch.setattr(sup_mod, "encode", lambda m: (frames.append(m), real(m))[1])
    sup, sched, results = rig()
    excerpt = sup.submit(make_pcm(seed=9))
    sched.offer(job())
    assert sup.result(excerpt, 20).state == "done"
    assert wait(lambda: len(results) == 1)
    assert sup.spawns == 1
    kinds = {f["job_kind"] for f in frames if f["type"] == "infer"}
    assert kinds == {"excerpt_embed", "live_speaker_embed"}
    for frame in frames:
        validate_frame(frame, sup._tmp)


def test_backlog_is_bounded_and_visible_without_blocking(rig):
    _sup, sched, results = rig(make_pin(delay_s=1.0), max_backlog=2, deadline_s=30)
    start = time.monotonic()
    decisions = [sched.offer(job(i)) for i in range(4)]
    assert time.monotonic() - start < 0.5
    assert [d.accepted for d in decisions] == [True, True, False, False]
    assert decisions[2].reason == "backlog_full"
    st = sched.status()
    assert st["backlog"] + st["inflight"] == 2 and st["dropped"] == 2
    assert st["state"] == "degraded" and st["last_failure"] == "backlog_full"
    assert wait(lambda: len(results) == 2)


def test_deadline_counts_from_offer_and_late_jobs_are_never_sent(rig, monkeypatch):
    sent = []
    real = sup_mod.encode
    monkeypatch.setattr(sup_mod, "encode", lambda m: (sent.append(m), real(m))[1])
    sup, sched, results = rig(make_pin(delay_s=1.0), deadline_s=0.4, max_backlog=4)
    blocker = sup.submit(make_pcm(seed=5))  # excerpt job occupies the child
    assert wait(lambda: any(f["type"] == "infer" for f in sent))
    sched.offer(job(1))
    assert wait(lambda: len(results) == 1, 10)
    assert (
        results[0].status == "unavailable" and results[0].reason == "deadline_exceeded"
    )
    assert not any(f.get("job_kind") == "live_speaker_embed" for f in sent)
    assert sched.status()["expired"] == 1
    assert sup.result(blocker, 20).state == "done"


def test_cancel_queued_and_running_and_terminate_owned(rig):
    _sup, sched, results = rig(make_pin(delay_s=5.0), deadline_s=60, max_backlog=4)
    sched.offer(job(1))
    sched.offer(job(2))
    assert wait(lambda: sched.status()["inflight"] == 1)
    assert sched.cancel("t2") and sched.cancel("t1")
    assert not sched.cancel("nope")
    assert wait(lambda: len(results) == 2, 15)
    assert {r.reason for r in results} == {"cancelled"}
    sched.offer(job(3))
    assert sched.terminate_owned(15)
    st = sched.status()
    assert st["backlog"] == st["inflight"] == 0 and st["state"] == "stopped"
    assert sched.offer(job(4)).reason == "stopped"


def test_crash_is_recovered_by_restart_and_retry_and_shown(rig, tmp_path):
    marker = tmp_path / "crash"
    _sup, sched, results = rig(make_pin(crash_marker=str(marker)))
    sched.offer(job())
    assert wait(lambda: len(results) == 1)
    assert results[0].status == "done" and results[0].recovered
    st = sched.status()
    assert st["recovered"] == 1 and st["child_spawns"] == 2


def test_repeated_crash_yields_unavailable_not_a_stall(rig):
    _sup, sched, results = rig(make_pin(crash_always=True), deadline_s=15)
    sched.offer(job())
    assert wait(lambda: len(results) == 1)
    assert results[0].status == "unavailable" and results[0].reason == "worker_crashed"
    st = sched.status()
    assert st["failed"] == 1 and st["state"] == "degraded"
    assert st["last_failure"] == "worker_crashed"


def test_unconfigured_runtime_is_unavailable_never_a_fallback():
    results = []

    def missing():
        raise RuntimeError("voice inference is not configured")

    sched = LiveDiarizationScheduler(missing, results.append)
    try:
        assert sched.offer(job()).accepted
        assert wait(lambda: len(results) == 1)
        assert results[0].status == "unavailable"
        assert (
            results[0].reason == "inference_unavailable" and results[0].vector is None
        )
    finally:
        sched.stop()


def test_live_window_is_bounded_in_the_child(rig):
    from scarecrow.live_diarization_worker import centre_window

    rate = 16000
    long = make_pcm(frames=rate * 25, rate=rate)
    samples = __import__("numpy").frombuffer(long.data, dtype="<f4")
    assert centre_window(samples, rate, 1).size == 10 * rate
    _sup, sched, results = rig()
    sched.offer(LiveJob("run-1", "tlong", "sys", "cfg-1", long))
    assert wait(lambda: len(results) == 1)
    assert results[0].status == "done"


class _FakeSup:
    """Hermetic supervisor: submit works, ``job`` may raise or stay running."""

    spawns = 0

    def __init__(self, job_error=None):
        self.job_error, self.cancelled = job_error, []

    def submit(self, _pcm, kind):
        return "j1"

    def job(self, _job_id):
        if self.job_error:
            raise self.job_error
        return type("Job", (), {"state": "running", "job_id": "j1"})()

    def cancel(self, job_id):
        self.cancelled.append(job_id)


@pytest.mark.parametrize("mode", ["factory", "job"])
def test_poll_failure_is_unavailable_and_the_scheduler_survives(mode):
    results, calls = [], []
    sup = _FakeSup(RuntimeError("job lookup failed") if mode == "job" else None)

    def factory():
        calls.append(1)
        if mode == "factory" and len(calls) > 1:
            raise RuntimeError("supervisor gone")
        return sup

    sched = LiveDiarizationScheduler(factory, results.append, deadline_s=30)
    try:
        assert sched.offer(job()).accepted
        assert wait(lambda: len(results) == 1)
        assert results[0].status == "unavailable"
        assert results[0].reason == "inference_unavailable"
        assert sched.wait_idle(5) and sched._thread.is_alive()
        if mode == "job":
            assert sup.cancelled == ["j1"]
        assert sched.offer(job(1)).accepted
        assert wait(lambda: len(results) == 2)
        assert sched._thread.is_alive()
    finally:
        sched.stop()

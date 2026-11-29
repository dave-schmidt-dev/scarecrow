"""Status/stop/cancel stay answerable within a deadline while a slow worker runs."""

import os
import threading
import time

from scarecrow.voice_inference_supervisor import VoiceInferenceSupervisor
from tests._voice_inference_support import make_pcm, make_pin

OPERATION_DEADLINE_S = 0.25


def test_managed_preview_keeps_command_reader_available(tmp_path, monkeypatch):
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.runtime_protocol import CommandName, RuntimeCommand

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    entered, release = threading.Event(), threading.Event()

    def wait_for_audio(command):
        entered.set()
        assert release.wait(3)
        return {"can_apply": False}

    monkeypatch.setattr(runtime, "_vi_reference", wait_for_audio)
    try:
        handle = runtime.dispatch_operation(
            RuntimeCommand(
                CommandName.RECORDING_VOICE_REFERENCE,
                "preview",
                {"action": "managed_enrollment_preview"},
            )
        )
        assert entered.wait(1)
        assert not handle.done
        assert _send(runtime, "voice_inference_status", {}).ok
        release.set()
        assert handle.wait(2).response.ok
    finally:
        release.set()
        runtime.shutdown()


def test_status_cancel_and_stop_respond_during_slow_worker(monkeypatch):
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    sup = VoiceInferenceSupervisor(make_pin(delay_s=20), job_deadline_s=30)
    try:
        job_id = sup.submit(make_pcm())
        deadline = time.monotonic() + 15
        while sup.status()["jobs"][job_id]["state"] != "running":
            assert time.monotonic() < deadline
            time.sleep(0.02)
        time.sleep(0.3)  # worker is mid-inference

        latencies, errors = [], []

        def timed(fn):
            started = time.monotonic()
            try:
                fn()
            except Exception as exc:
                errors.append(exc)
            latencies.append(time.monotonic() - started)

        threads = [threading.Thread(target=timed, args=(sup.status,)) for _ in range(8)]
        threads.append(
            threading.Thread(target=timed, args=(lambda: sup.submit(make_pcm()),))
        )
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=2)
        assert not errors and len(latencies) == len(threads)
        assert max(latencies) < OPERATION_DEADLINE_S

        started = time.monotonic()
        assert sup.cancel(job_id)
        assert time.monotonic() - started < OPERATION_DEADLINE_S
        assert sup.result(job_id, 5).state == "cancelled"

        # A fresh slow job; stop() answers within its bound.
        sup.submit(make_pcm())
        time.sleep(0.3)
        started = time.monotonic()
        sup.stop()
        assert time.monotonic() - started < 4
    finally:
        sup.stop()
    assert os.environ["HF_HUB_OFFLINE"] == "0"


# -- through the runtime ----------------------------------------------------
def _runtime(tmp_path, **kw):
    import hashlib
    import json

    import numpy as np
    import soundfile as sf

    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.native_runtime.voices import SyntheticSourceSpan

    session = tmp_path / "fixture"
    session.mkdir()
    (session / "transcript.jsonl").write_text(
        json.dumps({"type": "transcript", "text": "synthetic"}) + "\n"
    )
    path = tmp_path / "synthetic.flac"
    tone = np.linspace(-0.1, 0.1, 176000, dtype=np.float32)
    sf.write(path, tone, 16000, format="FLAC")
    span = SyntheticSourceSpan(
        path, hashlib.sha256(path.read_bytes()).hexdigest(), 17, 160000
    )
    runtime = RuntimeCoordinator(
        recordings_root=tmp_path, voice_clip_test_provider=lambda *_: span, **kw
    )
    doc = runtime.document_store.load_document(session.name)
    snap = runtime.document_store.snapshot_for_job(session.name, doc.revision)
    payload = {
        "recording_id": session.name,
        "entry_id": doc.entries[0].entry_id,
        "expected_revision": doc.revision,
        "expected_source_sha256": doc.source_sha256,
        "snapshot_digest": snap.projection_digest,
    }
    return runtime, payload


def _send(runtime, name, payload, request="r"):
    from scarecrow.runtime_protocol import CommandName, RuntimeCommand

    return (
        runtime.dispatch_operation(RuntimeCommand(CommandName(name), request, payload))
        .wait(10)
        .response
    )


def test_runtime_status_stop_respond_while_slow_worker_runs(tmp_path, monkeypatch):
    from scarecrow.native_runtime.voice_inference import (
        STATUS_DEADLINE_S,
        STOP_DEADLINE_S,
    )

    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    runtime, payload = _runtime(
        tmp_path,
        voice_inference_pin=make_pin(delay_s=30),
        voice_inference_kwargs={"job_deadline_s": 60},
    )
    try:
        idle = _send(runtime, "voice_inference_status", {})
        assert idle.ok and idle.payload["started"] is False  # lazy: no child yet
        sub = _send(runtime, "voice_inference_submit", payload)
        assert sub.ok, sub.error
        job_id = sub.payload["job_id"]
        deadline = time.monotonic() + 15
        while True:
            jobs = _send(runtime, "voice_inference_status", {}).payload["jobs"]
            if jobs[job_id]["state"] == "running":
                break
            assert time.monotonic() < deadline
            time.sleep(0.02)
        time.sleep(0.3)
        started = time.monotonic()
        status = _send(runtime, "voice_inference_status", {})
        assert status.ok and time.monotonic() - started < STATUS_DEADLINE_S
        started = time.monotonic()
        cancel = _send(runtime, "voice_inference_cancel", {"job_id": job_id})
        assert cancel.ok and cancel.payload["cancelled"]
        assert time.monotonic() - started < STATUS_DEADLINE_S
        sub2 = _send(runtime, "voice_inference_submit", payload)
        assert sub2.ok
        time.sleep(0.3)
        started = time.monotonic()
        stop = _send(runtime, "voice_inference_stop", {})
        assert stop.ok and time.monotonic() - started < STOP_DEADLINE_S
        after = _send(runtime, "voice_inference_status", {})
        assert after.payload["started"] is False
        assert os.environ["HF_HUB_OFFLINE"] == "0"
    finally:
        runtime.shutdown()


def test_unconfigured_and_missing_artifact_report_unavailable(tmp_path):
    runtime, payload = _runtime(tmp_path)  # no pin
    try:
        sub = _send(runtime, "voice_inference_submit", payload)
        assert not sub.ok and sub.error_code.value == "unavailable"
        # Remember ON + confirm with no completed artifact: names persist.
        conf = _send(
            runtime,
            "recording_voice_reference",
            {
                "action": "confirm",
                "label": "S1",
                "name": "Ada",
                "remember_on": True,
                "confirmed": True,
                "job_id": "job-404",
            },
        )
        assert conf.ok
        assert (conf.payload["status"], conf.payload["reason"]) == (
            "unavailable",
            "missing_artifact",
        )
        assert conf.payload["name_persisted"] and not conf.payload["reference_created"]
        read = _send(runtime, "recording_voice_reference", {"action": "read"})
        assert (
            read.payload["names"] == {"S1": "Ada"} and read.payload["references"] == {}
        )
        bad = _send(runtime, "recording_voice_reference", {"action": "nope"})
        assert not bad.ok
    finally:
        runtime.shutdown()


def test_confirm_creates_one_pending_reference_with_exact_provenance(tmp_path):
    runtime, payload = _runtime(
        tmp_path, voice_inference_pin=make_pin(), voice_inference_kwargs={}
    )
    try:
        job_id = _send(runtime, "voice_inference_submit", payload).payload["job_id"]
        deadline = time.monotonic() + 20
        while (
            _send(runtime, "voice_inference_status", {}).payload["jobs"][job_id][
                "state"
            ]
            != "done"
        ):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        body = {
            "action": "confirm",
            "label": "S1",
            "name": "Ada",
            "remember_on": True,
            "confirmed": True,
            "job_id": job_id,
        }
        for _ in range(2):  # retry stays a single pending reference
            res = _send(runtime, "recording_voice_reference", body)
            assert res.ok and res.payload["status"] == "pending"
        refs = _send(runtime, "recording_voice_reference", {"action": "read"}).payload
        assert list(refs["references"]) == ["S1"]
        assert refs["references"]["S1"]["state"] == "pending"
        assert refs["references"]["S1"]["provenance"]["extraction_kind"] == "excerpt"
    finally:
        runtime.shutdown()

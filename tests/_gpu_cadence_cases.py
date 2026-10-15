"""GPU receipt and cadence execution cases collected by the registered replay module."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks._pipeline_qualification.manifest import EvidenceError
from benchmarks._pipeline_qualification.resources import ResourceSampler

ROOT = Path(__file__).resolve().parents[1]


def gpu_fixture(metric="energy_joules_per_work"):
    from benchmarks.gpu_efficiency import dry_plan
    from benchmarks.live_summary_cadence import cadence_receipt

    plan = dry_plan("a" * 64, "b" * 64, metric)
    trials = []
    for role in plan["trial_order"]:
        cadence = cadence_receipt(
            workload=plan["workload"],
            completed_work=10,
            summary_coverage_hash=plan["workload"]["summary_coverage_hash"],
            stt_lags=[1, 2, 3],
            summary_ages=[2, 3, 4],
            lost_work=0,
        )
        value = 100 if role == "baseline" else 90
        trials.append(
            {
                **cadence,
                "model_hash": plan["model_hash"],
                "config_hash": plan["config_hash"],
                "role": role,
                "warmup_seconds": 30,
                "duration_seconds": 60,
                "execution_status": "COMPLETE",
                "owned_processes": [
                    {
                        "pid": 123,
                        "scope": "owned_pid",
                        "rss_bytes": None,
                        "cpu_seconds": 2,
                    }
                ],
                "device_samples": [
                    {
                        "elapsed_seconds": t,
                        "scope": "system_wide_device",
                        "power_mw": value,
                        "occupancy_percent": value / 2,
                    }
                    for t in (0, 30, 60)
                ],
            }
        )
    return {"schema_version": 1, "frozen_plan": plan, "trials": trials}


@pytest.mark.parametrize(
    "metric", ["energy_joules_per_work", "occupancy_percent_seconds_per_work"]
)
def test_gpu_equal_work_alternating_pairs_and_systemwide_units(metric):
    from benchmarks.gpu_efficiency import compare

    result = compare(gpu_fixture(metric))
    assert result["decision"] == "candidate"
    assert result["paired_passes"] == [True] * 3
    cost = result["costs"][0]
    assert cost["scope"] == "system_wide_device" and cost["unit"] == metric
    assert cost["value"] == pytest.approx(0.6 if metric.startswith("energy") else 300)
    assert cost["median"] == cost["p95"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("workload_hash", "c" * 64),
        ("model_hash", "c" * 64),
        ("config_hash", "c" * 64),
        ("summary_coverage_hash", "c" * 64),
        ("completed_work", 9),
        ("execution_status", "INCOMPLETE"),
        ("warmup_seconds", 29),
        ("role", "candidate"),
    ],
)
def test_gpu_rejects_drift_partial_work_and_unwarmed_runs(field, value):
    from benchmarks.gpu_efficiency import compare

    receipt = gpu_fixture()
    receipt["trials"][0][field] = value
    with pytest.raises(EvidenceError):
        compare(receipt)


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "null",
        "zero",
        "gap",
        "loss",
        "lag",
        "age",
        "one_pair",
        "five_percent",
    ],
)
def test_gpu_no_gain_or_unavailable_retains_defaults(change):
    from benchmarks.gpu_efficiency import compare

    receipt = gpu_fixture()
    candidate = receipt["trials"][1]
    if change == "missing":
        candidate["device_samples"] = []
    elif change in {"null", "zero", "five_percent"}:
        for row in candidate["device_samples"]:
            row["power_mw"] = {"null": None, "zero": 0, "five_percent": 95}[change]
        if change == "zero":  # unavailable baseline cannot be disguised as zero cost
            for row in receipt["trials"][0]["device_samples"]:
                row["power_mw"] = 0
    elif change == "gap":
        candidate["device_samples"].pop()
    elif change == "loss":
        candidate["lost_work"] = 1
    elif change in {"lag", "age"}:
        key = "stt_lag_p95_seconds" if change == "lag" else "summary_age_p95_seconds"
        candidate[key] *= 1.051
    else:
        for row in receipt["trials"][4]["device_samples"]:
            row["power_mw"] = 90  # pair three has no gain
    result = compare(receipt)
    assert result["decision"] == "retain_baseline"
    if change in {"missing", "null", "gap"}:
        assert result["costs"][1]["value"] is None
        assert not result["costs"][1]["available"]


def test_gpu_parser_fake_plist_process_scope_and_content_allowlist():
    import plistlib

    from benchmarks._pipeline_qualification.resources import parse_device_plist
    from benchmarks.gpu_efficiency import compare

    row = parse_device_plist(plistlib.dumps({"gpu": {"gpu_power": 42}}), 0)
    assert row["power_mw"] == 42 and row["occupancy_percent"] is None
    assert row["scope"] == "system_wide_device"
    sampler = ResourceSampler(rss_probe=lambda _pid: None, cpu_probe=lambda _pid: 3)
    sampler.sample(force=True)
    assert sampler.observations[0]["parent"]["cpu"] == {
        "value": 3,
        "unit": "seconds",
        "available": True,
    }
    for target, field in [("process", "gpu_percent"), ("trial", "text")]:
        receipt = gpu_fixture()
        record = receipt["trials"][0]
        if target == "process":
            record = record["owned_processes"][0]
        record[field] = 1
        with pytest.raises(EvidenceError):
            compare(receipt)


def test_gpu_dry_run_no_inference_network_device_or_recording(tmp_path):
    probe = """
import sys, socket, subprocess
sys.dont_write_bytecode = True
def refuse(*args, **kwargs):
    raise AssertionError('device/network action')
socket.socket = refuse
subprocess.Popen = refuse
from benchmarks.gpu_efficiency import dry_plan
p = dry_plan('a'*64, 'b'*64, 'energy_joules_per_work')
assert p['execution_status'] == 'NOT_STARTED'
assert len(p['trial_order']) == 6
assert p['warmup_seconds'] == 30
blocked = {'numpy','mlx','torch','llama_cpp','speech_stack'}
assert not any(n.split('.')[0] in blocked for n in sys.modules)
"""
    run = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    run = subprocess.run(
        [sys.executable, str(ROOT / "benchmarks/live_summary_cadence.py"), "--dry-run"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["generator"] == "tone-v1"
    monitor = subprocess.run(
        ["bash", str(ROOT / "benchmarks/gpu_monitor.sh")],
        env={"SCARECROW_GPU_COLLECTION_AUTHORIZED": "0"},
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert monitor.returncode == 2 and "authorization" in monitor.stderr


def test_gpu_cli_accepts_bounded_finished_content_free_receipt(tmp_path):
    path = tmp_path / "gpu-receipt.json"
    path.write_text(json.dumps(gpu_fixture()))
    script = ROOT / "benchmarks/gpu_efficiency.py"
    run = subprocess.run(
        [sys.executable, str(script), "compare", str(path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["paired_passes"] == [True] * 3
    path.write_text(" " * (1024 * 1024 + 1))
    run = subprocess.run(
        [sys.executable, str(script), "compare", str(path)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert run.returncode == 2


@pytest.mark.parametrize(
    "change", ["too_few", "device_pid", "negative", "unknown", "plan"]
)
def test_gpu_receipt_schema_scope_and_pair_count_fail_closed(change):
    from benchmarks.gpu_efficiency import compare

    receipt = gpu_fixture()
    if change == "too_few":
        receipt["trials"] = receipt["trials"][:4]
    elif change == "plan":
        receipt["frozen_plan"]["warmup_seconds"] = 0
    else:
        row = receipt["trials"][0]["device_samples"][0]
        if change == "device_pid":
            row["scope"] = "owned_pid"
        elif change == "negative":
            row["power_mw"] = -1
        else:
            row["text"] = "rejected"
    with pytest.raises(EvidenceError):
        compare(receipt)


@pytest.mark.parametrize("mode", ["published", "empty", "failed", "unpublished", "gap"])
def test_replay_publication_receipts(tmp_path, monkeypatch, mode):
    from types import SimpleNamespace as Ns

    import benchmarks.live_summary_cadence as cadence
    import scarecrow.live_summary as summary
    from benchmarks.gpu_efficiency import dry_plan, trial_from_replay

    def noop(*args, **kwargs):
        pass

    class Scheduler:
        def __init__(self, **_kwargs):
            self.revision = 0
            self._included_entries = set()
            self._session_dir = tmp_path / "fixture"

        begin = noop

        def _publish_locked(self, sections, stored, status, *, content=True):
            self.revision += 1
            document = dict(revision=self.revision, sections=sections, status=status)
            document["summary_gaps"] = [1] if mode == "gap" else []
            (self._session_dir / "live_summary.json").write_text(json.dumps(document))

        def end(self):
            rows = (self._session_dir / "transcript.jsonl").read_text().splitlines()[1:]
            assert all(
                json.loads(row)["benchmark_input"] == "synthetic" for row in rows
            )
            self._included_entries = {f"line_{i}" for i in range(1, len(rows) + 1)}
            if mode != "unpublished":
                self._publish_locked({"summary": "fixture"}, {}, "ok")

    def transcribe(*args, **kwargs):
        if mode == "failed" and args[1] == 6:
            raise RuntimeError("fixture STT failure")
        return ""  # injected transcript is never counted as recognized speech

    monkeypatch.setattr(summary, "LiveSummaryScheduler", Scheduler)
    stt = Ns(preload_batch_model=noop, transcribe_batch=transcribe, shutdown=noop)
    detector = Ns(begin=noop, end=noop)
    stt_module = Ns(Transcriber=lambda **kwargs: stt)
    detection_module = Ns(LiveSpeakerDetector=lambda **kwargs: detector)
    monkeypatch.setitem(sys.modules, "scarecrow.transcriber", stt_module)
    monkeypatch.setitem(
        sys.modules, "scarecrow.live_speaker_detection", detection_module
    )
    monkeypatch.setattr(cadence, "app_recording", lambda: False)
    args = Ns(chunk=6, speed=1e9, synthetic=mode != "empty", summary_timeout=0)
    pcm = [0] * (10 * 6 * cadence.SAMPLE_RATE)
    result = cadence.replay("fixture", Path("unused.gguf"), pcm, args, tmp_path)
    assert result["stt_recognized_chunks"] == 0
    assert result["stt_completed_chunks"] == (9 if mode == "failed" else 10)
    plan = dry_plan("a" * 64, "b" * 64, "energy_joules_per_work")
    kwargs = dict(role="baseline", warmup_seconds=30, duration_seconds=60)
    kwargs.update(device_samples=[], owned_processes=[])
    if mode == "published":
        trial = trial_from_replay(plan, result, **kwargs)
        assert trial["completed_work"] == result["published_coverage_count"] == 10
        assert trial["stt_lag_p95_seconds"] is not None
    else:
        assert result["cadence_receipt"] is None
        with pytest.raises(EvidenceError, match="unqualified"):
            trial_from_replay(plan, result, **kwargs)


def retained_execution(tmp_path, monkeypatch, mode="complete"):
    """Run the sole replay with synchronous jobs and observed fake-clock endpoints."""
    import threading
    from types import SimpleNamespace

    import benchmarks.live_summary_cadence as cadence
    import scarecrow.live_summary as production
    from benchmarks._pipeline_qualification.resources import MeasurementWindow
    from benchmarks._pipeline_qualification.runtime_adapter import FakeClock

    clock, events, schedulers = FakeClock(), [], []
    calls = {"stt": 0, "preload": 0, "spawn": 0}
    model = tmp_path / "selected.gguf"
    identity = dict(
        model_hash="a" * 64,
        config_hash="b" * 64,
        stt_model_hash="c" * 64,
        stt_backend_hash="d" * 64,
        stt_worker_identity="e" * 64,
    )

    class Child:
        pid, live = 1234567, True

        def wait_ready(self, *, clock):
            assert calls["preload"] >= 1
            if mode == "not_ready":
                raise TimeoutError("fixture readiness unavailable")
            events.append(("loaded", clock()))

        def alive(self):
            return self.live

        def close(self):
            events.append(("close", clock.monotonic()))
            self.live = False

    child = Child()

    class Scheduler:
        def __init__(self, **kwargs):
            self._lock = threading.RLock()
            self._thread = self._worker = self._child = None
            self._stop_event = threading.Event()
            self._session_dir = None
            self.revision = 0
            self._included_entries = set()
            schedulers.append(self)

        def begin(self, directory):
            self.end()
            self._session_dir = directory
            self._included_entries = set()
            self._stop_event = threading.Event()

        def end(self):
            if self._child is not None:
                self._child.close()
                self._child = None

        def _publish_locked(self, sections, stored, status, *, content=True):
            self.revision += 1
            payload = dict(revision=self.revision, sections=sections, status=status)
            (self._session_dir / "live_summary.json").write_text(json.dumps(payload))

        def pump(self):
            if self._session_dir is None or mode == "unpublished":
                return
            rows = (self._session_dir / "transcript.jsonl").read_text().splitlines()[1:]
            if rows:
                self._included_entries = {f"line_{i}" for i in range(1, len(rows) + 1)}
                self._publish_locked({"summary": "fake publication"}, {}, "ok")

    class Executor:
        def __init__(self, **_kwargs):
            pass

        def submit(self, fn, *args):
            fn(*args)

        def shutdown(self, **_kwargs):
            pass

    def sleep(seconds):
        clock.advance(seconds)
        for scheduler in schedulers:
            scheduler.pump()

    def noop(*_args, **_kwargs):
        pass

    def preload():
        calls["preload"] += 1

    def transcribe(*args, **kwargs):
        calls["stt"] += 1
        return ""

    def spawn(*args):
        calls["spawn"] += 1
        child.live = True
        return child

    def probe_identity():
        if mode == "missing_identity":
            return None
        if mode == "identity_drift" and window.t0 is not None:
            return {**identity, "stt_worker_identity": "f" * 64}
        return dict(identity)

    def device():
        if mode == "missing_sample":
            return None
        clock.advance(0.001)
        now = clock.monotonic()
        events.append(("sample", now))
        return dict(
            monotonic_seconds=now - 1 if mode == "stale_timestamp" else now,
            scope="system_wide_device",
            power_mw=100,
            occupancy_percent=50,
        )

    def boundary(event, data):
        events.append((event, data["monotonic_seconds"]))
        if event == "t0" and mode == "pid_drift":
            child.pid += 1
        if event == "t0" and mode == "dead_child":
            child.live = False

    sampler = ResourceSampler(
        clock=clock.monotonic,
        rss_probe=lambda _pid: 123,
        cpu_probe=lambda _pid: clock.monotonic(),
    )
    window = MeasurementWindow(
        model_path=model,
        expected_identity=identity,
        identity_probe=probe_identity,
        device_probe=device,
        sampler=sampler,
        clock=clock.monotonic,
        sleep=sleep,
        on_boundary=boundary,
    )
    monkeypatch.setattr(production, "LiveSummaryScheduler", Scheduler)
    stt = SimpleNamespace(
        preload_batch_model=preload, transcribe_batch=transcribe, shutdown=noop
    )
    detector = SimpleNamespace(begin=noop, end=noop)
    monkeypatch.setitem(
        sys.modules,
        "scarecrow.transcriber",
        SimpleNamespace(Transcriber=lambda **_kwargs: stt),
    )
    monkeypatch.setitem(
        sys.modules,
        "scarecrow.live_speaker_detection",
        SimpleNamespace(LiveSpeakerDetector=lambda **_kwargs: detector),
    )
    monkeypatch.setattr(cadence, "create_bench_child", spawn)
    monkeypatch.setattr(cadence, "ThreadPoolExecutor", Executor)
    monkeypatch.setattr(cadence, "app_recording", lambda: mode == "app_running")
    args = SimpleNamespace(chunk=6, speed=1, synthetic=True, summary_timeout=2)

    def run():
        return cadence.replay(
            "run",
            model,
            [0] * (10 * 6 * cadence.SAMPLE_RATE),
            args,
            tmp_path,
            measurement=window,
        )

    return run, window, child, calls, events


def test_retained_replay_observes_same_pid_warmup_and_pre_teardown_resources(
    tmp_path, monkeypatch
):
    from benchmarks.gpu_efficiency import compare, dry_plan, trial_from_replay

    run, window, child, calls, events = retained_execution(tmp_path, monkeypatch)
    result = run()
    assert result["measurement_status"] == result["cadence_status"] == "COMPLETE"
    assert result["warmup_seconds"] >= 30
    assert result["stt_completed_chunks"] == result["published_coverage_count"] == 10
    assert calls == {"stt": 20, "preload": 1, "spawn": 1}
    assert not child.live and result["owned_child_pid"] == 1234567
    assert result["device_samples"][0]["elapsed_seconds"] == 0
    assert result["device_samples"][-1]["elapsed_seconds"] == result["duration_seconds"]
    assert min(row["monotonic_seconds"] for row in window.samples) == window.t0
    assert [name for name, _ in events].index("tf") < [
        name for name, _ in events
    ].index("close")
    assert len([name for name, _ in events if name == "close"]) == 1
    assert result["process_sample_monotonic_seconds"][0] >= window.t0
    assert result["process_sample_monotonic_seconds"][-1] >= window.tf
    plan = dry_plan("a" * 64, "b" * 64, "energy_joules_per_work")
    trial = trial_from_replay(
        plan,
        result,
        role="baseline",
        warmup_seconds=result["warmup_seconds"],
        duration_seconds=result["duration_seconds"],
        device_samples=result["device_samples"],
        owned_processes=result["owned_processes"],
    )
    assert trial["runtime_identity_hash"]
    receipt = dict(
        schema_version=1,
        frozen_plan=plan,
        trials=[{**trial, "role": role} for role in plan["trial_order"]],
    )
    assert compare(receipt)["decision"] == "retain_baseline"
    receipt["trials"][1]["runtime_identity_hash"] = "f" * 64
    with pytest.raises(EvidenceError, match="drift"):
        compare(receipt)


@pytest.mark.parametrize(
    "mode",
    [
        "missing_identity",
        "identity_drift",
        "pid_drift",
        "dead_child",
        "missing_sample",
        "stale_timestamp",
        "not_ready",
        "unpublished",
        "app_running",
    ],
)
def test_retained_replay_missing_or_drifting_boundaries_fail_closed(
    tmp_path, monkeypatch, mode
):
    run, _window, child, calls, events = retained_execution(tmp_path, monkeypatch, mode)
    with pytest.raises((EvidenceError, ValueError, RuntimeError, TimeoutError)):
        run()
    assert not any(name == "tf" for name, _ in events)
    if mode in {"missing_identity", "app_running"}:
        assert calls["stt"] == calls["preload"] == calls["spawn"] == 0
    else:
        assert not child.live


def passive_snapshot():
    """Explicit synthetic metadata, never queried from an installed service."""
    artifact = dict(
        resolved_path="/synthetic/model", size_bytes=10, mtime_ns=1, inode=2
    )
    return {
        "runtime_provenance_schema": 1,
        "runtime_provenance": {
            "schema_version": 1,
            "worker_pid": 123,
            "worker_instance": "a" * 32,
            "stt": [
                {
                    "model_id": "selected",
                    "provenance": {
                        "schema_version": 1,
                        "identity_kind": "resolved_artifact_provenance",
                        "weight_sha256": None,
                        "artifacts": {
                            "config": {**artifact, "sha256": "c" * 64},
                            "weight": artifact,
                        },
                        "backend": {
                            "implementation": "parakeet_mlx",
                            "distribution_version": "fake",
                            "mlx_version": "fake",
                            **{
                                k: "d" * 64
                                for k in (
                                    "module_sha256",
                                    "loader_sha256",
                                    "wrapper_sha256",
                                )
                            },
                        },
                    },
                }
            ],
        },
    }


def test_passive_identity_requires_actual_provenance_and_freezes_at_readiness(tmp_path):
    from benchmarks._pipeline_qualification.resources import MeasurementWindow
    from benchmarks.gpu_efficiency import PassiveIdentityProbe

    snapshot = passive_snapshot()
    probe = PassiveIdentityProbe("a" * 64, "b" * 64, "selected", lambda **_: snapshot)
    expected = dict(
        probe.base, stt_model_hash=None, stt_backend_hash=None, stt_worker_identity=None
    )
    window = MeasurementWindow(
        model_path=tmp_path / "model",
        expected_identity=expected,
        identity_probe=probe,
        device_probe=lambda: None,
    )
    actual = snapshot["runtime_provenance"]
    snapshot["runtime_provenance"] = None
    window.preflight(bootstrap=True)
    with pytest.raises(EvidenceError):
        probe()
    snapshot["runtime_provenance"] = actual

    class Child:
        pid = 42

        def alive(self):
            return True

    window.ready(Child())
    assert window.expected == probe()
    actual["worker_pid"] += 1
    with pytest.raises(EvidenceError):
        window.preflight()


@pytest.mark.parametrize("change", ["schema", "units", "timestamp", "clock", "stale"])
def test_producer_plist_adapter_never_fabricates_boundaries(change):
    import plistlib

    from benchmarks._pipeline_qualification.resources import NulPlistDeviceProbe

    now = [10.0]
    schema = synthetic_device_schema()
    payload = {
        "producer": 1010.0,
        "gpu": {"gpu_power": 100, "gpu_active_residency": 20},
    }
    if change == "schema":
        schema["verification"] = "unknown"
    if change == "units":
        schema["power_unit"] = "unknown"
    if change == "timestamp":
        payload.pop("producer")
    if change == "stale":
        payload["producer"] -= 1
    chunks = [plistlib.dumps(payload) + b"\0"]
    if change == "clock":
        chunks.append(plistlib.dumps({**payload, "producer": 1011.0}) + b"\0")
    reads = [0]

    def read():
        reads[0] += 1
        if change == "clock" and reads[0] == 2:
            return b""
        return chunks.pop(0) if chunks else b""

    def sleep(seconds):
        now[0] += seconds

    def wall():
        return now[0] + 1000 + (1 if change == "clock" and reads[0] > 2 else 0)

    if change in {"schema", "units"}:
        with pytest.raises(EvidenceError):
            NulPlistDeviceProbe(read, schema=schema)
        return
    probe = NulPlistDeviceProbe(
        read,
        schema=schema,
        clock=lambda: now[0],
        wall_clock=wall,
        sleep=sleep,
        timeout=0.1,
    )
    if change == "clock":
        assert probe()["monotonic_seconds"] == 10
        now[0] = 11
        with pytest.raises(EvidenceError, match=r"^producer clock drift$"):
            probe()
    else:
        reason = (
            "producer timestamp missing"
            if change == "timestamp"
            else "fresh producer sample unavailable"
        )
        with pytest.raises((EvidenceError, ValueError), match=reason):
            probe()


def test_device_drain_retains_backlog_without_wait_and_schema_paths():
    import plistlib

    from benchmarks._pipeline_qualification.resources import (
        NulPlistDeviceProbe,
        device_cost,
    )

    schema = dict(
        schema_version=1,
        verification="owner_verified_sample",
        sample_sha256="f" * 64,
        timestamp_kind="unix_seconds",
        timestamp_key="producer",
        timestamp_semantics="interval_end_average",
        power_unit="mW",
        occupancy_unit="percent",
        power_path=["actual", "power"],
        occupancy_path=["actual", "busy"],
    )
    payload = b"".join(
        plistlib.dumps(
            {"producer": 1000 + stamp, "actual": {"power": power, "busy": 20}}
        )
        + b"\0"
        for stamp, power in [(11, 100), (12, 300), (13, 200)]
    )
    chunks = [payload, b""]
    probe = NulPlistDeviceProbe(
        lambda: chunks.pop(0) if chunks else b"",
        schema=schema,
        clock=lambda: 14,
        wall_clock=lambda: 1014,
        sleep=lambda _: pytest.fail("regular poll waited"),
    )
    rows = probe.drain(after=10)
    assert [r["monotonic_seconds"] for r in rows] == [11, 12, 13]
    assert [r["power_mw"] for r in rows] == [100, 300, 200]
    assert probe.drain(after=13) == []
    samples = [
        {
            "elapsed_seconds": row["monotonic_seconds"] - 11,
            **{k: v for k, v in row.items() if k != "monotonic_seconds"},
        }
        for row in rows
    ]
    assert (
        device_cost(samples, "energy_joules_per_work", 2, 1, "interval_end_average")[
            "value"
        ]
        == 0.5
    )


def synthetic_device_schema():
    """Synthetic contract only; no actual producer schema has been observed."""
    return dict(
        schema_version=1,
        verification="owner_verified_sample",
        sample_sha256="f" * 64,
        timestamp_kind="unix_seconds",
        timestamp_semantics="instantaneous",
        power_path=["gpu", "gpu_power"],
        occupancy_path=["gpu", "gpu_active_residency"],
        timestamp_key="producer",
        power_unit="mW",
        occupancy_unit="percent",
    )


def assert_measure_failure_reason(result, mode):
    """Preserve the original cause even when exact owned cleanup also fails."""
    expected = (
        "cross-trial runtime identity drift"
        if mode == "runtime"
        else "selected GGUF stat drift"
    )
    assert result["failure_reason"] == expected

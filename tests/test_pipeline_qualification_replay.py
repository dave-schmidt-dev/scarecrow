"""Task31.2 candidate-only deterministic production-seam replay regressions."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks._pipeline_qualification import replay, runtime_adapter
from benchmarks._pipeline_qualification.manifest import EvidenceError, digest
from benchmarks._pipeline_qualification.replay import (
    ReplaySession,
    merge_shards,
    mock_replay,
    replay_shard,
    validate_evidence,
)
from benchmarks._pipeline_qualification.resources import ResourceSampler
from benchmarks._pipeline_qualification.runtime_adapter import (
    FakeClock,
    FakeExecutor,
    local_preflight,
)
from tests._gpu_cadence_cases import (
    assert_measure_failure_reason,
    synthetic_device_schema,
    test_device_drain_retains_backlog_without_wait_and_schema_paths,
    test_gpu_cli_accepts_bounded_finished_content_free_receipt,
    test_gpu_dry_run_no_inference_network_device_or_recording,
    test_gpu_equal_work_alternating_pairs_and_systemwide_units,
    test_gpu_no_gain_or_unavailable_retains_defaults,
    test_gpu_parser_fake_plist_process_scope_and_content_allowlist,
    test_gpu_receipt_schema_scope_and_pair_count_fail_closed,
    test_gpu_rejects_drift_partial_work_and_unwarmed_runs,
    test_passive_identity_requires_actual_provenance_and_freezes_at_readiness,
    test_producer_plist_adapter_never_fabricates_boundaries,
    test_replay_publication_receipts,
    test_retained_replay_missing_or_drifting_boundaries_fail_closed,
    test_retained_replay_observes_same_pid_warmup_and_pre_teardown_resources,
)

__all__ = [
    "test_device_drain_retains_backlog_without_wait_and_schema_paths",
    "test_gpu_cli_accepts_bounded_finished_content_free_receipt",
    "test_gpu_dry_run_no_inference_network_device_or_recording",
    "test_gpu_equal_work_alternating_pairs_and_systemwide_units",
    "test_gpu_no_gain_or_unavailable_retains_defaults",
    "test_gpu_parser_fake_plist_process_scope_and_content_allowlist",
    "test_gpu_receipt_schema_scope_and_pair_count_fail_closed",
    "test_gpu_rejects_drift_partial_work_and_unwarmed_runs",
    "test_passive_identity_requires_actual_provenance_and_freezes_at_readiness",
    "test_producer_plist_adapter_never_fabricates_boundaries",
    "test_replay_publication_receipts",
    "test_retained_replay_missing_or_drifting_boundaries_fail_closed",
    "test_retained_replay_observes_same_pid_warmup_and_pre_teardown_resources",
]

ROOT = Path(__file__).resolve().parents[1]


def spec(count=35, *, sys_count=None, **options):
    streams = [dict(id="fake-mic", source="mic", sample_count=count)]
    if sys_count is not None:
        streams.append(dict(id="fake-sys", source="sys", sample_count=sys_count))
    return dict(
        synthetic=True,
        streams=streams,
        corpus={"fake": "corpus"},
        snapshot={"revision": "fake"},
        window_samples=16,
        sample_rate=16,
        **options,
    )


def reseal(value):
    value.pop("evidence_digest", None)
    value["evidence_digest"] = digest(value)
    return value


def assert_accounting(value, result):
    validate_evidence(value, result)
    expected = {
        f"{s['id']}:{i}" for s in value["streams"] for i in range(s["sample_count"])
    }
    assert (
        set(result["delivered_sample_ids"])
        | set(result["lost_sample_ids"])
        | set(result["remaining_sample_ids"])
        == expected
    )
    assert result["cleanup"] == {
        "owned_children": [],
        "pending_jobs": 0,
        "executor_closed": True,
    }
    assert result["status"] == "UNQUALIFIED"


@pytest.mark.parametrize("count", [0, 16, 32, 35, 1])
@pytest.mark.parametrize("sys_count", [None, 0, 19])
def test_complete_streams_and_final_tail(count, sys_count):
    value = spec(count, sys_count=sys_count)
    result = mock_replay(value)
    assert_accounting(value, result)
    assert result["execution_status"] == "COMPLETE"
    assert result["delivered_samples"] == count + (sys_count or 0)
    assert result["lost_samples"] == result["backlog_samples"] == 0
    assert result["original_audio_seconds"] == (count + (sys_count or 0)) / 16
    if count % 16:
        tail = [r for r in result["results"] if r["source"] == "mic"][-1]
        assert tail["final_tail"] and tail["original_samples"] == count % 16
        assert tail["sample_ids"][-1] == f"fake-mic:{count - 1}"
        assert tail["padding_samples"] == 16 - count % 16
    assert result["queue_peak_jobs"] <= 4


def test_actual_candidate_sources_and_production_dispatch(monkeypatch):
    from scarecrow.batching import BatchCoordinator

    assert Path(replay.__file__).resolve().is_relative_to(ROOT)
    assert Path(runtime_adapter.__file__).resolve().is_relative_to(ROOT)
    calls = []
    original = BatchCoordinator.poll_drain

    def observe(self, *args, **kwargs):
        calls.append("production poll")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(BatchCoordinator, "poll_drain", observe)
    result = mock_replay(spec(32, sys_count=32))
    assert calls == ["production poll", "production poll"]
    assert [r["source"] for r in result["results"]] == ["sys", "mic"] * 2


@pytest.mark.parametrize("boundary", ["pause", "rotation"])
def test_boundary_drains_preserve_original_samples_and_order(boundary):
    value = spec(
        35,
        sys_count=35,
        events=[
            {"feed": {"fake-mic": 16, "fake-sys": 16}, "action": boundary},
            {"feed": {"fake-mic": 16, "fake-sys": 16}, "action": boundary},
            {"feed": {"fake-mic": 3, "fake-sys": 3}, "action": "flush"},
        ],
    )
    result = mock_replay(value)
    assert_accounting(value, result)
    assert result["delivered_samples"] == 70
    # Final flush is mic then sys; boundary drain is sys then mic.
    assert [r["source"] for r in result["results"]] == [
        "sys",
        "mic",
        "sys",
        "mic",
        "mic",
        "sys",
    ]
    assert sum(r["final_tail"] for r in result["results"]) == 2


def test_delayed_pause_queues_behind_real_source_future():
    value = spec(
        35,
        delay_seconds=1,
        events=[
            {"feed": {"fake-mic": 16}, "action": "poll"},
            {"feed": {"fake-mic": 16}, "action": "pause"},
            {"feed": {"fake-mic": 3}, "action": "tick", "advance_seconds": 2},
            {"action": "flush"},
        ],
    )
    result = mock_replay(value)
    assert_accounting(value, result)
    assert result["delivered_samples"] == 35
    assert result["queue_peak_jobs"] == 2
    assert result["lost_samples"] == 0


def test_busy_admission_has_explicit_loss_and_keeps_distinct_tail():
    value = spec(
        35,
        delay_seconds=1,
        events=[
            {"feed": {"fake-mic": 16}, "action": "submit"},
            {"feed": {"fake-mic": 16}, "action": "submit"},
            {"action": "tick", "advance_seconds": 1},
            {"feed": {"fake-mic": 3}, "action": "flush"},
        ],
    )
    result = mock_replay(value)
    assert_accounting(value, result)
    assert result["loss_counters"]["inflight_skips"] == 1
    assert result["loss_counters"]["dropped_audio_seconds"] == 1
    assert result["lost_sample_ids"] == sorted(f"fake-mic:{i}" for i in range(16, 32))
    assert result["delivered_samples"] == 19


def test_stale_results_cross_real_generation_fence():
    value = spec(
        16,
        delay_seconds=1,
        events=[
            {"feed": {"fake-mic": 16}, "action": "poll"},
            {"action": "fence", "advance_seconds": 1},
        ],
    )
    result = mock_replay(value)
    assert_accounting(value, result)
    assert result["delivered_samples"] == 0
    assert result["lost_samples"] == 16
    assert result["loss_counters"]["stale_drops"] == 1


def test_unavailable_and_breaker_probe_admission_settlement():
    value = spec(
        48,
        events=[
            {"action": "breaker"},
            {"feed": {"fake-mic": 16}, "action": "submit"},
            {"action": "tick", "advance_seconds": 60},
            {"feed": {"fake-mic": 16}, "action": "submit"},
            {"action": "unavailable"},
            {"feed": {"fake-mic": 16}, "action": "submit"},
        ],
    )
    session = ReplaySession(value, progress=lambda _value: None)
    result = session.run()
    assert_accounting(value, result)
    assert session.transcriber.consecutive_failures == 0
    assert session.coordinator._impl._breaker_policy.opened_at is None
    assert result["loss_counters"]["breaker_skips"] == 1
    assert result["loss_counters"]["unavailable_drops"] == 1
    assert result["delivered_samples"] == 16


@pytest.mark.parametrize("retries,delivered", [(1, 16), (3, 0)])
def test_fake_rpc_retry_budget_is_visible(retries, delivered):
    value = spec(16, retries=retries)
    result = mock_replay(value)
    assert_accounting(value, result)
    assert result["delivered_samples"] == delivered
    assert result["fake_rpc_attempts"] == 1 + min(retries, 2)


@pytest.mark.parametrize(
    "terminal,execution", [("cancel", "FAILED"), ("tick", "INCOMPLETE")]
)
def test_partial_evidence_on_cancel_or_deadline(terminal, execution):
    value = spec(
        48,
        delay_seconds=1,
        deadline_seconds=1.5,
        events=[
            {"feed": {"fake-mic": 16}, "action": "poll", "advance_seconds": 1},
            {"feed": {"fake-mic": 16}, "action": "poll"},
            {"action": terminal, "advance_seconds": 100},
        ],
    )
    updates = []
    result = mock_replay(value, progress=updates.append)
    assert_accounting(value, result)
    assert result["execution_status"] == execution
    assert result["delivered_samples"] == 16
    assert result["lost_samples"] == 16
    bucket = "failed_drops" if terminal == "cancel" else "timeout_drops"
    assert result["loss_counters"][bucket] == 1
    assert result["backlog_samples"] == 16
    assert updates[-1]["cleanup"] == "owned tasks closed"


def test_bounded_queue_and_recorder_backlog_cleanup():
    clock = FakeClock()
    executor = FakeExecutor(clock, capacity=2, delay=100)
    executor.submit(lambda: None)
    executor.submit(lambda: None)
    with pytest.raises(EvidenceError, match="queue full"):
        executor.submit(lambda: None)
    executor.shutdown()
    assert not executor.tasks and executor.closed
    value = spec(
        64,
        delay_seconds=100,
        queue_capacity=2,
        events=[
            {"feed": {"fake-mic": 16}, "action": "poll"},
            {"feed": {"fake-mic": 16}, "action": "poll"},
            {"feed": {"fake-mic": 16}, "action": "poll"},
            {"feed": {"fake-mic": 16}, "action": "pause"},
        ],
    )
    result = mock_replay(value)
    assert_accounting(value, result)
    assert result["execution_status"] == "FAILED"
    assert "backlog" in result["reason"]
    assert result["queue_peak_jobs"] <= 2


def test_resume_reconciles_once_and_rejects_digest_prefix_drift():
    value = spec(35)
    calls = iter([False, True])
    partial = mock_replay(value, cancelled=lambda: next(calls, True))
    assert partial["execution_status"] == "FAILED"
    complete = mock_replay(value, resume=partial)
    assert_accounting(value, complete)
    assert complete["resume_reconciled_results"] == 1
    assert complete["delivered_samples"] == 35
    for key in ("corpus", "snapshot"):
        changed = copy.deepcopy(value)
        changed[key]["changed"] = True
        with pytest.raises(EvidenceError, match="drift"):
            mock_replay(changed, resume=partial)
    duplicate = copy.deepcopy(partial)
    duplicate["results"].append(duplicate["results"][0])
    reseal(duplicate)
    with pytest.raises(EvidenceError, match="duplicate"):
        mock_replay(value, resume=duplicate)
    changed = copy.deepcopy(partial)
    changed["results"][0]["padding_samples"] = 9
    with pytest.raises(EvidenceError, match="drift"):
        mock_replay(value, resume=changed)


def test_shards_missing_duplicate_stale_and_complete():
    value = spec(35, sys_count=19)
    first, second = [replay_shard(value, i, 2) for i in range(2)]
    partial = merge_shards(value, [first], 2)
    assert partial["execution_status"] == "INCOMPLETE"
    assert partial["missing_shards"] == [1] and partial["results"]
    assert partial["backlog_samples"] == 19
    complete = merge_shards(value, [second, first], 2)
    assert complete["execution_status"] == "COMPLETE"
    assert sum(r["original_samples"] for r in complete["results"]) == 54
    with pytest.raises(EvidenceError, match="duplicate"):
        merge_shards(value, [first, first], 2)
    changed = copy.deepcopy(value)
    changed["snapshot"]["revision"] = "changed"
    with pytest.raises(EvidenceError, match="stale"):
        merge_shards(changed, [first], 2)
    broken = copy.deepcopy(first)
    broken["evidence"]["remaining_sample_ids"].append("missing:0")
    reseal(broken["evidence"])
    reseal(broken)
    with pytest.raises(EvidenceError, match="accounting"):
        merge_shards(value, [broken], 2)


def test_resources_parent_child_units_interval_and_unavailable():
    clock = FakeClock()
    sampler = ResourceSampler(
        rss_probe=lambda pid: 123 if pid == os.getpid() else None,
        clock=clock.monotonic,
        interval_seconds=2,
    )
    sampler.sample((1234567,))
    clock.advance(1)
    sampler.sample((1234567,))
    assert len(sampler.observations) == 1
    clock.advance(1)
    sampler.sample((1234567,))
    row = sampler.observations[-1]
    assert row["sampling_interval_seconds"] == 2
    assert row["parent"]["rss"]["unit"] == "bytes"
    assert row["parent"]["rss"]["value"] == 123
    assert row["owned_children"][0]["rss"]["value"] is None
    assert row["owned_children"][0]["device_utilization"]["unit"] == "percent"
    assert not row["parent"]["device_memory"]["available"]


def test_cli_mock_partial_output_local_preflight_and_parent_environment(tmp_path):
    before = dict(os.environ)
    assert local_preflight()["constructed_workers"] == 0
    assert dict(os.environ) == before
    script = ROOT / "benchmarks/pipeline_qualification.py"
    path, output = tmp_path / "fake.json", tmp_path / "partial.json"
    value = spec(
        35,
        events=[
            {"feed": {"fake-mic": 16}, "action": "poll"},
            {"action": "cancel"},
        ],
    )
    path.write_text(json.dumps(value))
    run = subprocess.run(
        [
            sys.executable,
            str(script),
            "mock-replay",
            str(path),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert run.returncode == 1, run.stderr
    result = json.loads(output.read_text())
    assert result["execution_status"] == "FAILED"
    assert result["delivered_samples"] == 16
    assert "progress" in run.stderr
    local = subprocess.run(
        [sys.executable, str(script), "local", "/absent/private.json"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert local.returncode == 2
    receipt = json.loads(local.stdout)
    assert receipt["execution_status"] == "NOT_STARTED"
    assert len(receipt["missing_receipts"]) == 7
    probe = """
import sys, os
before = dict(os.environ)
from benchmarks.pipeline_qualification import main
assert main(['local', '/must/not/read.json']) == 2
assert dict(os.environ) == before
assert not any(n.split('.')[0] in {'scarecrow', 'numpy', 'mlx', 'torch',
    'parakeet_mlx', 'sounddevice', 'speech_stack'} for n in sys.modules)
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
    runner = (ROOT / "scripts/run_test_suite.sh").read_text()
    assert runner.count("  tests/test_pipeline_qualification_replay.py\n") == 1


def test_final_drain_wait_obeys_request_deadline():
    value = spec(
        35,
        delay_seconds=2,
        deadline_seconds=1,
        events=[
            {"feed": {"fake-mic": 16}, "action": "poll"},
            {"feed": {"fake-mic": 3}, "action": "flush"},
        ],
    )
    result = mock_replay(value)
    assert_accounting(value, result)
    assert result["execution_status"] == "INCOMPLETE"
    assert result["delivered_samples"] == 0
    assert result["loss_counters"]["timeout_drops"] == 1
    assert result["lost_samples"] == 16
    assert result["backlog_samples"] == 19


def test_mock_has_no_network_neural_or_session_writes_and_no_env_change():
    probe = """
import sys, os, socket
sys.dont_write_bytecode = True
before = dict(os.environ)
def audit(event, args):
    if event.startswith('socket.'):
        raise AssertionError('network attempt')
    if event == 'open' and isinstance(args[0], str):
        mode = args[1]
        if isinstance(mode, str) and any(c in mode for c in 'wax+'):
            raise AssertionError('write attempt: ' + args[0])
sys.addaudithook(audit)
from benchmarks._pipeline_qualification.replay import mock_replay
value = {'synthetic': True, 'corpus': {'asset': '/private/not-readable'},
         'snapshot': {}, 'streams': [{'id': 'fake', 'source': 'mic',
                                     'sample_count': 19}],
         'render_identity': {'fake_latency_ns': 1}}
result = mock_replay(value)
assert result['execution_status'] == 'COMPLETE'
assert result['status'] == 'UNQUALIFIED'
assert result['missing_receipts']
assert dict(os.environ) == before
assert not any(n.split('.')[0] in {'mlx', 'torch', 'parakeet_mlx',
    'sounddevice', 'speech_stack', 'pyannote'} for n in sys.modules)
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


@pytest.mark.parametrize("change", ["missing", "count", "source", "finished"])
def test_saved_sample_accounting_cannot_fabricate_completion(change):
    value = spec(35)
    result = mock_replay(value)
    if change == "missing":
        result["delivered_sample_ids"].pop()
    elif change == "count":
        result["delivered_samples"] += 1
    elif change == "source":
        result["results"][0]["source"] = "sys"
    else:
        sample = result["delivered_sample_ids"].pop()
        result["remaining_sample_ids"].append(sample)
    reseal(result)
    with pytest.raises(EvidenceError):
        mock_replay(value, resume=result)


def test_merge_preserves_failed_cancelled_shard():
    value = spec(35, sys_count=19)
    failed = replay_shard(value, 0, 2, cancelled=lambda: True)
    second = replay_shard(value, 1, 2)
    assert merge_shards(value, [failed, second], 2)["execution_status"] == "FAILED"


@pytest.mark.parametrize(
    "mode",
    [
        "complete",
        "drift",
        "runtime",
        "missing_pin",
        "empty_scratch",
        "relative_scratch",
        "wrong_scratch",
        "cleanup",
        "cleanup_drift",
    ],
)
def test_measure_production_entrypoint_bootstraps_actual_replay_offline(
    monkeypatch, tmp_path, mode
):
    """Actual adapters/replay with fake STT, child, clock, descriptor and status."""
    import plistlib
    from types import SimpleNamespace

    from benchmarks import gpu_efficiency as gpu
    from benchmarks._pipeline_qualification import resources
    from tests._gpu_cadence_cases import passive_snapshot, retained_execution

    _run, template, _child, calls, events = retained_execution(tmp_path, monkeypatch)
    model = tmp_path / "selected.gguf"
    model.write_bytes(b"synthetic")
    pin, schema_path = tmp_path / "pin.json", tmp_path / "schema.json"
    pin.write_text(
        json.dumps(
            {
                "existing_assets_metadata_verified": {
                    "path": str(model),
                    "size_bytes": 9,
                    "sha256": "a" * 64,
                    **(
                        {}
                        if mode == "missing_pin"
                        else {
                            "mtime_ns": model.stat().st_mtime_ns,
                            "inode": model.stat().st_ino,
                        }
                    ),
                }
            }
        )
    )
    schema_path.write_text(
        json.dumps(
            dict(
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
        )
    )
    snapshot = passive_snapshot()
    from scarecrow.config import Config

    snapshot["runtime_provenance"]["stt"][0]["model_id"] = Config().PARAKEET_MODEL

    def status(**_):
        events.append(("status", template.clock()))
        if mode == "runtime" and calls["preload"] == 2:
            snapshot["runtime_provenance"]["worker_instance"] = "b" * 32
        return (
            snapshot
            if calls["preload"]
            else {"runtime_provenance_schema": 1, "runtime_provenance": None}
        )

    monkeypatch.setitem(
        sys.modules, "speech_stack.client", SimpleNamespace(status=status)
    )
    monkeypatch.setenv("SCARECROW_GPU_COLLECTION_AUTHORIZED", "1")
    original_open, original_close, original_read = (
        gpu.os.open,
        gpu.os.close,
        gpu.os.read,
    )
    stream_path = tmp_path / "fake-stream"
    monkeypatch.setattr(
        gpu.os,
        "open",
        lambda path, *a, **k: (
            999 if path == stream_path else original_open(path, *a, **k)
        ),
    )
    monkeypatch.setattr(
        gpu.os,
        "close",
        lambda fd: (
            events.append(("descriptor_close", fd)) if fd == 999 else original_close(fd)
        ),
    )

    reads = [0]

    def read(fd, *args):
        if fd != 999:
            return original_read(fd, *args)
        reads[0] += 1
        if reads[0] % 2 == 0:
            return b""
        template.sleep(0.001)
        if mode in {"drift", "cleanup_drift"} and calls["preload"] == 6:
            model.write_bytes(b"synthetic changed during final measured trial")
        return (
            plistlib.dumps(
                {
                    "producer": template.clock() + 1000,
                    "gpu": {"gpu_power": 100, "gpu_active_residency": 20},
                }
            )
            + b"\0"
        )

    monkeypatch.setattr(gpu.os, "read", read)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr(gpu.uuid, "uuid4", lambda: SimpleNamespace(hex="synthetic"))
    scratch = tmp_path / "scarecrow-gpu-synthetic" / "gpu.fixture"
    scratch.mkdir(parents=True)
    raw = {
        "empty_scratch": "",
        "relative_scratch": ".",
        "wrong_scratch": str(tmp_path),
    }.get(mode, str(scratch))
    monkeypatch.setattr(gpu.subprocess, "check_output", lambda *a, **k: raw)
    if mode in {"cleanup", "cleanup_drift"}:
        monkeypatch.setattr(
            gpu.shutil, "rmtree", lambda _: (_ for _ in ()).throw(OSError("synthetic"))
        )
    window_type, device_type = (
        resources.MeasurementWindow,
        resources.NulPlistDeviceProbe,
    )

    def window(**kwargs):
        return window_type(
            **kwargs,
            clock=template.clock,
            sleep=template.sleep,
            sampler=template.sampler,
            on_boundary=template.on_boundary,
        )

    def device(*args, **kwargs):
        return device_type(
            *args,
            **kwargs,
            clock=template.clock,
            wall_clock=lambda: template.clock() + 1000,
            sleep=template.sleep,
        )

    monkeypatch.setattr(resources, "MeasurementWindow", window)
    monkeypatch.setattr(resources, "NulPlistDeviceProbe", device)
    args = SimpleNamespace(
        model_pin=pin,
        device_schema=schema_path,
        device_stream=tmp_path / "fake-stream",
        metric="energy_joules_per_work",
        pairs=3,
    )
    if mode == "missing_pin":
        with pytest.raises(
            EvidenceError, match="historical verification stamp unavailable"
        ):
            gpu.measure(args)
        assert calls["preload"] == 0 and not events
        return
    result = gpu.measure(args)
    if mode in {
        "drift",
        "cleanup_drift",
        "runtime",
        "empty_scratch",
        "relative_scratch",
        "wrong_scratch",
    }:
        assert result["status"] == "FAILED"
        if mode in {"drift", "runtime", "cleanup_drift"}:
            assert calls["preload"] == (2 if mode == "runtime" else 6)
            assert result["receipt"]["trials"]
            assert_measure_failure_reason(result, mode)
            assert scratch.exists() == (mode == "cleanup_drift")
            assert bool(result["metadata"]["cleanup_errors"]) == (
                mode == "cleanup_drift"
            )
        else:
            assert (
                result["failure_reason"] == "invalid owned scratch child"
                and calls["preload"] == 0
            )
            assert tmp_path.exists()
        return
    assert calls == {"preload": 6, "spawn": 6, "stt": 120}
    assert (
        len(result["receipt"]["trials"]) == 6
        and result["comparison"]["decision"] == "retain_baseline"
    )
    assert (
        result["metadata"]["device_clock_calibrations"]
        and not result["metadata"]["weight_pin_rescanned"]
    )
    assert len([e for e, _ in events if e == "tf"]) == 6
    assert (
        gpu.compare(json.loads(json.dumps(result["receipt"]))) == result["comparison"]
    )
    metadata = result["metadata"]
    assert metadata["device_schema_digest"] == digest(metadata["device_schema"])
    assert (
        metadata["device_schema_digest"]
        == metadata["frozen_configuration"]["device_schema_digest"]
    )
    assert bool(result["metadata"]["cleanup_errors"]) == (mode == "cleanup")
    assert scratch.exists() == (mode == "cleanup")


def test_producer_plist_fragmented_observed_timestamp_and_units():
    import plistlib

    from benchmarks._pipeline_qualification.resources import NulPlistDeviceProbe

    schema = synthetic_device_schema()
    payload = (
        plistlib.dumps(
            {"producer": 1010.0, "gpu": {"gpu_power": 100, "gpu_active_residency": 20}}
        )
        + b"\0"
    )
    chunks = [payload[:20], payload[20:]]
    probe = NulPlistDeviceProbe(
        lambda: chunks.pop(0) if chunks else b"",
        schema=schema,
        clock=lambda: 10.0,
        wall_clock=lambda: 10.0 + 1000,
        sleep=lambda _: pytest.fail("fragmented data already buffered"),
    )
    row = probe()
    assert row["monotonic_seconds"] == pytest.approx(10.0)
    assert row["power_mw"] == 100 and row["occupancy_percent"] == 20
    assert len(probe.calibrations) == 1


def test_measure_entrypoint_fails_before_service_without_authority_or_schema(
    monkeypatch, tmp_path
):
    from types import SimpleNamespace

    from benchmarks import gpu_efficiency as gpu
    from benchmarks import live_summary_cadence as cadence

    monkeypatch.delenv("SCARECROW_GPU_COLLECTION_AUTHORIZED", raising=False)
    monkeypatch.setattr(
        gpu, "PassiveIdentityProbe", lambda *a: pytest.fail("service access")
    )
    args = SimpleNamespace()
    with pytest.raises(EvidenceError):
        gpu.measure(args)
    monkeypatch.setenv("SCARECROW_GPU_COLLECTION_AUTHORIZED", "1")
    monkeypatch.setattr(cadence, "app_recording", lambda: False)
    pin, schema = tmp_path / "pin.json", tmp_path / "schema.json"
    pin.write_text(json.dumps({"existing_assets_metadata_verified": {}}))
    schema.write_text("{}")
    args.model_pin, args.device_schema = pin, schema
    with pytest.raises(EvidenceError):
        gpu.measure(args)

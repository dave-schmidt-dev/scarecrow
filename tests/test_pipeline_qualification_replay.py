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
    test_gpu_cli_accepts_bounded_finished_content_free_receipt,
    test_gpu_dry_run_no_inference_network_device_or_recording,
    test_gpu_equal_work_alternating_pairs_and_systemwide_units,
    test_gpu_no_gain_or_unavailable_retains_defaults,
    test_gpu_parser_fake_plist_process_scope_and_content_allowlist,
    test_gpu_receipt_schema_scope_and_pair_count_fail_closed,
    test_gpu_rejects_drift_partial_work_and_unwarmed_runs,
    test_replay_publication_receipts,
    test_retained_replay_missing_or_drifting_boundaries_fail_closed,
    test_retained_replay_observes_same_pid_warmup_and_pre_teardown_resources,
)

__all__ = [
    "test_gpu_cli_accepts_bounded_finished_content_free_receipt",
    "test_gpu_dry_run_no_inference_network_device_or_recording",
    "test_gpu_equal_work_alternating_pairs_and_systemwide_units",
    "test_gpu_no_gain_or_unavailable_retains_defaults",
    "test_gpu_parser_fake_plist_process_scope_and_content_allowlist",
    "test_gpu_receipt_schema_scope_and_pair_count_fail_closed",
    "test_gpu_rejects_drift_partial_work_and_unwarmed_runs",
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

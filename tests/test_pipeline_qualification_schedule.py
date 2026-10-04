"""Synthetic-only PREP contract tests; no runtime or corpus discovery."""

from __future__ import annotations

import ast
import hashlib
import os
from collections import Counter
from copy import deepcopy
from pathlib import Path

import pytest

from benchmarks._pipeline_qualification.manifest import (
    EvidenceError,
    digest,
    schema_receipt,
)
from benchmarks._pipeline_qualification.qualification_schedule import (
    MAX_RECORDINGS,
    MAX_SHARDS,
    MAX_TARGETS,
    plan_workload,
    reconcile_results,
)


def recording(index: int, partition: str = "held_out") -> dict:
    """Return labels and supplied duration only, with no asset path."""
    return {
        "synthetic": True,
        "partition": partition,
        "recording_id": f"fake-{partition}-{index}",
        "source_id": f"source-{partition}-{index}",
        "source_digest": digest([partition, index]),
        "stratum_id": f"stratum-{index % 2}",
        "duration_seconds": 10,
    }


def spec(target_count: int = 3, recording_count: int = 2) -> dict:
    """Create complete fake identity bindings and calibration-only estimates."""
    targets = [
        {
            "target_id": f"fake-target-{i}",
            "model_id": f"fake-model-{i}",
            "model_revision": "fake-model-r1",
            "model_digest": digest(["model", i]),
            "device_id": f"fake-device-{i}",
            "device_revision": "fake-device-r1",
            "device_digest": digest(["device", i]),
        }
        for i in range(target_count)
    ]
    result = {
        "synthetic": True,
        "schema_receipt": schema_receipt(),
        "snapshot": {
            "snapshot_id": "fake-snapshot",
            "revision": "fake-r1",
            "digest": digest("fake-snapshot-content"),
        },
        "corpus": [recording(i) for i in range(recording_count)],
        "targets": targets,
        "pilot": {
            "synthetic": True,
            "source": "provided_synthetic_estimate",
            "materials": [recording(0, "calibration")],
            "estimates": [
                {
                    "target_id": t["target_id"],
                    "load_seconds": 2,
                    "startup_seconds": 1,
                    "inference_rtf": 0.5,
                    "time_unit": "seconds",
                    "rtf_unit": "seconds_per_audio_second",
                }
                for t in targets
            ],
        },
        "warm_orders": None,
        "window_seconds": 15,
        "deadline_seconds": 1e8,
        "max_shards": MAX_SHARDS,
    }
    return rebind(result)


def rebind(value: dict) -> dict:
    for name, key in (
        ("snapshot", "snapshot_hash"),
        ("corpus", "corpus_hash"),
        ("targets", "recipe_hash"),
        ("pilot", "pilot_hash"),
    ):
        value[key] = digest(value[name])
    return value


def reports(plan: dict) -> list[dict]:
    """Build explicit synthetic reports, without executing any workload."""
    units = {u["unit_id"]: u for u in plan["units"]}
    return [
        {
            "synthetic": True,
            "provenance": "synthetic_report",
            "binding_digest": plan["binding_digest"],
            "shard_id": shard["shard_id"],
            "harness_stage_a_status": "COMPLETE",
            "units": [
                {
                    "synthetic": True,
                    "provenance": "synthetic_report",
                    "unit": deepcopy(units[uid]),
                    "reported_seconds": units[uid]["estimated_seconds"],
                    "time_unit": "seconds",
                }
                for uid in shard["unit_ids"]
            ],
            "reported_seconds": shard["estimated_seconds"],
            "time_unit": "seconds",
        }
        for shard in plan["shards"]
    ]


def test_canonical_counts_order_and_costs():
    value = spec()
    plan = plan_workload(value)
    assert plan["requested_unit_count"] == 3 * 8 * 2
    assert plan["warm_unit_count"] == 3 * 5 * 2
    assert plan["cold_unit_count"] == 3 * 3 * 2
    assert plan["requested_audio_seconds"] == 480
    assert plan["total_estimated_seconds"] == 3 * 8 * (20 * 0.5 + 2 + 1)
    assert plan["scheduled_estimated_seconds"] == plan["total_estimated_seconds"]
    for target in value["targets"]:
        tid = target["target_id"]
        warm = [
            u for u in plan["units"] if u["target_id"] == tid and u["kind"] == "warm"
        ]
        assert Counter(u["pass_id"] for u in warm) == {
            f"warm-{i}": 2 for i in range(1, 6)
        }
        cold = [
            u for u in plan["units"] if u["target_id"] == tid and u["kind"] == "cold"
        ]
        assert len({u["planned_cold_slot_id"] for u in cold}) == 3
        counts = Counter(o.index(tid) for o in plan["selected_warm_orders"])
        assert max(counts.values()) - min(counts.values()) <= 1
    assert plan == plan_workload(value)
    assert plan["target_order_hash"] == digest(plan["selected_warm_orders"])


@pytest.mark.parametrize("targets", [1, 2, 5, 6, MAX_TARGETS])
def test_balanced_orders_for_every_bounded_size(targets):
    value = spec(targets, 1)
    plan = plan_workload(value)
    for target in value["targets"]:
        counts = [
            sum(o[i] == target["target_id"] for o in plan["selected_warm_orders"])
            for i in range(targets)
        ]
        assert max(counts) - min(counts) <= 1
    value["warm_orders"] = deepcopy(plan["selected_warm_orders"])
    assert plan_workload(value)["selected_warm_orders"] == value["warm_orders"]


def test_unbalanced_or_incomplete_frozen_orders_rejected():
    value = spec()
    order = [t["target_id"] for t in value["targets"]]
    for orders in ([order] * 5, [order] * 4, [[order[0]] * 3] * 5):
        value["warm_orders"] = orders
        with pytest.raises(EvidenceError):
            plan_workload(value)


@pytest.mark.parametrize("key", ["recording_id", "source_id", "source_digest"])
def test_pilot_leakage_rejected(key):
    value = spec()
    value["pilot"]["materials"][0][key] = value["corpus"][0][key]
    with pytest.raises(EvidenceError, match="leakage"):
        plan_workload(rebind(value))


@pytest.mark.parametrize("change", ["partition", "source", "time_unit", "rtf_unit"])
def test_pilot_is_calibration_only_and_units_explicit(change):
    value = spec()
    if change == "partition":
        value["pilot"]["materials"][0][change] = "held_out"
    elif change == "source":
        value["pilot"][change] = "actual_measurement"
    else:
        value["pilot"]["estimates"][0][change] = "guessed"
    with pytest.raises(EvidenceError):
        plan_workload(rebind(value))


def test_missing_pilot_is_remaining_work_not_zero_or_quality_fail():
    value = spec()
    value["pilot"] = None
    plan = plan_workload(rebind(value))
    assert plan["total_estimated_seconds"] is None
    assert all(u["estimated_seconds"] is None for u in plan["units"])
    assert not plan["shards"]
    assert len(plan["unscheduled_remaining"]) == plan["requested_unit_count"]
    assert all(
        "provide calibration-only" in r["reason"] for r in plan["unscheduled_remaining"]
    )
    evidence = reconcile_results(value, [])
    assert evidence["harness_stage_a_status"] == "INCOMPLETE"
    assert evidence["quality_target_status"] == "UNQUALIFIED"
    assert len(evidence["remaining_unit_ids"]) == plan["requested_unit_count"]
    value = spec()
    value["pilot"]["estimates"].pop()
    plan = plan_workload(rebind(value))
    assert len(plan["unscheduled_remaining"]) == 8 * 2


def test_maximal_plan_and_oversized_units_never_dropped():
    value = spec(MAX_TARGETS, MAX_RECORDINGS)
    value["window_seconds"] = 1
    plan = plan_workload(value)
    assert len(plan["units"]) == MAX_TARGETS * MAX_RECORDINGS * 8 == 8192
    assert len({u["unit_id"] for u in plan["units"]}) == 8192
    assert len(plan["unscheduled_unit_ids"]) == 8192
    assert plan["total_estimated_seconds"] == MAX_TARGETS * 8 * (
        MAX_RECORDINGS * 10 * 0.5 + 3
    )
    assert plan["spec"] == value
    value["window_seconds"] = 1e8
    plan = plan_workload(value)
    assigned = [uid for s in plan["shards"] for uid in s["unit_ids"]]
    assert len(assigned) == len(set(assigned)) == 8192
    assert not plan["unscheduled_remaining"]


@pytest.mark.parametrize(
    "key,bad",
    [
        ("window_seconds", 0),
        ("deadline_seconds", -1),
        ("max_shards", True),
        ("max_shards", MAX_SHARDS + 1),
        ("window_seconds", float("inf")),
        ("deadline_seconds", float("nan")),
    ],
)
def test_bounds_before_allocation(key, bad):
    value = spec()
    value[key] = bad
    with pytest.raises(EvidenceError):
        plan_workload(value)


def test_collection_bounds_and_finite_extras():
    for key, rows in (
        ("targets", spec()["targets"] * MAX_TARGETS),
        ("corpus", [recording(i) for i in range(MAX_RECORDINGS + 1)]),
    ):
        value = spec()
        value[key] = rows
        with pytest.raises(EvidenceError):
            plan_workload(rebind(value))
    value = spec()
    value["extra"] = float("inf")
    with pytest.raises(EvidenceError):
        plan_workload(value)


def test_complete_synthetic_accounting_still_unqualified():
    value = spec()
    evidence = reconcile_results(value, reports(plan_workload(value)))
    assert evidence["harness_stage_a_status"] == "COMPLETE"
    assert (
        evidence["status"] == evidence["runtime_qualification_status"] == "UNQUALIFIED"
    )
    assert evidence["completed_warm_count"] == 30
    assert evidence["completed_cold_count"] == 18
    assert all(r["expected"] == r["completed"] for r in evidence["stratum_coverage"])
    assert not evidence["remaining_unit_ids"]
    assert not evidence["owned_children"]
    assert "Task32.0_actual_smoke" in evidence["actualqualification_missing_receipts"]


@pytest.mark.parametrize(
    "section,key",
    [
        ("snapshot", "snapshot_id"),
        ("snapshot", "revision"),
        ("snapshot", "digest"),
        ("corpus", "recording_id"),
        ("corpus", "source_id"),
        ("corpus", "source_digest"),
        ("corpus", "stratum_id"),
        ("corpus", "duration_seconds"),
        *[
            ("targets", k)
            for k in (
                "target_id",
                "model_id",
                "model_revision",
                "model_digest",
                "device_id",
                "device_revision",
                "device_digest",
            )
        ],
        ("pilot", "load_seconds"),
        ("pilot", "startup_seconds"),
        ("pilot", "inference_rtf"),
    ],
)
def test_changed_bound_identity_rejects_resume(section, key):
    value = spec()
    evidence = reconcile_results(value, reports(plan_workload(value))[:1])
    if section == "pilot":
        row = value[section]["estimates"][0]
    elif section == "snapshot":
        row = value[section]
    else:
        row = value[section][0]
    row[key] = (
        row[key] + 1
        if isinstance(row[key], int | float)
        else digest("changed")
        if "digest" in key
        else "changed"
    )
    if key == "target_id":
        value["pilot"]["estimates"][0][key] = "changed"
    with pytest.raises(EvidenceError, match="stale resume"):
        reconcile_results(rebind(value), [], resume=evidence)


def test_changed_pilot_material_order_budget_or_schema_rejects():
    value = spec()
    evidence = reconcile_results(value, [])
    for key in ("window_seconds", "deadline_seconds", "max_shards"):
        changed = deepcopy(value)
        changed[key] -= 1
        with pytest.raises(EvidenceError, match="stale resume"):
            reconcile_results(changed, [], resume=evidence)
    changed = deepcopy(value)
    changed["pilot"]["materials"][0]["recording_id"] = "different-calibration"
    with pytest.raises(EvidenceError, match="stale resume"):
        reconcile_results(rebind(changed), [], resume=evidence)
    changed = deepcopy(value)
    orders = plan_workload(value)["selected_warm_orders"]
    changed["warm_orders"] = list(reversed(orders))
    with pytest.raises(EvidenceError, match="stale resume"):
        reconcile_results(changed, [], resume=evidence)
    changed = deepcopy(value)
    changed["schema_receipt"]["schema_hash"] = digest("changed")
    with pytest.raises(EvidenceError, match="schema"):
        plan_workload(changed)


def test_resume_exactly_once_and_tampered_counts_rejected():
    value = spec()
    all_reports = reports(plan_workload(value))
    partial = reconcile_results(value, all_reports[:1])
    resumed = reconcile_results(value, all_reports[1:], resume=partial)
    assert resumed == reconcile_results(value, all_reports)
    with pytest.raises(EvidenceError, match="duplicate shard"):
        reconcile_results(value, all_reports[:1], resume=partial)
    partial["completed_unit_count"] += 1
    partial["evidence_digest"] = digest(
        {k: v for k, v in partial.items() if k != "evidence_digest"}
    )
    with pytest.raises(EvidenceError, match="resume accounting"):
        reconcile_results(value, [], resume=partial)


@pytest.mark.parametrize(
    "fault",
    [
        "duplicate_shard",
        "stale_shard",
        "binding",
        "missing_unit",
        "duplicate_unit",
        "unit_identity",
        "cold_identity",
        "timing",
        "real",
        "zero_time",
    ],
)
def test_invalid_result_cannot_claim_finished(fault):
    value = spec()
    rows = reports(plan_workload(value))
    first = rows[0]
    if fault == "duplicate_shard":
        rows.append(deepcopy(first))
    elif fault == "stale_shard":
        first["shard_id"] = digest("stale")
    elif fault == "binding":
        first["binding_digest"] = digest("stale")
    elif fault == "missing_unit":
        removed = first["units"].pop()
        first["reported_seconds"] -= removed["reported_seconds"]
    elif fault == "duplicate_unit":
        first["units"][1] = deepcopy(first["units"][0])
    elif fault == "unit_identity":
        first["units"][0]["unit"]["audio_seconds"] += 1
    elif fault == "cold_identity":
        cold = [u for r in rows for u in r["units"] if u["unit"]["kind"] == "cold"]
        cold[-1]["unit"]["planned_cold_slot_id"] = cold[0]["unit"][
            "planned_cold_slot_id"
        ]
    elif fault == "timing":
        first["reported_seconds"] += 1
    elif fault == "real":
        first["units"][0]["synthetic"] = False
    else:
        first["units"][0]["reported_seconds"] = 0
    with pytest.raises(EvidenceError):
        reconcile_results(value, rows)


def test_missing_partial_cancel_deadline_and_failed_remaining():
    value = spec()
    all_reports = reports(plan_workload(value))
    partial = reconcile_results(value, all_reports[:1], cancelled=True)
    assert partial["harness_stage_a_status"] == "INCOMPLETE"
    assert partial["completed_unit_ids"]
    assert partial["missing_shard_ids"]
    assert set(partial["completed_unit_ids"]).isdisjoint(partial["remaining_unit_ids"])
    assert (
        len(partial["completed_unit_ids"]) + len(partial["remaining_unit_ids"])
        == partial["requested_unit_count"]
    )
    incomplete = deepcopy(all_reports[:1])
    incomplete[0]["units"].pop()
    incomplete[0]["reported_seconds"] = sum(
        u["reported_seconds"] for u in incomplete[0]["units"]
    )
    incomplete[0]["harness_stage_a_status"] = "INCOMPLETE"
    assert reconcile_results(value, incomplete)["remaining_shard_ids"]
    incomplete[0]["harness_stage_a_status"] = "FAILED"
    assert reconcile_results(value, incomplete)["harness_stage_a_status"] == "FAILED"
    deadline = reconcile_results(
        value, all_reports[:1], elapsed_seconds=value["deadline_seconds"]
    )
    assert deadline["harness_stage_a_status"] == "INCOMPLETE"
    assert deadline["remaining_unit_ids"]
    value["deadline_seconds"] = 15
    plan = plan_workload(value)
    assert plan["scheduled_estimated_seconds"] <= 15
    assert plan["requested_unit_count"] == 48
    assert plan["unscheduled_remaining"]
    value["max_shards"] = 1
    value["deadline_seconds"] = 1e8
    assert len(plan_workload(value)["shards"]) == 1


def test_no_io_construction_environment_or_input_mutation(monkeypatch):
    import socket
    import subprocess

    def forbidden(*_args, **_kwargs):
        raise AssertionError("forbidden side effect")

    value = spec()
    original = deepcopy(value)
    environment = dict(os.environ)
    source = Path(
        "benchmarks/_pipeline_qualification/qualification_schedule.py"
    ).read_text()
    imports = [
        n
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.Import | ast.ImportFrom)
    ]
    assert all(
        isinstance(n, ast.ImportFrom)
        and n.module
        in {"__future__", "collections", "collections.abc", "copy", "manifest"}
        for n in imports
    )
    monkeypatch.setattr("builtins.open", forbidden)
    monkeypatch.setattr(Path, "open", forbidden)
    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(os, "fork", forbidden)
    events = []
    plan = plan_workload(value, progress=events.append)
    supplied = reports(plan)
    saved = deepcopy(supplied)
    evidence = reconcile_results(value, supplied, progress=events.append)
    assert value == original and supplied == saved
    assert dict(os.environ) == environment
    assert evidence["owned_children"] == []
    assert sum(e["event"] == "reconciled" for e in events) == 48
    assert events[-1]["event"] == "reconciliation_finished"


def test_seed_hashes_and_unique_runner_registration():
    init_hash = "ce003877908a2b168dce955ad58decf6faf9585d8e196d50fe3bd179b20a76be"
    manifest_hash = "e4fc274d530c3a7af3b0267bb86372b6dc54c345ca03c18d55f73476635ddf2a"
    frozen = {"__init__.py": init_hash, "manifest.py": manifest_hash}
    for name, expected in frozen.items():
        path = Path("benchmarks/_pipeline_qualification") / name
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected
    runner = Path("scripts/run_test_suite.sh").read_text()
    entries = runner.split("TEST_FILES=(", 1)[1].split("\n)", 1)[0].splitlines()
    registered = [e.strip() for e in entries if e.strip()]
    assert len(registered) == len(set(registered))
    for name in ("wire_smoke", "schedule"):
        assert registered.count(f"tests/test_pipeline_qualification_{name}.py") == 1


def test_numeric_types_cannot_hide_identity_or_receipt_drift():
    value = spec()
    value["schema_receipt"]["schema_version"] = True
    with pytest.raises(EvidenceError, match="schema"):
        plan_workload(value)
    value = spec()
    rows = reports(plan_workload(value))
    rows[0]["units"][0]["unit"]["audio_seconds"] = 10.0
    with pytest.raises(EvidenceError, match="identity/count/timing"):
        reconcile_results(value, rows)


@pytest.mark.parametrize("key", ["load_seconds", "startup_seconds", "inference_rtf"])
@pytest.mark.parametrize("bad", [0, -1, True, None, float("inf")])
def test_invalid_estimate_excluded_before_any_unit_allocation(key, bad):
    value = spec()
    value["pilot"]["estimates"][0][key] = bad
    # Nonfinite input cannot be canonically rebound; validation still rejects it.
    if bad != float("inf"):
        rebind(value)
    events = []
    with pytest.raises(EvidenceError):
        plan_workload(value, progress=events.append)
    assert not events


def test_supplied_synthetic_times_cannot_fabricate_window_completion():
    value = spec()
    rows = reports(plan_workload(value))
    for row in rows:
        for unit in row["units"]:
            unit["reported_seconds"] *= 100000000
        row["reported_seconds"] = sum(u["reported_seconds"] for u in row["units"])
    result = reconcile_results(value, rows)
    assert result["harness_stage_a_status"] == "INCOMPLETE"
    assert result["synthetic_window_exceeded_shard_ids"]
    assert result["synthetic_deadline_reached"]
    assert result["completed_unit_count"] == result["requested_unit_count"]
    # Already supplied completion IDs stay visible even though budgets failed.
    assert not result["remaining_unit_ids"]


def test_truncated_resume_metadata_rejected():
    value = spec()
    saved = reconcile_results(value, [])
    saved.pop("cancelled")
    saved["evidence_digest"] = digest(
        {k: v for k, v in saved.items() if k != "evidence_digest"}
    )
    with pytest.raises(EvidenceError, match="missing required fields"):
        reconcile_results(value, [], resume=saved)

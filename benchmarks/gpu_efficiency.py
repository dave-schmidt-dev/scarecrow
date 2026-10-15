#!/usr/bin/env python3
"""Content-free resource comparison adapter; never executes a replay or device probe."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchmarks._pipeline_qualification.manifest import (
    EvidenceError,
    digest,
    number,
    require,
)
from benchmarks._pipeline_qualification.resources import device_cost
from benchmarks.live_summary_cadence import synthetic_workload

HASH_FIELDS = ("workload_hash", "model_hash", "config_hash", "summary_coverage_hash")
METRICS = ("energy_joules_per_work", "occupancy_percent_seconds_per_work")
TRIAL_FIELDS = {
    *HASH_FIELDS,
    "completed_work",
    "lost_work",
    "stt_lag_p95_seconds",
    "summary_age_p95_seconds",
    "warmup_seconds",
    "duration_seconds",
    "role",
    "execution_status",
    "device_samples",
    "owned_processes",
}


def trial_order(pairs: int = 3) -> list[str]:
    """Alternate pair order to expose drift rather than grouping candidates last."""
    require(type(pairs) is int and 3 <= pairs <= 100, "at least three paired trials")
    return [
        role
        for i in range(pairs)
        for role in (
            ("baseline", "candidate") if i % 2 == 0 else ("candidate", "baseline")
        )
    ]


def dry_plan(model_hash: str, config_hash: str, metric: str, pairs: int = 3) -> dict:
    """Freeze workload/config and primary metric before any owner-authorized run."""
    require(metric in METRICS, "primary metric")
    for value in (model_hash, config_hash):
        _hash(value)
    return {
        "schema_version": 1,
        "execution_status": "NOT_STARTED",
        "workload": synthetic_workload(),
        "model_hash": model_hash,
        "config_hash": config_hash,
        "primary_metric": metric,
        "warmup_seconds": 30,
        "trial_order": trial_order(pairs),
        "device_qualification": "pending owner-authorized Task 5.2",
    }


def _hash(value) -> None:
    require(
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdef" for c in value),
        "SHA256 identity",
    )


def validate_trial(trial: dict) -> None:
    """Reject text, unknown fields, incomplete work and invented process GPU data."""
    require(
        isinstance(trial, dict)
        and set(trial) in (TRIAL_FIELDS, TRIAL_FIELDS | {"runtime_identity_hash"}),
        "trial fields",
    )
    if "runtime_identity_hash" in trial:
        _hash(trial["runtime_identity_hash"])
    for field in HASH_FIELDS:
        _hash(trial[field])
    require(trial["execution_status"] == "COMPLETE", "incomplete trial")
    require(trial["role"] in {"baseline", "candidate"}, "trial role")
    require(
        type(trial["completed_work"]) is int and trial["completed_work"] > 0, "work"
    )
    require(type(trial["lost_work"]) is int and trial["lost_work"] >= 0, "loss")
    for key in (
        "warmup_seconds",
        "duration_seconds",
        "stt_lag_p95_seconds",
        "summary_age_p95_seconds",
    ):
        require(number(trial[key]) and trial[key] >= 0, key)
    require(
        trial["warmup_seconds"] >= 30 and trial["duration_seconds"] > 0,
        "warmup/duration",
    )
    require(isinstance(trial["owned_processes"], list), "owned processes")
    pids = set()
    for process in trial["owned_processes"]:
        require(
            set(process) == {"pid", "scope", "rss_bytes", "cpu_seconds"},
            "process fields",
        )
        require(
            type(process["pid"]) is int
            and process["pid"] > 0
            and process["pid"] not in pids,
            "owned PID",
        )
        pids.add(process["pid"])
        require(process["scope"] == "owned_pid", "process scope")
        for key in ("rss_bytes", "cpu_seconds"):
            require(
                process[key] is None or (number(process[key]) and process[key] >= 0),
                key,
            )


def compare(receipt: dict) -> dict:
    """Require >5% cost reduction in every pair with equal coverage and <=5% lag."""
    require(
        isinstance(receipt, dict)
        and set(receipt) == {"schema_version", "frozen_plan", "trials"},
        "comparison fields",
    )
    require(receipt["schema_version"] == 1, "schema version")
    plan = receipt["frozen_plan"]
    require(isinstance(plan, dict), "frozen plan")
    expected = dry_plan(
        plan["model_hash"],
        plan["config_hash"],
        plan["primary_metric"],
        len(receipt["trials"]) // 2,
    )
    require(plan == expected, "frozen plan drift")
    metric = plan["primary_metric"]
    require(metric in METRICS, "frozen primary metric")
    trials = receipt["trials"]
    require(isinstance(trials, list) and len(trials) % 2 == 0, "paired trials")
    order = trial_order(len(trials) // 2)
    identity = None
    costs = []
    for trial, role in zip(trials, order, strict=True):
        validate_trial(trial)
        require(trial["role"] == role, "alternating order")
        require(
            all(trial[f] == plan[f] for f in ("model_hash", "config_hash"))
            and all(
                trial[f] == plan["workload"][f]
                for f in ("workload_hash", "completed_work", "summary_coverage_hash")
            ),
            "frozen identity drift",
        )
        key = (
            tuple(trial[f] for f in (*HASH_FIELDS, "completed_work")),
            trial.get("runtime_identity_hash"),
        )
        if identity is None:
            identity = key
        require(key == identity, "workload/model/config/coverage drift")
        costs.append(
            device_cost(
                trial["device_samples"],
                metric,
                trial["duration_seconds"],
                trial["completed_work"],
            )
        )
    passed = []
    for i in range(0, len(trials), 2):
        b, c = (i, i + 1) if trials[i]["role"] == "baseline" else (i + 1, i)
        base, candidate = trials[b], trials[c]
        passed.append(
            costs[b]["value"] is not None
            and costs[c]["value"] is not None
            and costs[b]["value"] > 0
            and costs[c]["value"] < costs[b]["value"] * 0.95
            and candidate["lost_work"] == base["lost_work"]
            and all(
                candidate[k] <= base[k] * 1.05
                for k in ("stt_lag_p95_seconds", "summary_age_p95_seconds")
            )
        )
    return {
        "decision": "candidate" if all(passed) else "retain_baseline",
        "primary_metric": metric,
        "paired_passes": passed,
        "costs": costs,
        "scope": "system_wide_device; owned_pid CPU/RSS separate",
    }


def select_schedule_policy(
    baseline_receipt: dict | None, candidates: list[dict]
) -> dict:
    """Evaluate finished paired receipts without applying any runtime policy.

    A missing measured baseline, missing runtime identity, unavailable device
    cost or noncomparable candidate retains BASELINE. Each candidate changes
    exactly one existing duty/cadence setting; comparison reuses the sole 5.1
    receipt validator and every-pair gain/latency/loss gates.
    """
    from scarecrow.live_summary import (
        DUTY_FACTOR,
        REFRESH_INTERVAL_SECONDS,
        WORD_TRIGGER,
    )

    baseline_policy = {
        "duty_factor": DUTY_FACTOR,
        "refresh_interval_seconds": REFRESH_INTERVAL_SECONDS,
        "word_trigger": WORD_TRIGGER,
    }
    fallback = {
        "selected_policy": "BASELINE",
        "policy": baseline_policy,
        "eligible_candidate_count": 0,
        "applied": False,
        "reason": "missing_or_unqualified_baseline",
    }
    try:
        baseline = compare(baseline_receipt)
        plan = baseline_receipt["frozen_plan"]
        trials = baseline_receipt["trials"]
        runtime = trials[0].get("runtime_identity_hash")
        require(runtime is not None, "missing measured runtime identity")
        require(
            all(t.get("runtime_identity_hash") == runtime for t in trials),
            "runtime drift",
        )
        require(
            all(
                c["available"] and c["value"] is not None and c["value"] > 0
                for c in baseline["costs"]
            ),
            "unavailable baseline cost",
        )
        require(
            isinstance(candidates, list) and len(candidates) <= 32, "candidate count"
        )
    except (EvidenceError, KeyError, TypeError, ValueError):
        return fallback
    eligible = []
    for candidate in candidates:
        try:
            require(
                isinstance(candidate, dict) and set(candidate) == {"policy", "receipt"},
                "candidate fields",
            )
            policy = candidate["policy"]
            require(
                isinstance(policy, dict) and set(policy) == set(baseline_policy),
                "policy fields",
            )
            require(all(number(v) and v > 0 for v in policy.values()), "policy values")
            require(type(policy["word_trigger"]) is int, "word trigger")
            require(
                sum(policy[k] != baseline_policy[k] for k in policy) == 1,
                "one duty/cadence setting at a time",
            )
            receipt = candidate["receipt"]
            require(
                receipt["frozen_plan"] == plan, "baseline/model/config/workload drift"
            )
            require(
                all(
                    t.get("runtime_identity_hash") == runtime for t in receipt["trials"]
                ),
                "candidate runtime drift",
            )
            result = compare(receipt)
            require(result["decision"] == "candidate", "no qualified repeated gain")
            costs = [
                cost["value"]
                for cost, trial in zip(result["costs"], receipt["trials"], strict=True)
                if trial["role"] == "candidate"
            ]
            tie = tuple(policy[key] for key in sorted(baseline_policy))
            eligible.append((median(costs), tie, dict(policy)))
        except (EvidenceError, KeyError, TypeError, ValueError):
            continue
    if not eligible:
        return {**fallback, "reason": "no_comparable_repeated_gain"}
    cost, _tie, policy = min(eligible, key=lambda item: (item[0], item[1]))
    return {
        "selected_policy": "CANDIDATE",
        "policy": policy,
        "eligible_candidate_count": len(eligible),
        "applied": False,
        "primary_metric": plan["primary_metric"],
        "median_device_cost": cost,
        "reason": "qualified_paired_receipt_only",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    dry = sub.add_parser("dry-run")
    dry.add_argument("--model-hash", required=True)
    dry.add_argument("--config-hash", required=True)
    dry.add_argument("--metric", choices=METRICS, required=True)
    dry.add_argument("--pairs", type=int, default=3)
    check = sub.add_parser("compare")
    check.add_argument("receipt", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "dry-run":
            result = dry_plan(
                args.model_hash, args.config_hash, args.metric, args.pairs
            )
        else:
            require(args.receipt.stat().st_size <= 1024 * 1024, "receipt byte limit")
            result = compare(json.loads(args.receipt.read_text()))
        print(json.dumps(result))
        return 0
    except (EvidenceError, OSError, ValueError, TypeError, KeyError):
        print("Invalid or unavailable content-free receipt", file=sys.stderr)
        return 2


def trial_from_replay(
    plan: dict,
    result: dict,
    *,
    role: str,
    warmup_seconds: float,
    duration_seconds: float,
    device_samples: list,
    owned_processes: list,
) -> dict:
    """Adapt the sole cadence replay's observed receipt; never infer completion.

    The caller must separately freeze/verify model/config bytes and provide the
    owner-authorized post-warmup resource window. This adapter executes no work.
    """
    if device_samples or "measurement_status" in result:
        require(
            result.get("measurement_status") == "COMPLETE", "measurement unavailable"
        )
        identity = result.get("runtime_identity", {})
        require(
            all(
                identity.get(key) == plan[key] for key in ("model_hash", "config_hash")
            ),
            "runtime/model identity drift",
        )
        require(
            all(
                supplied == result.get(key)
                for key, supplied in (
                    ("warmup_seconds", warmup_seconds),
                    ("duration_seconds", duration_seconds),
                    ("device_samples", device_samples),
                    ("owned_processes", owned_processes),
                )
            ),
            "supplied resource boundary differs from observed replay",
        )
        require(
            warmup_seconds
            == result["t0_monotonic_seconds"] - result["ready_monotonic_seconds"]
            and warmup_seconds >= 30,
            "observed warmup incomplete",
        )
        require(
            result["tf_monotonic_seconds"] - result["t0_monotonic_seconds"]
            == duration_seconds,
            "observed duration drift",
        )
    require(result.get("cadence_status") == "COMPLETE", "unqualified cadence replay")
    cadence = result.get("cadence_receipt")
    require(isinstance(cadence, dict), "missing actual cadence receipt")
    require(
        all(
            cadence.get(f) == plan["workload"][f]
            for f in ("workload_hash", "completed_work", "summary_coverage_hash")
        ),
        "actual cadence/frozen workload drift",
    )
    trial = {
        **cadence,
        "model_hash": plan["model_hash"],
        "config_hash": plan["config_hash"],
        "role": role,
        "warmup_seconds": warmup_seconds,
        "duration_seconds": duration_seconds,
        "execution_status": "COMPLETE",
        "device_samples": device_samples,
        "owned_processes": owned_processes,
    }
    if result.get("measurement_status") == "COMPLETE":
        trial["runtime_identity_hash"] = digest(result["runtime_identity"])
    validate_trial(trial)
    return trial


if __name__ == "__main__":
    sys.exit(main())

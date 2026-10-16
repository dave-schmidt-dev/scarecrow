#!/usr/bin/env python3
"""Content-free comparison and owner-authorized adapter to the sole cadence replay."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import uuid
from fractions import Fraction
from pathlib import Path
from statistics import median
from types import SimpleNamespace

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
        and TRIAL_FIELDS
        <= set(trial)
        <= TRIAL_FIELDS | {"runtime_identity_hash", "device_timestamp_semantics"},
        "trial fields",
    )
    require(
        trial.get("device_timestamp_semantics", "instantaneous")
        in {
            "instantaneous",
            "interval_end_average",
            "interval_start_average",
            "triggered_interval_bounds",
        },
        "device timestamp semantics",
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
            trial.get("device_timestamp_semantics", "instantaneous"),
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
                trial.get("device_timestamp_semantics", "instantaneous"),
            )
        )
    passed = []
    for i in range(0, len(trials), 2):
        b, c = (i, i + 1) if trials[i]["role"] == "baseline" else (i + 1, i)
        base, candidate = trials[b], trials[c]
        passed.append(
            costs[b].get("lower_bound", costs[b]["value"]) is not None
            and costs[c].get("upper_bound", costs[c]["value"]) is not None
            and costs[b].get("lower_bound", costs[b]["value"]) > 0
            and costs[c].get("upper_bound", costs[c]["value"])
            < (
                Fraction(costs[b]["lower_bound"]) * 95 / 100
                if "lower_bound" in costs[b]
                else costs[b]["value"] * 0.95
            )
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
                c["available"]
                and c.get("lower_bound", c["value"]) is not None
                and c.get("lower_bound", c["value"]) > 0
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
                cost.get("upper_bound", cost["value"])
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


class PassiveIdentityProbe:
    """Read supported cached metadata only; configured names cannot prove identity."""

    def __init__(self, model_hash, config_hash, model_id, status=None, verify=None):
        self.base = dict(model_hash=model_hash, config_hash=config_hash)
        self.model_id = model_id
        self.verify = verify or (lambda: None)
        if status is None:
            from speech_stack.client import status as supported_status

            status = supported_status
        self.status = status

    def capability(self):
        self.verify()
        return self.status(timeout=2.0).get("runtime_provenance_schema") == 1

    def __call__(self):
        self.verify()
        snapshot = self.status(timeout=2.0)
        require(snapshot.get("runtime_provenance_schema") == 1, "identity capability")
        runtime = snapshot.get("runtime_provenance")
        require(
            isinstance(runtime, dict) and runtime.get("schema_version") == 1,
            "actual loaded STT identity unavailable",
        )
        require(
            type(runtime.get("worker_pid")) is int
            and runtime["worker_pid"] > 0
            and isinstance(runtime.get("worker_instance"), str)
            and len(runtime["worker_instance"]) == 32,
            "actual worker provenance",
        )
        records = [
            r for r in runtime.get("stt", []) if r.get("model_id") == self.model_id
        ]
        require(len(records) == 1, "selected loaded STT unavailable")
        value = records[0].get("provenance", {})
        require(
            value.get("schema_version") == 1
            and value.get("identity_kind") == "resolved_artifact_provenance"
            and value.get("weight_sha256") is None,
            "actual artifact provenance",
        )
        artifacts, backend = value.get("artifacts", {}), value.get("backend", {})
        for name in ("config", "weight"):
            row = artifacts.get(name, {})
            require(
                isinstance(row.get("resolved_path"), str)
                and all(
                    type(row.get(k)) is int and row[k] > 0
                    for k in ("size_bytes", "mtime_ns", "inode")
                ),
                "artifact stamp",
            )
        _hash(artifacts["config"].get("sha256"))
        require(
            backend.get("implementation") == "parakeet_mlx"
            and all(
                isinstance(backend.get(k), str) and backend[k]
                for k in ("distribution_version", "mlx_version")
            ),
            "backend provenance",
        )
        for key in ("module_sha256", "loader_sha256", "wrapper_sha256"):
            _hash(backend.get(key))
        return {
            **self.base,
            "stt_model_hash": digest(artifacts),
            "stt_backend_hash": digest(backend),
            "stt_worker_identity": digest(
                {k: runtime[k] for k in ("worker_pid", "worker_instance")}
            ),
        }


def measure(args):
    """Execute existing replay only after explicit setup; never start a collector.

    The pin reuses previously verified GGUF bytes, with a current stat bound to
    this run. STT hashes fingerprint actual provenance, not weight-byte SHA256.
    Identical-policy roles are a no-gain control; this applies no optimization.
    """
    from benchmarks import live_summary_cadence as cadence
    from benchmarks._pipeline_qualification.resources import (
        MeasurementWindow,
        NulPlistDeviceProbe,
    )
    from scarecrow.config import Config

    require(
        os.environ.get("SCARECROW_GPU_COLLECTION_AUTHORIZED") == "1",
        "explicit measurement authority unavailable",
    )
    for path in (args.model_pin, args.device_schema):
        require(path.stat().st_size <= 1024 * 1024, "setup byte limit")
    pin = json.loads(args.model_pin.read_text())["existing_assets_metadata_verified"]
    schema = json.loads(args.device_schema.read_text())
    # Validate schema before constructing a status client or loading any model.
    NulPlistDeviceProbe(lambda: b"", schema=schema)
    model = Path(pin["path"]).resolve()
    _hash(pin["sha256"])
    require(
        all(
            type(pin.get(k)) is int and pin[k] > 0
            for k in ("size_bytes", "mtime_ns", "inode")
        ),
        "historical verification stamp unavailable",
    )
    stamp = model.stat()
    require(
        (stamp.st_size, stamp.st_mtime_ns, stamp.st_ino)
        == (pin["size_bytes"], pin["mtime_ns"], pin["inode"]),
        "historical GGUF pin drift",
    )
    require(not cadence.app_recording(), "ScarecrowMac is running")
    cfg = Config()
    frozen = {
        "workload": synthetic_workload(),
        "policy": "unchanged_defaults",
        "chunk": 6.0,
        "speed": 1.0,
        "stt_model_id": cfg.PARAKEET_MODEL,
        "model_stat": [stamp.st_size, stamp.st_mtime_ns, stamp.st_ino],
        "device_schema_digest": digest(schema),
    }
    # Bounded source bytes bind effective defaults and adapter code, not environment secrets.
    import hashlib

    source_paths = [
        Path(cadence.__file__),
        Path(__file__),
        Path(sys.modules[Config.__module__].__file__),
    ]
    source_paths += [
        cadence.PROJECT_ROOT / "scarecrow" / name
        for name in (
            "live_summary.py",
            "live_summary_scheduling.py",
            "live_summary_requests.py",
            "live_summary_child.py",
        )
    ]
    source_paths.append(Path(__file__).parent / "_pipeline_qualification/resources.py")
    source_paths.append(
        Path(__file__).parent / "_pipeline_qualification/device_probe.py"
    )

    def source_hashes():
        hashes = {}
        for path in source_paths:
            require(
                path.stat().st_size <= 1024 * 1024, "configuration source byte limit"
            )
            hashes[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        return hashes

    frozen["sources"] = source_hashes()
    plan = dry_plan(pin["sha256"], digest(frozen), args.metric, args.pairs)

    def verify_static():
        current = model.stat()
        require(
            (current.st_size, current.st_mtime_ns, current.st_ino)
            == (stamp.st_size, stamp.st_mtime_ns, stamp.st_ino),
            "selected GGUF stat drift",
        )
        require(source_hashes() == frozen["sources"], "configuration source drift")

    probe = PassiveIdentityProbe(
        plan["model_hash"],
        plan["config_hash"],
        cfg.PARAKEET_MODEL,
        verify=verify_static,
    )
    initial = dict(
        probe.base, stt_model_hash=None, stt_backend_hash=None, stt_worker_identity=None
    )
    scratch = descriptor = scratch_stamp = None
    receipt = dict(schema_version=1, frozen_plan=plan, trials=[])
    output = {
        "status": "INCOMPLETE",
        "receipt": receipt,
        "metadata": {
            "frozen_configuration": frozen,
            "device_schema": schema,
            "device_schema_digest": digest(schema),
            "policy": "unchanged_defaults_no_gain_control",
            "weight_pin_rescanned": False,
            "cleanup_errors": [],
        },
    }
    metadata = output["metadata"]
    scratch_id = "scarecrow-gpu-" + uuid.uuid4().hex
    base = Path(os.environ.get("TMPDIR", ""))
    require(base.is_absolute(), "absolute TMPDIR required")
    owned_root = base.resolve() / scratch_id
    try:
        descriptor = os.open(args.device_stream, os.O_RDONLY | os.O_NONBLOCK)

        def read_chunk():
            try:
                return os.read(descriptor, 65536)
            except BlockingIOError:
                return b""

        device = NulPlistDeviceProbe(
            read_chunk,
            schema=schema,
            progress=lambda: print("waiting for producer sample", file=sys.stderr),
        )
        metadata["device_clock_calibrations"] = device.calibrations
        raw = subprocess.check_output(
            [str(Path.home() / ".agent/bin/scratch-dir"), "gpu"],
            text=True,
            env={
                **os.environ,
                "TMPDIR": str(base.resolve()),
                "AGENT_SCRATCH_ID": scratch_id,
            },
        ).strip()
        candidate = Path(raw)
        require(
            bool(raw)
            and candidate.is_absolute()
            and not candidate.is_symlink()
            and candidate.parent == owned_root
            and candidate.resolve() == candidate
            and candidate.name.startswith("gpu.")
            and len(candidate.name) > 4
            and candidate.is_dir()
            and candidate.stat().st_uid == os.getuid(),
            "invalid owned scratch child",
        )
        scratch, scratch_stamp = candidate, candidate.stat()
        replay_args = SimpleNamespace(
            chunk=6.0, speed=1.0, synthetic=True, summary_timeout=60.0
        )
        pcm = cadence.generated_pcm(plan["workload"])
        identity = None
        for index, role in enumerate(plan["trial_order"]):
            verify_static()
            window = MeasurementWindow(
                model_path=model,
                expected_identity=initial,
                identity_probe=probe,
                device_probe=device,
            )
            result = cadence.replay(
                f"{index}-{role}", model, pcm, replay_args, scratch, measurement=window
            )
            trial = trial_from_replay(
                plan,
                result,
                role=role,
                **{
                    k: result[k]
                    for k in (
                        "warmup_seconds",
                        "duration_seconds",
                        "device_samples",
                        "owned_processes",
                    )
                },
            )
            receipt["trials"].append(trial)
            current = trial.get("runtime_identity_hash")
            require(
                identity is None or current == identity,
                "cross-trial runtime identity drift",
            )
            identity = current
        output["comparison"] = compare(receipt)
        output["status"] = "COMPLETE"
    except (
        EvidenceError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RuntimeError,
    ) as exc:
        output["status"] = "FAILED"
        output["failure_reason"] = (
            str(exc) if isinstance(exc, EvidenceError) else type(exc).__name__
        )
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                metadata["cleanup_errors"].append("device descriptor close failed")
        if scratch is not None:
            try:
                require(
                    not scratch.is_symlink()
                    and scratch.resolve() == scratch
                    and scratch.parent == owned_root
                    and scratch.stat().st_ino == scratch_stamp.st_ino,
                    "owned scratch changed before cleanup",
                )
                shutil.rmtree(scratch)
            except (OSError, EvidenceError):
                metadata["cleanup_errors"].append("owned scratch cleanup failed")
    return output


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
    run = sub.add_parser("measure")
    run.add_argument("--model-pin", type=Path, required=True)
    run.add_argument("--device-schema", type=Path, required=True)
    run.add_argument("--device-stream", type=Path, required=True)
    run.add_argument("--metric", choices=METRICS, required=True)
    run.add_argument("--pairs", type=int, default=3)
    args = parser.parse_args()
    try:
        if args.command == "dry-run":
            result = dry_plan(
                args.model_hash, args.config_hash, args.metric, args.pairs
            )
        elif args.command == "measure":
            result = measure(args)
        else:
            require(args.receipt.stat().st_size <= 1024 * 1024, "receipt byte limit")
            payload = json.loads(args.receipt.read_text())
            result = compare(payload.get("receipt", payload))
        print(json.dumps(result))
        return 2 if result.get("status") == "FAILED" else 0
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
    if "device_timestamp_semantics" in result:
        trial["device_timestamp_semantics"] = result["device_timestamp_semantics"]
    validate_trial(trial)
    return trial


if __name__ == "__main__":
    sys.exit(main())

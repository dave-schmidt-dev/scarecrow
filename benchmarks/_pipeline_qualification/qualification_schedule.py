"""Pure Task32.1 PREP scheduling and synthetic evidence accounting.

No producer API, model execution, process creation, or qualification receipt.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from copy import deepcopy

from .manifest import (
    digest,
    fields,
    hash_value,
    integer,
    number,
    require,
    schema_receipt,
    self_bound,
    text,
)

MAX_TARGETS = 16
MAX_RECORDINGS = 64
MAX_SHARDS = 8192
WARM_PASSES = 5
COLD_SLOTS = 3
MISSING_RECEIPTS = (
    "owner_actual_host_execution_authority",
    "asset_license_and_readiness",
    "Task32.0_actual_smoke",
    "Voices3.2_isolated_worker",
    "Voices5.1_durable_clock_producer",
    "owner_frozen_actual_recipes",
    "actual_runtime_identity",
    "actual_window_deadline",
    "actual_resource_lease",
    "actual_model_process_cold_and_run_receipts",
    "actual_quality_target_measurements",
)
Progress = Callable[[dict], None]


def _object(value: object, keys: tuple[str, ...], label: str) -> None:
    fields(value, keys, label)
    require(set(value) == set(keys), f"{label}: unsupported fields/real claims")


def _positive(value: object, label: str, maximum: float = 1e9) -> None:
    require(number(value) and 0 < value <= maximum, f"{label}: finite positive bound")


def _rows(rows: object, partition: str) -> None:
    require(
        isinstance(rows, list) and 1 <= len(rows) <= MAX_RECORDINGS, "corpus row bound"
    )
    for row in rows:
        _object(
            row,
            (
                "synthetic",
                "partition",
                "recording_id",
                "source_id",
                "source_digest",
                "stratum_id",
                "duration_seconds",
            ),
            "row",
        )
        require(
            row["synthetic"] is True and row["partition"] == partition,
            "synthetic partition",
        )
        for key in ("recording_id", "source_id", "stratum_id"):
            require(text(row[key]), f"row {key}")
        require(hash_value(row["source_digest"]), "source digest")
        _positive(row["duration_seconds"], "duration_seconds", 86400)
    for key in ("recording_id", "source_id", "source_digest"):
        require(len({r[key] for r in rows}) == len(rows), f"duplicate {key}")


def _orders(target_ids: list[str], supplied: object) -> list[list[str]]:
    orders = supplied
    if orders is None:
        orders = [
            target_ids[i % len(target_ids) :] + target_ids[: i % len(target_ids)]
            for i in range(WARM_PASSES)
        ]
    require(isinstance(orders, list) and len(orders) == WARM_PASSES, "five warm orders")
    for order in orders:
        require(isinstance(order, list) and all(text(t) for t in order), "order types")
        require(
            len(order) == len(target_ids) and set(order) == set(target_ids),
            "order permutation",
        )
    for target in target_ids:
        positions = Counter(order.index(target) for order in orders)
        counts = [positions[p] for p in range(len(target_ids))]
        require(max(counts) - min(counts) <= 1, "position imbalance exceeds one")
    return deepcopy(orders)


def _validate(spec: dict) -> tuple[list[list[str]], dict]:
    _object(
        spec,
        (
            "synthetic",
            "schema_receipt",
            "snapshot",
            "snapshot_hash",
            "corpus",
            "corpus_hash",
            "targets",
            "recipe_hash",
            "pilot",
            "pilot_hash",
            "warm_orders",
            "window_seconds",
            "deadline_seconds",
            "max_shards",
        ),
        "spec",
    )
    require(spec["synthetic"] is True, "PREP accepts synthetic=True only")
    require(
        digest(spec["schema_receipt"]) == digest(schema_receipt()),
        "frozen schema receipt drift",
    )
    _object(spec["snapshot"], ("snapshot_id", "revision", "digest"), "snapshot")
    for key in ("snapshot_id", "revision"):
        require(text(spec["snapshot"][key]), f"snapshot {key}")
    require(hash_value(spec["snapshot"]["digest"]), "snapshot digest")
    _rows(spec["corpus"], "held_out")
    targets = spec["targets"]
    require(
        isinstance(targets, list) and 1 <= len(targets) <= MAX_TARGETS, "target bound"
    )
    for target in targets:
        _object(
            target,
            (
                "target_id",
                "model_id",
                "model_revision",
                "model_digest",
                "device_id",
                "device_revision",
                "device_digest",
            ),
            "target",
        )
        for key, value in target.items():
            require(
                hash_value(value)
                if key.endswith("digest")
                else text(value) and value != "unknown",
                f"target {key}",
            )
    ids = [t["target_id"] for t in targets]
    require(len(set(ids)) == len(ids), "duplicate target")
    for key in ("window_seconds", "deadline_seconds"):
        _positive(spec[key], key)
    require(
        integer(spec["max_shards"], 1) and spec["max_shards"] <= MAX_SHARDS,
        "shard bound",
    )
    estimates = {}
    pilot = spec["pilot"]
    if pilot is not None:
        _object(pilot, ("synthetic", "source", "materials", "estimates"), "pilot")
        require(
            pilot["synthetic"] is True
            and pilot["source"] == "provided_synthetic_estimate",
            "pilot source",
        )
        _rows(pilot["materials"], "calibration")
        for key in ("recording_id", "source_id", "source_digest"):
            require(
                not (
                    {r[key] for r in spec["corpus"]}
                    & {r[key] for r in pilot["materials"]}
                ),
                f"calibration leakage: {key}",
            )
        rows = pilot["estimates"]
        require(
            isinstance(rows, list) and len(rows) <= len(ids), "pilot estimate bound"
        )
        for row in rows:
            _object(
                row,
                (
                    "target_id",
                    "load_seconds",
                    "startup_seconds",
                    "inference_rtf",
                    "time_unit",
                    "rtf_unit",
                ),
                "estimate",
            )
            require(
                row["target_id"] in ids and row["target_id"] not in estimates,
                "pilot target",
            )
            require(
                row["time_unit"] == "seconds"
                and row["rtf_unit"] == "seconds_per_audio_second",
                "pilot units",
            )
            for key in ("load_seconds", "startup_seconds", "inference_rtf"):
                _positive(row[key], key, 1e6)
            estimates[row["target_id"]] = row
    for value_key, hash_key in (
        ("snapshot", "snapshot_hash"),
        ("corpus", "corpus_hash"),
        ("targets", "recipe_hash"),
        ("pilot", "pilot_hash"),
    ):
        require(
            hash_value(spec[hash_key]) and spec[hash_key] == digest(spec[value_key]),
            f"{hash_key}: drift",
        )
    return _orders(ids, spec["warm_orders"]), estimates


def _status(stage: str) -> dict:
    return {
        "synthetic": True,
        "provenance": "synthetic_evidence_accounting",
        "status": "UNQUALIFIED",
        "runtime_qualification_status": "UNQUALIFIED",
        "harness_stage_a_status": stage,
        "scope": "Task32.1-prep_synthetic_evidence_only",
        "schema_receipt": schema_receipt(),
        "actualqualification_missing_receipts": list(MISSING_RECEIPTS),
        "owned_children": [],
        "quality_target_status": "UNQUALIFIED",
    }


def _emit(progress: Progress | None, event: dict) -> None:
    if progress is not None:
        progress(deepcopy(event))


def plan_workload(spec: dict, *, progress: Progress | None = None) -> dict:
    """Bind every required synthetic unit; pack whole units without execution.

    Load and startup costs are charged once per target/pass or cold slot, on its
    first recording. Missing pilots retain null estimates and unscheduled units.
    Callbacks run after each bounded unit; no waits, children or writes are owned.
    """
    orders, estimates = _validate(spec)
    spec = deepcopy(spec)
    estimates = deepcopy(estimates)
    binding = digest({"spec": spec, "selected_warm_orders": orders})
    units = []
    sessions = [("warm", f"warm-{p + 1}", order) for p, order in enumerate(orders)]
    sessions += [
        ("cold", f"cold-{c + 1}", [t["target_id"] for t in spec["targets"]])
        for c in range(COLD_SLOTS)
    ]
    for kind, pass_id, order in sessions:
        for target_id in order:
            cold_slot = (
                digest([binding, target_id, pass_id]) if kind == "cold" else None
            )
            for index, row in enumerate(spec["corpus"]):
                estimate = estimates.get(target_id)
                seconds = None
                if estimate is not None:
                    seconds = row["duration_seconds"] * estimate["inference_rtf"]
                    if index == 0:
                        seconds += (
                            estimate["load_seconds"] + estimate["startup_seconds"]
                        )
                    _positive(seconds, "unit estimate", 1e15)
                unit = {
                    "binding_digest": binding,
                    "target_id": target_id,
                    "kind": kind,
                    "pass_id": pass_id,
                    "planned_cold_slot_id": cold_slot,
                    "recording_id": row["recording_id"],
                    "stratum_id": row["stratum_id"],
                    "source_digest": row["source_digest"],
                    "audio_seconds": row["duration_seconds"],
                    "estimated_seconds": seconds,
                    "estimate_source": "provided_synthetic_estimate"
                    if estimate
                    else None,
                    "time_unit": "seconds",
                }
                unit["unit_id"] = digest(unit)
                units.append(unit)
                _emit(progress, {"event": "planned", "unit_id": unit["unit_id"]})
    shards, unscheduled = [], []
    total, current = 0.0, None
    for unit in units:
        seconds = unit["estimated_seconds"]
        reason = None
        if seconds is None:
            reason = f"provide calibration-only synthetic pilot for {unit['target_id']}"
        elif seconds > spec["window_seconds"]:
            reason = "whole unit exceeds window_seconds"
        elif total + seconds > spec["deadline_seconds"]:
            reason = "fixed deadline budget exhausted"
        elif (
            current is None
            or current["estimated_seconds"] + seconds > spec["window_seconds"]
        ):
            if len(shards) == spec["max_shards"]:
                reason = "max_shards budget exhausted"
            else:
                current = {
                    "binding_digest": binding,
                    "unit_ids": [],
                    "estimated_seconds": 0.0,
                }
                shards.append(current)
        if reason:
            unscheduled.append({"unit_id": unit["unit_id"], "reason": reason})
        else:
            current["unit_ids"].append(unit["unit_id"])
            current["estimated_seconds"] += seconds
            total += seconds
    for shard in shards:
        shard["shard_id"] = digest(shard)
    known = sum(
        u["estimated_seconds"] for u in units if u["estimated_seconds"] is not None
    )
    plan = {
        **_status("INCOMPLETE" if unscheduled else "COMPLETE"),
        "binding_digest": binding,
        "spec": spec,
        "selected_warm_orders": orders,
        "target_order_hash": digest(orders),
        "units": units,
        "shards": shards,
        "requested_unit_count": len(units),
        "warm_unit_count": len(spec["targets"]) * WARM_PASSES * len(spec["corpus"]),
        "cold_unit_count": len(spec["targets"]) * COLD_SLOTS * len(spec["corpus"]),
        "requested_audio_seconds": sum(u["audio_seconds"] for u in units),
        "known_estimated_seconds": known,
        "total_estimated_seconds": known
        if all(u["estimated_seconds"] is not None for u in units)
        else None,
        "scheduled_estimated_seconds": total,
        "unscheduled_remaining": unscheduled,
        "unscheduled_unit_ids": [u["unit_id"] for u in unscheduled],
        "time_unit": "seconds",
        "cold_slots_are_labels_only": True,
    }
    plan["plan_digest"] = digest(plan)
    _emit(progress, {"event": "plan_finished", "stage": plan["harness_stage_a_status"]})
    return plan


def reconcile_results(
    spec: dict,
    results: list[dict],
    *,
    resume: dict | None = None,
    cancelled: bool = False,
    elapsed_seconds: float = 0,
    progress: Progress | None = None,
) -> dict:
    """Validate synthetic shard reports exactly once, retaining incomplete work.

    Resume revalidates saved reports against a freshly reconstructed plan. Reports
    attest only synthetic arithmetic; planned cold identities are never PIDs.
    """
    require(type(cancelled) is bool, "cancelled flag")
    require(number(elapsed_seconds) and 0 <= elapsed_seconds <= 1e9, "elapsed seconds")
    plan = plan_workload(spec, progress=progress)
    spec = plan["spec"]
    require(
        isinstance(results, list) and len(results) <= MAX_SHARDS, "result shard bound"
    )
    results = deepcopy(results)
    if resume is not None:
        fields(
            resume,
            (
                "evidence_digest",
                "binding_digest",
                "shard_results",
                "cancelled",
                "elapsed_seconds",
            ),
            "resume",
        )
        require(
            isinstance(resume["shard_results"], list)
            and len(resume["shard_results"]) <= MAX_SHARDS,
            "resume shard bound",
        )
        resume = deepcopy(resume)
        self_bound(resume, "evidence_digest")
        require(
            resume["binding_digest"] == plan["binding_digest"], "stale resume binding"
        )
        # Recompute every count/status too: a valid self-hash is not acceptance.
        saved = reconcile_results(
            spec,
            resume["shard_results"],
            cancelled=resume["cancelled"],
            elapsed_seconds=resume["elapsed_seconds"],
        )
        require(digest(saved) == digest(resume), "resume accounting drift")
        results = deepcopy(resume["shard_results"]) + results
    require(len(results) <= MAX_SHARDS, "combined shard bound")
    shards = {s["shard_id"]: s for s in plan["shards"]}
    units = {u["unit_id"]: u for u in plan["units"]}
    seen_shards, completed = set(), set()
    cold_identities = {}
    failed = False
    reported_seconds = 0.0
    exceeded_windows = []
    for result in results:
        _object(
            result,
            (
                "synthetic",
                "provenance",
                "binding_digest",
                "shard_id",
                "harness_stage_a_status",
                "units",
                "reported_seconds",
                "time_unit",
            ),
            "shard result",
        )
        require(
            result["synthetic"] is True and result["provenance"] == "synthetic_report",
            "real result claim",
        )
        require(
            result["binding_digest"] == plan["binding_digest"], "stale result binding"
        )
        sid = result["shard_id"]
        require(
            text(sid) and sid in shards and sid not in seen_shards,
            "missing/stale/duplicate shard identity",
        )
        seen_shards.add(sid)
        state = result["harness_stage_a_status"]
        require(state in ("COMPLETE", "INCOMPLETE", "FAILED"), "result state")
        require(result["time_unit"] == "seconds", "result time unit")
        require(
            number(result["reported_seconds"]) and result["reported_seconds"] >= 0,
            "result timing",
        )
        rows = result["units"]
        require(
            isinstance(rows, list) and len(rows) <= len(shards[sid]["unit_ids"]),
            "result count",
        )
        shard_seconds = 0.0
        for row in rows:
            _object(
                row,
                ("synthetic", "provenance", "unit", "reported_seconds", "time_unit"),
                "unit result",
            )
            require(
                row["synthetic"] is True and row["provenance"] == "synthetic_report",
                "real unit claim",
            )
            require(row["time_unit"] == "seconds", "unit time unit")
            _positive(row["reported_seconds"], "reported_seconds", 1e15)
            fields(row["unit"], ("unit_id",), "reported unit")
            uid = row["unit"]["unit_id"]
            require(
                text(uid)
                and uid in units
                and uid in shards[sid]["unit_ids"]
                and uid not in completed,
                "stale/duplicate unit",
            )
            require(
                digest(row["unit"]) == digest(units[uid]),
                "unit identity/count/timing drift",
            )
            unit = units[uid]
            if unit["kind"] == "cold":
                slot = unit["planned_cold_slot_id"]
                identity = (unit["target_id"], unit["pass_id"])
                require(
                    slot not in cold_identities or cold_identities[slot] == identity,
                    "repeated coldslot identity",
                )
                cold_identities[slot] = identity
            completed.add(uid)
            shard_seconds += row["reported_seconds"]
            _emit(progress, {"event": "reconciled", "unit_id": uid})
        require(
            abs(shard_seconds - result["reported_seconds"]) <= 1e-9,
            "shard timing inconsistency",
        )
        if state == "COMPLETE":
            require(
                {r["unit"]["unit_id"] for r in rows} == set(shards[sid]["unit_ids"]),
                "incomplete shard claims COMPLETE",
            )
        failed |= state == "FAILED"
        reported_seconds += shard_seconds
        if shard_seconds > spec["window_seconds"]:
            exceeded_windows.append(sid)
    remaining = [u["unit_id"] for u in plan["units"] if u["unit_id"] not in completed]
    remaining_shards = [
        s["shard_id"] for s in plan["shards"] if not set(s["unit_ids"]) <= completed
    ]
    stage = "FAILED" if failed else "INCOMPLETE"
    if (
        not remaining
        and not remaining_shards
        and not cancelled
        and elapsed_seconds < spec["deadline_seconds"]
        and reported_seconds <= spec["deadline_seconds"]
        and not exceeded_windows
        and all(r["harness_stage_a_status"] == "COMPLETE" for r in results)
    ):
        stage = "COMPLETE"
    coverage = []
    for target in spec["targets"]:
        for stratum in sorted({r["stratum_id"] for r in spec["corpus"]}):
            for kind in ("warm", "cold"):
                subset = [
                    u
                    for u in plan["units"]
                    if u["target_id"] == target["target_id"]
                    and u["stratum_id"] == stratum
                    and u["kind"] == kind
                ]
                coverage.append(
                    {
                        "target_id": target["target_id"],
                        "stratum_id": stratum,
                        "kind": kind,
                        "expected": len(subset),
                        "completed": sum(u["unit_id"] in completed for u in subset),
                    }
                )
    evidence = {
        **_status(stage),
        "binding_digest": plan["binding_digest"],
        "plan_digest": plan["plan_digest"],
        "shard_results": results,
        "completed_unit_ids": sorted(completed),
        "remaining_unit_ids": remaining,
        "remaining_shard_ids": remaining_shards,
        "missing_shard_ids": sorted(set(shards) - seen_shards),
        "unscheduled_remaining": plan["unscheduled_remaining"],
        "requested_unit_count": len(units),
        "completed_unit_count": len(completed),
        "completed_warm_count": sum(units[u]["kind"] == "warm" for u in completed),
        "completed_cold_count": sum(units[u]["kind"] == "cold" for u in completed),
        "stratum_coverage": coverage,
        "reported_seconds": reported_seconds,
        "synthetic_window_exceeded_shard_ids": exceeded_windows,
        "synthetic_deadline_reached": elapsed_seconds >= spec["deadline_seconds"]
        or reported_seconds > spec["deadline_seconds"],
        "time_unit": "seconds",
        "cancelled": cancelled,
        "elapsed_seconds": elapsed_seconds,
        "cold_slots_are_labels_only": True,
    }
    evidence["evidence_digest"] = digest(evidence)
    _emit(progress, {"event": "reconciliation_finished", "stage": stage})
    return evidence

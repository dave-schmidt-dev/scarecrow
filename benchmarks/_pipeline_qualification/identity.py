"""Fake-only identity experiments; no reference admission or runtime construction."""

from __future__ import annotations

import copy

from .manifest import (
    EvidenceError,
    compatible,
    digest,
    fields,
    integer,
    number,
    require,
    schema_receipt,
    text,
    validate_excerpt,
    validate_span_map,
)
from .metrics import cosine

IDENTITY_FIELDS = (
    "original_id",
    "source_id",
    "run_id",
    "turn_id",
    "revision",
    "evidence_id",
)


def stage_a_receipt(spec: dict) -> dict:
    """Bind a fake harness report without asserting dependency/phase acceptance."""
    receipt = {
        "task": "Task31.3 Stage A",
        "scope": "harness-only synthetic evidence",
        "input_digest": digest(spec),
        "schema_receipt": schema_receipt(),
        "runtime_qualification_status": "UNQUALIFIED",
        "predecessor_acceptance": "pending",
        "phase_acceptance": "pending",
    }
    receipt["receipt_digest"] = digest(receipt)
    return receipt


def validate_event(row: dict) -> None:
    """Require original identity and frozen exact provenance without guessing."""
    fields(row, (*IDENTITY_FIELDS, "clock", "span_map", "excerpt"), "event")
    require(
        all(
            text(row[k]) and row[k] != "unknown"
            for k in IDENTITY_FIELDS
            if k != "revision"
        ),
        "event IDs",
    )
    require(integer(row["revision"]), "event revision")
    validate_span_map(row["span_map"])
    require(row["clock"] in row["span_map"]["spans"], "clock absent from spans")
    validate_excerpt(row["excerpt"], row["clock"])
    require(row["source_id"] == row["clock"]["audio_asset_id"], "source ID drift")


def identity_ids(row: dict) -> dict:
    """Copy all original IDs into each shadow decision or restore event."""
    return {k: row[k] for k in IDENTITY_FIELDS}


def _validate_vectors(rows: list, compatibility: dict) -> None:
    require(isinstance(rows, list) and len(rows) <= 1000, "bounded vector rows")
    seen = set()
    for row in rows:
        validate_event(row)
        fields(row, ("vector", "compatibility", "partition"), "vector event")
        require(row["evidence_id"] not in seen, "duplicate evidence ID")
        seen.add(row["evidence_id"])
        require(compatible(row["compatibility"], compatibility), "vector compatibility")
        require(
            compatible(row["excerpt"]["compatibility"], compatibility),
            "excerpt compatibility",
        )
        require(row["partition"] in ("calibration", "held_out"), "vector partition")
        cosine(row["vector"], row["vector"], compatibility)


def _retain(rows: list[dict], policy: int | str, compatibility: dict) -> list[dict]:
    ordered = sorted(rows, key=lambda r: r["evidence_id"])
    if policy != "diverse":
        return ordered[:policy]
    # Farthest-first, vector-only selection. Gold labels never select references.
    selected = ordered[:1]
    remaining = ordered[1:]
    while remaining and len(selected) < 5:
        following = min(
            remaining,
            key=lambda r: (
                max(cosine(r["vector"], s["vector"], compatibility) for s in selected),
                r["evidence_id"],
            ),
        )
        selected.append(following)
        remaining.remove(following)
    return selected


def _decision(query: dict, references: list[dict], policy: dict, retention) -> dict:
    compatibility = policy["compatibility"]
    people = sorted({r["speaker_id"] for r in references})
    scores = []
    retained = []
    for person in people:
        selected = _retain(
            [r for r in references if r["speaker_id"] == person],
            retention,
            compatibility,
        )
        retained.extend(r["evidence_id"] for r in selected)
        scores.append(
            (
                max(
                    cosine(query["vector"], r["vector"], compatibility)
                    for r in selected
                ),
                person,
            )
        )
    scores.sort(key=lambda s: (-s[0], s[1]))
    best = scores[0][0] if scores else None
    margin = best - scores[1][0] if len(scores) > 1 else None
    tied = len(scores) > 1 and abs(margin) <= 1e-12
    accepted = (
        bool(scores)
        and not tied
        and best >= policy["threshold"]
        and (margin is None or margin >= policy["margin"])
    )
    return {
        **identity_ids(query),
        "suggested_person": scores[0][1] if accepted else None,
        "reason": "tie_unknown" if tied else "suggestion" if accepted else "unknown",
        "score": best,
        "margin": margin,
        "retained_evidence_ids": retained,
        "source_visible": True,
        "enrolled": False,
    }


def _counts(queries: list[dict], decisions: list[dict]) -> dict:
    known = wrong = recalled = rejected = unknown = unknown_named = 0
    for query, decision in zip(queries, decisions, strict=True):
        gold, predicted = query["gold_person"], decision["suggested_person"]
        if gold is None:
            unknown += 1
            unknown_named += predicted is not None
        else:
            known += 1
            wrong += predicted is not None and predicted != gold
            recalled += predicted == gold
            rejected += predicted is None
    return {
        "wrong_person": {"numerator": wrong, "denominator": known},
        "unknown_person_named": {"numerator": unknown_named, "denominator": unknown},
        "unknown_rejection": {
            "numerator": unknown - unknown_named,
            "denominator": unknown,
        },
        "known_recall": {"numerator": recalled, "denominator": known},
        "rejected_known": {"numerator": rejected, "denominator": known},
    }


def score_identity(spec: dict) -> dict:
    """Score explicit fake vectors and calibration policies without store writes."""
    try:
        fields(
            spec,
            (
                "synthetic",
                "compatibility",
                "expected_compatibility",
                "references",
                "queries",
                "policies",
            ),
            "identity",
        )
        require(spec["synthetic"] is True, "identity harness requires synthetic input")
        compatibility = spec["compatibility"]
        require(
            compatible(compatibility, spec["expected_compatibility"]),
            "model/tuple mismatch",
        )
        references, queries = spec["references"], spec["queries"]
        _validate_vectors(references, compatibility)
        _validate_vectors(queries, compatibility)
        for row in references:
            fields(row, ("speaker_id", "reference_state"), "reference")
            require(text(row["speaker_id"]), "reference speaker")
            require(row["partition"] == "calibration", "calibration-only references")
            require(
                row["reference_state"] in ("fake_calibrated", "pending_confirmed"),
                "reference state",
            )
        for row in queries:
            fields(row, ("gold_person",), "query")
            require(
                row["gold_person"] is None or text(row["gold_person"]),
                "explicit gold person",
            )
        for key in ("evidence_id", "original_id"):
            require(
                not ({r[key] for r in references} & {q[key] for q in queries}),
                "reference/query reuse",
            )
        source_recordings = {}
        for row in references + queries:
            for key, token in (
                ("source_id", row["source_id"]),
                ("source_digest", row["excerpt"]["source_digest"]),
            ):
                identity = (key, token)
                recording = row["excerpt"]["recording_id"]
                require(
                    identity not in source_recordings
                    or source_recordings[identity] == recording,
                    "conflicting source recording identities",
                )
                source_recordings[identity] = recording
        calibration = [q for q in queries if q["partition"] == "calibration"]
        held_out = [q for q in queries if q["partition"] == "held_out"]
        for key in ("recording_id", "source_digest", "pcm_digest"):
            require(
                not (
                    {q["excerpt"][key] for q in calibration + references}
                    & {q["excerpt"][key] for q in held_out}
                ),
                "cross-partition leakage",
            )
        for field, container in (
            ("source_id", None),
            ("original_id", None),
            (("run_id", "turn_id"), None),
            ("artifact_id", "excerpt"),
        ):

            def token(row, field=field, container=container):
                source = row[container] if container else row
                if isinstance(field, tuple):
                    return tuple(source[name] for name in field)
                return source[field]

            require(
                not (
                    {token(row) for row in calibration + references}
                    & {token(row) for row in held_out}
                ),
                "cross-partition identity leakage",
            )
        eligible = [r for r in references if r["reference_state"] == "fake_calibrated"]
        require(
            isinstance(spec["policies"], list) and 1 <= len(spec["policies"]) <= 100,
            "bounded policies",
        )
        snapshots = []
        for policy in spec["policies"]:
            fields(policy, ("compatibility", "threshold", "margin"), "policy")
            require(
                compatible(compatibility, policy["compatibility"]),
                "threshold tuple mismatch",
            )
            require(
                number(policy["threshold"]) and -1 <= policy["threshold"] <= 1,
                "threshold",
            )
            require(number(policy["margin"]) and 0 <= policy["margin"] <= 2, "margin")
            for retention in (1, 3, 5, 10, "diverse"):
                decisions = [
                    _decision(q, eligible, policy, retention) for q in calibration
                ]
                snapshot = {
                    "partition": "calibration",
                    "retention": retention,
                    "policy": copy.deepcopy(policy),
                    "decisions": decisions,
                    "counts": _counts(calibration, decisions),
                    "scope": "fake-vector temporary in-memory store only",
                }
                snapshot["snapshot_digest"] = digest(snapshot)
                snapshots.append(snapshot)
        # Held-out reporting uses the first explicitly frozen policy and limit five.
        # No calibration/held-out gold is used to choose a policy or identity mapping.
        decisions = [_decision(q, eligible, spec["policies"][0], 5) for q in held_out]
        return {
            "status": "UNQUALIFIED",
            "harness_stage_a_status": "COMPLETE",
            "stage_a_receipt": stage_a_receipt(spec),
            "runtime_qualification_status": "UNQUALIFIED",
            "scope": "harness-only synthetic identity arithmetic",
            "schema_receipt": schema_receipt(),
            "decisions": decisions,
            "counts": _counts(held_out, decisions),
            "calibration_snapshots": snapshots,
            "excluded_pending_evidence_ids": [
                r["evidence_id"]
                for r in references
                if r["reference_state"] == "pending_confirmed"
            ],
            "production_reference_limit": 5,
        }
    except (EvidenceError, ValueError, TypeError, KeyError, OverflowError) as exc:
        return {
            "status": "UNQUALIFIED",
            "harness_stage_a_status": "REJECTED",
            "runtime_qualification_status": "UNQUALIFIED",
            "reason": str(exc),
        }

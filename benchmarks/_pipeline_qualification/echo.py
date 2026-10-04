"""Visible fake echo decisions and unavailable real-producer binding gates."""

from __future__ import annotations

from .identity import identity_ids, stage_a_receipt, validate_event
from .manifest import (
    EvidenceError,
    compatible,
    fields,
    hash_value,
    number,
    require,
    schema_receipt,
    self_bound,
    text,
)
from .metrics import cosine

FACTORS = (
    "deliberate_repeat",
    "person",
    "overlap",
    "gain",
    "delay_seconds",
    "excluded_mic",
    "channel_layout",
    "routing_revision",
    "far_reference",
)
RECEIPTS = {
    "excerpt": ("Voices3.2 exact excerpt", "Voices5.1 source clock"),
    "generation": (
        "Voices3.2 exact excerpt",
        "Voices5.1 source clock",
        "Task32.0 actual smoke",
    ),
    "matching": (
        "Voices3.2 exact excerpt",
        "Voices5.1 source clock",
        "Task32.0 actual smoke",
        "Task32.1 candidate-bound calibration/held-out",
    ),
}


def validate_stage_b(
    expected: dict, receipts: dict | None = None, *, boundary="matching"
) -> dict:
    """Refuse real binding before processing; supplied JSON cannot prove acceptance.

    No actual producer receipt APIs or authoritative acceptance verifier exist in
    this candidate. Structural checks detect drift, but have no qualifying path.
    The envelope below is benchmark input, never an invented producer interface.
    """
    required = RECEIPTS.get(boundary) if isinstance(boundary, str) else None
    result = {
        "status": "UNQUALIFIED",
        "runtime_qualification_status": "UNQUALIFIED",
        "execution_status": "NOT_STARTED",
        "processed_inputs": 0,
        "scope": "Stage B fail-closed receipt validation only",
    }
    if required is None:
        return {**result, "reason": "unknown Stage B boundary"}
    try:
        receipts = {} if receipts is None else receipts
        require(isinstance(receipts, dict), "receipt collection must be an object")
        missing = [name for name in required if name not in receipts]
        if missing:
            return {
                **result,
                "missing_receipts": missing,
                "reason": "accepted producer/runtime receipts absent",
            }
        fields(
            expected,
            (
                "candidate_digest",
                "runtime_digest",
                "calibration_digest",
                "compatibility",
                "event",
                "playback_buffer_digest",
                "embedding_buffer_digest",
                "receipt_hashes",
            ),
            "frozen Stage B binding",
        )
        validate_event(expected["event"])
        compatibility = expected["compatibility"]
        require(
            compatible(compatibility, expected["event"]["excerpt"]["compatibility"]),
            "expected extraction/compatibility mismatch",
        )
        require(
            compatibility["extraction_kind"] == "exact_excerpt",
            "legacy centroids cannot enroll excerpt evidence",
        )
        for key in (
            "candidate_digest",
            "runtime_digest",
            "calibration_digest",
            "playback_buffer_digest",
            "embedding_buffer_digest",
        ):
            require(hash_value(expected[key]), f"unresolved {key}")
        require(
            expected["playback_buffer_digest"]
            == expected["embedding_buffer_digest"]
            == expected["event"]["excerpt"]["pcm_digest"],
            "canonical buffer digest mismatch",
        )
        for name in required:
            receipt = receipts[name]
            fields(
                receipt, ("receipt_digest", "accepted", "synthetic", "binding"), name
            )
            self_bound(receipt, "receipt_digest")
            require(
                receipt["accepted"] is True and receipt["synthetic"] is False,
                f"{name}: unqualified/fake receipt",
            )
            require(
                isinstance(expected["receipt_hashes"], dict)
                and expected["receipt_hashes"].get(name) == receipt["receipt_digest"],
                f"{name}: frozen receipt hash mismatch",
            )
            binding = receipt["binding"]
            # Exact entire frozen event comparison binds ordered spans, clocks,
            # gaps, epochs, audio/rate/channel/resampling/config and all IDs.
            for key in (
                "candidate_digest",
                "runtime_digest",
                "calibration_digest",
                "event",
                "playback_buffer_digest",
                "embedding_buffer_digest",
            ):
                require(
                    isinstance(binding, dict) and binding.get(key) == expected[key],
                    f"{name}: {key} mismatch",
                )
            require(
                compatible(binding.get("compatibility"), compatibility),
                f"{name}: compatibility mismatch",
            )
        return {
            **result,
            "missing_receipts": [
                "authoritative producer receipt API/acceptance verifier unavailable"
            ],
            "reason": "metadata equality cannot establish accepted runtime evidence",
        }
    except (EvidenceError, ValueError, TypeError, KeyError, OverflowError) as exc:
        return {**result, "reason": str(exc)}


def _factors(value: dict) -> None:
    fields(value, FACTORS, "causal factors")
    for key in ("deliberate_repeat", "overlap", "excluded_mic"):
        require(type(value[key]) is bool, f"factor {key}")
    require(
        text(value["person"]) and value["person"] != "unknown",
        "explicit person provenance",
    )
    require(number(value["gain"]) and value["gain"] > 0, "gain")
    require(
        number(value["delay_seconds"]) and 0 <= value["delay_seconds"] <= 10, "delay"
    )
    require(
        value["far_reference"] in ("available", "missing", "unknown"), "far reference"
    )
    require(text(value["routing_revision"]), "route provenance")
    channels = value["channel_layout"]
    require(
        isinstance(channels, list)
        and bool(channels)
        and all(text(c) for c in channels)
        and len(set(channels)) == len(channels),
        "channel provenance",
    )


def score_echo(spec: dict) -> dict:
    """Score causal fake pairs without hiding text, restoring stores or enrolling."""
    try:
        fields(
            spec,
            ("synthetic", "compatibility", "expected_compatibility", "pairs"),
            "echo",
        )
        require(spec["synthetic"] is True, "echo harness requires synthetic input")
        compatibility = spec["compatibility"]
        require(
            compatible(compatibility, spec["expected_compatibility"]),
            "model/tuple mismatch",
        )
        require(
            isinstance(spec["pairs"], list) and 1 <= len(spec["pairs"]) <= 1000,
            "bounded pairs",
        )
        decisions, seen = [], set()
        duplicate_total = duplicate_hits = repeat_total = repeat_hits = 0
        for pair in spec["pairs"]:
            fields(pair, ("pair_id", "factor", "baseline", "variant"), "causal pair")
            require(
                text(pair["pair_id"]) and pair["pair_id"] not in seen, "unique pair ID"
            )
            seen.add(pair["pair_id"])
            require(pair["factor"] in FACTORS, "one named causal factor")
            baseline, variant = pair["baseline"], pair["variant"]
            for event in (baseline, variant):
                validate_event(event)
                fields(
                    event,
                    ("vector", "compatibility", "factors", "gold_duplicate"),
                    "echo event",
                )
                require(
                    compatible(event["compatibility"], compatibility),
                    "event tuple mismatch",
                )
                require(
                    compatible(event["excerpt"]["compatibility"], compatibility),
                    "excerpt tuple mismatch",
                )
                cosine(event["vector"], event["vector"], compatibility)
                _factors(event["factors"])
                require(
                    type(event["gold_duplicate"]) is bool, "explicit duplicate gold"
                )
                require(
                    event["factors"]["channel_layout"]
                    == event["clock"]["channel_layout"]
                    and event["factors"]["routing_revision"]
                    == event["clock"]["routing_revision"],
                    "factor clock provenance drift",
                )
            changed = [
                k for k in FACTORS if baseline["factors"][k] != variant["factors"][k]
            ]
            require(
                changed == [pair["factor"]], "causal pair must vary exactly one factor"
            )
            # No other payload may change except mechanically bound channel/route
            # metadata and explicit gold annotations; fixtures keep original IDs.
            left, right = dict(baseline), dict(variant)
            for value in (left, right):
                for key in ("factors", "gold_duplicate"):
                    value.pop(key)
            if pair["factor"] in ("channel_layout", "routing_revision"):
                import copy

                left, right = copy.deepcopy(left), copy.deepcopy(right)
                for value in (left, right):
                    for clock in [value["clock"], *value["span_map"]["spans"]]:
                        clock.pop(pair["factor"], None)
                    value["span_map"].pop("digest")
                    value["excerpt"].pop("excerpt_digest")
                    if pair["factor"] == "channel_layout":
                        value["excerpt"].pop("channel_layout")
            require(left == right, "causal pair payload drift")
            a, b = baseline["factors"], variant["factors"]
            # Only supplied synthetic person provenance is used, never gold.
            shadow = (
                a["person"] == b["person"]
                and not b["deliberate_repeat"]
                and not b["overlap"]
                and not b["excluded_mic"]
                and a["channel_layout"] == b["channel_layout"]
                and a["routing_revision"] == b["routing_revision"]
                and a["far_reference"] == b["far_reference"] == "available"
                and cosine(baseline["vector"], variant["vector"], compatibility) >= 0.99
            )
            duplicate_total += variant["gold_duplicate"]
            duplicate_hits += shadow and variant["gold_duplicate"]
            repeat_total += b["deliberate_repeat"]
            repeat_hits += shadow and b["deliberate_repeat"]
            decisions.append(
                {
                    **identity_ids(variant),
                    "pair_id": pair["pair_id"],
                    "shadow_duplicate": shadow,
                    "accepted_deletion": False,
                    "source_visible": True,
                    "enrolled": False,
                    "reason": "far reference unavailable; retain candidate"
                    if b["far_reference"] != "available"
                    else "synthetic shadow only",
                    "restore_event": {
                        **identity_ids(variant),
                        "restored_evidence_id": variant["evidence_id"],
                        "scope": "fixture-only",
                    },
                }
            )
        return {
            "status": "UNQUALIFIED",
            "harness_stage_a_status": "COMPLETE",
            "stage_a_receipt": stage_a_receipt(spec),
            "runtime_qualification_status": "UNQUALIFIED",
            "scope": "harness-only fake echo arithmetic",
            "schema_receipt": schema_receipt(),
            "decisions": decisions,
            "counts": {
                "duplicate_recall": {
                    "numerator": duplicate_hits,
                    "denominator": duplicate_total,
                },
                "repetition_false_duplicate": {
                    "numerator": repeat_hits,
                    "denominator": repeat_total,
                },
                "accepted_deletions": {"numerator": 0, "denominator": len(decisions)},
            },
        }
    except (EvidenceError, ValueError, TypeError, KeyError, OverflowError) as exc:
        return {
            "status": "UNQUALIFIED",
            "harness_stage_a_status": "REJECTED",
            "runtime_qualification_status": "UNQUALIFIED",
            "reason": str(exc),
        }

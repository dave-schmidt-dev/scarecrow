"""Task31.3 fake-only arithmetic and unqualified receipt boundary regressions."""

from __future__ import annotations

import copy
import json
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks._pipeline_qualification.echo import (
    FACTORS,
    score_echo,
    validate_stage_b,
)
from benchmarks._pipeline_qualification.identity import score_identity
from benchmarks._pipeline_qualification.manifest import SCHEMA_HASH, digest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = runpy.run_path(str(ROOT / "tests/test_pipeline_qualification_metrics.py"))


def event(index=0):
    original = FIXTURES["entry"](index)
    return {
        "original_id": f"original-{index}",
        "source_id": original["source_id"],
        "run_id": "fake-run",
        "turn_id": f"turn-{index}",
        "revision": 1,
        "evidence_id": f"evidence-{index}",
        "clock": original["clock"],
        "span_map": original["span_map"],
        "excerpt": original["excerpt"],
        "vector": [1.0, 0.0],
        "compatibility": FIXTURES["compatibility"](),
        "partition": "calibration",
    }


def identity_spec():
    references = []
    for index in range(12):
        row = event(index)
        row.update(speaker_id="Alice", reference_state="fake_calibrated")
        references.append(row)
    bob = event(12)
    bob.update(speaker_id="Bob", reference_state="fake_calibrated", vector=[0.0, 1.0])
    references.append(bob)
    queries = []
    for index, gold, vector, partition in (
        (20, "Alice", [1.0, 0.0], "held_out"),
        (21, "Bob", [1.0, 0.0], "held_out"),
        (22, None, [1.0, 0.0], "held_out"),
        (23, None, [-1.0, 0.0], "held_out"),
        (24, "Alice", [-1.0, 0.0], "held_out"),
        (25, "Alice", [1.0, 0.0], "calibration"),
    ):
        row = event(index)
        row.update(gold_person=gold, vector=vector, partition=partition)
        queries.append(row)
    compatibility = FIXTURES["compatibility"]()
    return {
        "synthetic": True,
        "compatibility": compatibility,
        "expected_compatibility": copy.deepcopy(compatibility),
        "references": references,
        "queries": queries,
        "policies": [
            {
                "compatibility": copy.deepcopy(compatibility),
                "threshold": 0.7,
                "margin": 0.1,
            }
        ],
    }


def test_distinct_counts_retention_calibration_only_and_no_mutation():
    spec = identity_spec()
    before = copy.deepcopy(spec)
    result = score_identity(spec)
    assert result["harness_stage_a_status"] == "COMPLETE", result
    assert result["status"] == result["runtime_qualification_status"] == "UNQUALIFIED"
    assert result["counts"] == {
        "wrong_person": {"numerator": 1, "denominator": 3},
        "unknown_person_named": {"numerator": 1, "denominator": 2},
        "unknown_rejection": {"numerator": 1, "denominator": 2},
        "known_recall": {"numerator": 1, "denominator": 3},
        "rejected_known": {"numerator": 1, "denominator": 3},
    }
    snapshots = result["calibration_snapshots"]
    assert [s["retention"] for s in snapshots] == [1, 3, 5, 10, "diverse"]
    for snapshot, count in zip(snapshots, [2, 4, 6, 11, 6], strict=True):
        assert snapshot["partition"] == "calibration"
        assert len(snapshot["decisions"]) == 1
        assert len(snapshot["decisions"][0]["retained_evidence_ids"]) == count
        assert snapshot["snapshot_digest"] == digest(
            {k: v for k, v in snapshot.items() if k != "snapshot_digest"}
        )
    assert result["production_reference_limit"] == 5
    for row, decision in zip(spec["queries"][:5], result["decisions"], strict=True):
        for key in (
            "original_id",
            "source_id",
            "run_id",
            "turn_id",
            "revision",
            "evidence_id",
        ):
            assert row[key] == decision[key]
        assert decision["source_visible"] and not decision["enrolled"]
    assert before == spec


def test_ties_unknown_without_gold_informed_names_and_pending_excluded():
    spec = identity_spec()
    spec["references"][-1]["vector"] = [1.0, 0.0]
    result = score_identity(spec)
    assert all(d["suggested_person"] is None for d in result["decisions"])
    assert result["decisions"][0]["reason"] == "tie_unknown"
    for row in spec["queries"]:
        row["gold_person"] = "Bob"
    assert score_identity(spec)["decisions"] == result["decisions"]
    spec["references"][-1]["reference_state"] = "pending_confirmed"
    result = score_identity(spec)
    assert result["decisions"][0]["suggested_person"] == "Alice"
    assert result["excluded_pending_evidence_ids"] == ["evidence-12"]
    assert all(
        "evidence-12" not in d["retained_evidence_ids"] for d in result["decisions"]
    )


@pytest.mark.parametrize("field", FIXTURES["compatibility"]().keys())
@pytest.mark.parametrize("location", ["expected_compatibility", "policy", "reference"])
def test_exact_compatibility_rejects_every_component(field, location):
    spec = identity_spec()
    target = spec["expected_compatibility"]
    if location == "policy":
        target = spec["policies"][0]["compatibility"]
    elif location == "reference":
        target = spec["references"][0]["compatibility"]
    target[field] = (
        3
        if field == "dimension"
        else "legacy_centroid"
        if field == "extraction_kind"
        else "different"
    )
    result = score_identity(spec)
    assert result["harness_stage_a_status"] == "REJECTED"
    assert result["status"] == "UNQUALIFIED"


@pytest.mark.parametrize(
    "change",
    [
        "missing_id",
        "clock_gap",
        "pending_unknown",
        "held_out_reference",
        "leakage",
        "nan",
        "missing_gold",
    ],
)
def test_identity_provenance_and_partition_gaps_fail_closed(change):
    spec = identity_spec()
    if change == "missing_id":
        del spec["queries"][0]["original_id"]
    elif change == "clock_gap":
        spec["queries"][0]["span_map"]["spans"] = []
    elif change == "pending_unknown":
        spec["references"][0]["reference_state"] = "accepted"
    elif change == "held_out_reference":
        spec["references"][0]["partition"] = "held_out"
    elif change == "leakage":
        spec["queries"][0]["excerpt"]["pcm_digest"] = spec["references"][0]["excerpt"][
            "pcm_digest"
        ]
    elif change == "nan":
        spec["queries"][0]["extra"] = float("nan")
    else:
        del spec["queries"][0]["gold_person"]
    assert score_identity(spec)["harness_stage_a_status"] == "REJECTED"


def echo_spec():
    compatibility = FIXTURES["compatibility"]()
    pairs = []
    changes = {
        "deliberate_repeat": True,
        "person": "Bob",
        "overlap": True,
        "gain": 0.5,
        "delay_seconds": 0.2,
        "excluded_mic": True,
        "channel_layout": ["R", "L"],
        "routing_revision": "fake-route-2",
        "far_reference": "missing",
    }
    for index, factor in enumerate(FACTORS):
        baseline = event(index)
        baseline.update(
            factors=dict(
                deliberate_repeat=False,
                person="Alice",
                overlap=False,
                gain=1.0,
                delay_seconds=0.0,
                excluded_mic=False,
                channel_layout=["L", "R"],
                routing_revision="fake-route",
                far_reference="available",
            ),
            gold_duplicate=True,
        )
        baseline["clock"]["channel_layout"] = ["L", "R"]
        baseline["excerpt"]["channel_layout"] = ["L", "R"]
        baseline["excerpt"]["pages"][0]["byte_count"] = 240
        baseline["excerpt"] = FIXTURES["seal"](baseline["excerpt"], "excerpt_digest")
        baseline["span_map"]["digest"] = digest(baseline["span_map"]["spans"])
        variant = copy.deepcopy(baseline)
        variant["factors"][factor] = changes[factor]
        variant["gold_duplicate"] = factor in ("gain", "delay_seconds")
        if factor in ("channel_layout", "routing_revision"):
            variant["clock"][factor] = changes[factor]
            variant["span_map"]["digest"] = digest(variant["span_map"]["spans"])
            if factor == "channel_layout":
                variant["excerpt"][factor] = changes[factor]
                FIXTURES["seal"](variant["excerpt"], "excerpt_digest")
        pairs.append(
            dict(
                pair_id=f"pair-{index}",
                factor=factor,
                baseline=baseline,
                variant=variant,
            )
        )
    return dict(
        synthetic=True,
        compatibility=compatibility,
        expected_compatibility=copy.deepcopy(compatibility),
        pairs=pairs,
    )


def test_echo_causal_pairs_visible_restore_ids_and_repetition_counts():
    spec = echo_spec()
    before = copy.deepcopy(spec)
    result = score_echo(spec)
    assert result["harness_stage_a_status"] == "COMPLETE", result
    assert result["counts"] == {
        "duplicate_recall": {"numerator": 2, "denominator": 2},
        "repetition_false_duplicate": {"numerator": 0, "denominator": 1},
        "accepted_deletions": {"numerator": 0, "denominator": 9},
    }
    assert result["status"] == result["runtime_qualification_status"] == "UNQUALIFIED"
    for pair, decision in zip(spec["pairs"], result["decisions"], strict=True):
        assert (
            decision["restore_event"]["restored_evidence_id"]
            == pair["variant"]["evidence_id"]
        )
        assert decision["source_visible"] and not decision["accepted_deletion"]
        assert not decision["enrolled"]
    assert "retain candidate" in result["decisions"][-1]["reason"]
    assert not result["decisions"][-1]["shadow_duplicate"]
    assert before == spec


@pytest.mark.parametrize(
    "change",
    [
        "two_factors",
        "missing_factor",
        "unknown_person",
        "payload",
        "source",
        "epoch",
        "unknown_far",
    ],
)
def test_echo_rejects_provenance_gaps_and_multifactor_pairs(change):
    spec = echo_spec()
    row = spec["pairs"][0]["variant"]
    if change == "two_factors":
        row["factors"]["gain"] = 0.5
    elif change == "missing_factor":
        del row["factors"]["far_reference"]
    elif change == "unknown_person":
        row["factors"]["person"] = None
    elif change == "payload":
        row["vector"] = [0.0, 1.0]
    elif change == "source":
        row["source_id"] = "changed"
    elif change == "epoch":
        row["clock"]["clock_epoch_id"] = None
    else:
        spec["pairs"] = [spec["pairs"][-1]]
        spec["pairs"][0]["variant"]["factors"]["far_reference"] = "unknown"
        result = score_echo(spec)
        assert result["harness_stage_a_status"] == "COMPLETE"
        assert not result["decisions"][0]["shadow_duplicate"]
        return
    assert score_echo(spec)["harness_stage_a_status"] == "REJECTED"


def binding_fixture(boundary="matching"):
    from benchmarks._pipeline_qualification.echo import RECEIPTS

    row = event()
    expected = {
        "candidate_digest": digest("fake-candidate"),
        "runtime_digest": digest("fake-runtime"),
        "calibration_digest": digest("fake-calibration"),
        "compatibility": FIXTURES["compatibility"](),
        "event": row,
        "playback_buffer_digest": row["excerpt"]["pcm_digest"],
        "embedding_buffer_digest": row["excerpt"]["pcm_digest"],
        "receipt_hashes": {},
    }
    receipts = {}
    for name in RECEIPTS[boundary]:
        # Adversarial supplied metadata claims accepted; it is never runtime proof.
        receipt = dict(
            accepted=True,
            synthetic=False,
            binding=copy.deepcopy(
                {k: v for k, v in expected.items() if k != "receipt_hashes"}
            ),
        )
        FIXTURES["seal"](receipt, "receipt_digest")
        receipts[name] = receipt
        expected["receipt_hashes"][name] = receipt["receipt_digest"]
    return expected, receipts


@pytest.mark.parametrize(
    "boundary,missing", [("excerpt", 2), ("generation", 3), ("matching", 4)]
)
def test_stage_b_missing_receipts_early_precise_and_no_fake_promotion(
    boundary, missing
):
    result = validate_stage_b({}, boundary=boundary)
    assert len(result["missing_receipts"]) == missing
    assert result["execution_status"] == "NOT_STARTED"
    assert result["processed_inputs"] == 0
    expected, receipts = binding_fixture(boundary)
    result = validate_stage_b(expected, receipts, boundary=boundary)
    assert result["status"] == "UNQUALIFIED"
    assert "acceptance verifier" in result["missing_receipts"][0]
    name = next(iter(receipts))
    receipts[name]["synthetic"] = True
    FIXTURES["seal"](receipts[name], "receipt_digest")
    expected["receipt_hashes"][name] = receipts[name]["receipt_digest"]
    assert (
        "unqualified/fake"
        in validate_stage_b(expected, receipts, boundary=boundary)["reason"]
    )


@pytest.mark.parametrize(
    "field",
    [
        "candidate_digest",
        "runtime_digest",
        "calibration_digest",
        "event",
        "playback_buffer_digest",
        "embedding_buffer_digest",
        "compatibility",
    ],
)
def test_stage_b_exact_frozen_binding_rejects_drift(field):
    expected, receipts = binding_fixture()
    name = next(iter(receipts))
    receipt = receipts[name]
    receipt["binding"][field] = (
        {} if field in ("event", "compatibility") else digest("changed")
    )
    FIXTURES["seal"](receipt, "receipt_digest")
    expected["receipt_hashes"][name] = receipt["receipt_digest"]
    result = validate_stage_b(expected, receipts)
    assert "mismatch" in result["reason"]
    assert result["processed_inputs"] == 0


def test_stage_b_hash_and_legacy_centroid_fail_closed():
    expected, receipts = binding_fixture()
    expected["receipt_hashes"][next(iter(receipts))] = digest("stale")
    assert "hash mismatch" in validate_stage_b(expected, receipts)["reason"]
    receipts[next(iter(receipts))]["binding"]["candidate_digest"] = digest("tampered")
    assert "drift" in validate_stage_b(expected, receipts)["reason"]
    assert validate_stage_b({}, boundary="restore")["status"] == "UNQUALIFIED"


def test_cli_harness_exits_separately_from_runtime_and_runner_registration(tmp_path):
    assert (
        SCHEMA_HASH
        == "62afa42c937398cfe97cfa929bbc7cc2c57819f5a5ba4d97ce2789c7b61bf85e"
    )
    runner = (ROOT / "scripts/run_test_suite.sh").read_text()
    files = runner.split("TEST_FILES=(\n", 1)[1].split("\n)", 1)[0].splitlines()
    registrations = [line.strip() for line in files if line.strip()]
    assert len(registrations) == len(set(registrations))
    assert (
        registrations.count("tests/test_pipeline_qualification_identity_echo.py") == 1
    )
    assert runner.count("  tests/test_pipeline_qualification_identity_echo.py\n") == 1
    for command, value, code in (
        ("identity", identity_spec(), 0),
        ("echo", echo_spec(), 0),
        ("stage-b", {}, 2),
    ):
        path = tmp_path / f"{command}.json"
        output = tmp_path / f"{command}-result.json"
        path.write_text(json.dumps(value))
        run = subprocess.run(
            [
                sys.executable,
                str(ROOT / "benchmarks/pipeline_qualification.py"),
                command,
                str(path),
                "--output",
                str(output),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert run.returncode == code, run.stderr + run.stdout
        result = json.loads(run.stdout)
        assert result == json.loads(output.read_text())
        assert result["status"] == "UNQUALIFIED"
        if command != "stage-b":
            receipt = result["stage_a_receipt"]
            assert receipt["input_digest"] == digest(value)
            assert (
                receipt["phase_acceptance"]
                == receipt["predecessor_acceptance"]
                == "pending"
            )
            assert receipt["scope"] == "harness-only synthetic evidence"
            assert receipt["receipt_digest"] == digest(
                {k: v for k, v in receipt.items() if k != "receipt_digest"}
            )
        assert result["schema_receipt"]["schema_hash"] == SCHEMA_HASH


def test_harness_has_no_neural_network_store_or_environment_side_effects():
    probe = """
import sys, os
sys.dont_write_bytecode = True
before = dict(os.environ)
def audit(event, args):
    if event.startswith('socket.'):
        raise AssertionError('network attempt')
    if event == 'open' and isinstance(args[0], str):
        mode = args[1]
        if isinstance(mode, str) and any(c in mode for c in 'wax+'):
            raise AssertionError('write attempt')
sys.addaudithook(audit)
from benchmarks._pipeline_qualification.identity import score_identity
from benchmarks._pipeline_qualification.echo import score_echo, validate_stage_b
assert score_identity({})['status'] == 'UNQUALIFIED'
assert score_echo({})['status'] == 'UNQUALIFIED'
assert validate_stage_b({})['processed_inputs'] == 0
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


@pytest.mark.parametrize(
    "key",
    [
        "archive_sample_start",
        "sample_rate",
        "channel_layout",
        "clock_epoch_id",
        "capture_generation",
        "routing_revision",
        "aec_revision",
        "config_digest",
        "source",
        "audio_asset_id",
    ],
)
def test_stage_b_clock_channel_epoch_audio_config_drift_rejected(key):
    expected, receipts = binding_fixture()
    name = next(iter(receipts))
    receipt = receipts[name]
    clock = receipt["binding"]["event"]["clock"]
    clock[key] = (
        123
        if type(clock[key]) is int
        else ["changed"]
        if isinstance(clock[key], list)
        else "changed"
    )
    FIXTURES["seal"](receipt, "receipt_digest")
    expected["receipt_hashes"][name] = receipt["receipt_digest"]
    result = validate_stage_b(expected, receipts)
    assert "event mismatch" in result["reason"]
    assert result["processed_inputs"] == 0


@pytest.mark.parametrize("boundary", [None, [], {}, "unknown"])
def test_stage_b_invalid_boundaries_are_results_not_exceptions(boundary):
    result = validate_stage_b({}, boundary=boundary)
    assert result["status"] == "UNQUALIFIED"
    assert result["execution_status"] == "NOT_STARTED"


def test_no_references_and_zero_margin_ties_remain_unknown():
    spec = identity_spec()
    spec["references"] = []
    result = score_identity(spec)
    assert result["harness_stage_a_status"] == "COMPLETE"
    assert all(d["suggested_person"] is None for d in result["decisions"])
    assert result["counts"]["unknown_rejection"] == {
        "numerator": 2,
        "denominator": 2,
    }
    spec = identity_spec()
    spec["references"][-1]["vector"] = [1.0, 0.0]
    spec["policies"][0]["margin"] = 0.0
    result = score_identity(spec)
    assert result["decisions"][0]["reason"] == "tie_unknown"


def test_nonobject_stage_b_cli_fails_closed(tmp_path):
    path = tmp_path / "list.json"
    path.write_text("[]")
    run = subprocess.run(
        [
            sys.executable,
            str(ROOT / "benchmarks/pipeline_qualification.py"),
            "stage-b",
            str(path),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert run.returncode == 2
    assert json.loads(run.stdout)["status"] == "UNQUALIFIED"


@pytest.mark.parametrize("keys", [("original_id",), ("run_id", "turn_id")])
def test_calibration_held_out_query_identity_overlap_is_rejected(keys):
    spec = identity_spec()
    calibration = next(q for q in spec["queries"] if q["partition"] == "calibration")
    held_out = next(q for q in spec["queries"] if q["partition"] == "held_out")
    for key in keys:
        held_out[key] = calibration[key]
    assert score_identity(spec)["harness_stage_a_status"] == "REJECTED"


def test_usage_docstring_lists_every_cli_command(monkeypatch, capsys):
    import argparse

    from benchmarks import pipeline_qualification as cli

    captured = {}
    original = argparse.ArgumentParser.add_argument

    def spy(self, *args, **kwargs):
        if args == ("command",):
            captured["choices"] = kwargs["choices"]
        return original(self, *args, **kwargs)

    monkeypatch.setattr(argparse.ArgumentParser, "add_argument", spy)
    cli.main(["--help"])
    capsys.readouterr()
    assert captured["choices"]
    for command in captured["choices"]:
        assert f"pipeline_qualification.py {command}" in cli.__doc__

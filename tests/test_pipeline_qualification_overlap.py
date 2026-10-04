"""Reject repeated scored coverage without changing disjoint recording metrics."""

from __future__ import annotations

import copy
import itertools
import runpy
from pathlib import Path

import pytest

from benchmarks._pipeline_qualification.metrics import score_corpus

FIXTURE = runpy.run_path(
    str(Path(__file__).with_name("test_pipeline_qualification_metrics.py"))
)


def excerpt_corpus(intervals: tuple[tuple[int, int, str], ...]) -> dict:
    """Build validated fake PCM receipts on three independent shared clocks."""
    value = FIXTURE["corpus"]()
    rows = []
    for group in range(3):
        base = FIXTURE["entry"](group)
        base["clock"].update(sample_count=50, monotonic_end_ns=5_000_000_000)
        base["span_map"]["digest"] = FIXTURE["digest"](base["span_map"]["spans"])
        for index, (start, count, cluster) in enumerate(intervals):
            item = copy.deepcopy(base)
            excerpt = item["excerpt"]
            artifact = f"fake-overlap-{group}-{index}"
            pcm = FIXTURE["digest"](["fake-overlap", group, index])
            excerpt.update(
                archive_sample_start=start,
                sample_count=count,
                artifact_id=artifact,
                pcm_digest=pcm,
            )
            excerpt["pages"][0].update(
                artifact_id=artifact, pcm_digest=pcm, byte_count=count * 4
            )
            FIXTURE["seal"](excerpt, "excerpt_digest")
            item.update(
                excerpt_id=artifact,
                excerpt_digest=excerpt["excerpt_digest"],
                gold_segments=FIXTURE["segments"]((0, count / 10, "A")),
                hypothesis_segments=FIXTURE["segments"]((0, count / 10, cluster)),
                gold_names={},
                hypothesis_names={},
            )
            item["provenance"]["annotation_id"] = artifact
            FIXTURE["refresh_gold"](item)
            rows.append(item)
    value["entries"] = rows
    value["artifact_hashes"] = {
        key: receipt
        for item in rows
        for key, receipt in (
            (item["source_id"], item["source_digest"]),
            (item["excerpt_id"], item["excerpt_digest"]),
        )
    }
    FIXTURE["validate_corpus"](value)
    return value


@pytest.mark.parametrize(
    "intervals",
    list(itertools.permutations(((0, 20, "X"), (0, 20, "X"), (20, 30, "Y")))),
)
def test_duplicate_coverage_cannot_qualify_wrong_global_der(intervals):
    # Union coverage chooses Y (3s > 2s), but per-entry scoring counts X twice:
    # OLD qualified DER is 4/7 although counted maximum overlap gives 3/7.
    value = excerpt_corpus(intervals)
    original = copy.deepcopy(value)
    result = score_corpus(value)
    assert result["status"] == "UNQUALIFIED", result
    assert "overlapping scored excerpts" in result["reason"]
    assert "fake-recording-0" in result["reason"]
    assert value == original


@pytest.mark.parametrize(
    "intervals",
    [
        order
        for pair in (
            ((0, 30, "X"), (20, 30, "Y")),  # Partial overlap.
            ((0, 40, "X"), (10, 10, "Y")),  # Nested interval.
            ((0, 20, "X"), (19, 31, "Y")),  # One archive sample.
        )
        for order in itertools.permutations(pair)
    ],
)
def test_overlapping_sample_intervals_fail_in_either_order(intervals):
    value = excerpt_corpus(intervals)
    original = copy.deepcopy(value)
    result = score_corpus(value)
    assert result["status"] == "UNQUALIFIED", result
    assert "overlapping scored excerpts" in result["reason"]
    assert value == original


@pytest.mark.parametrize("reverse", [False, True])
def test_adjacent_excerpts_keep_recording_wide_mapping(reverse):
    value = excerpt_corpus(((0, 20, "X"), (20, 30, "Y")))
    if reverse:
        value["entries"].reverse()
    original = copy.deepcopy(value)
    result = score_corpus(value)
    assert result["status"] == "QUALIFIED_SYNTHETIC", result
    assert result["der_interval"]["recording_groups"] == 3
    assert result["der_interval"]["estimate"] == pytest.approx(2 / 5)
    assert sorted(row["diarization"]["confusion"] for row in result["entries"]) == [
        0,
        0,
        0,
        2,
        2,
        2,
    ]
    assert value == original


def test_matching_sample_intervals_in_independent_recordings_are_legal():
    value = excerpt_corpus(((0, 50, "X"),))
    result = score_corpus(value)
    assert result["status"] == "QUALIFIED_SYNTHETIC", result
    assert result["der_interval"]["estimate"] == 0


def test_ambiguous_relative_clock_still_fails_closed():
    value = excerpt_corpus(((0, 20, "X"), (20, 30, "Y")))
    clock = value["entries"][1]["clock"]
    clock.update(monotonic_start_ns=1_000_000_000, monotonic_end_ns=6_000_000_000)
    value["entries"][1]["span_map"]["digest"] = FIXTURE["digest"](
        value["entries"][1]["span_map"]["spans"]
    )
    FIXTURE["validate_corpus"](value)
    result = score_corpus(value)
    assert result["status"] == "UNQUALIFIED", result
    assert "ambiguous common recording clock coordinates" in result["reason"]

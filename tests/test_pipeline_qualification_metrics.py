"""Task31.1: fake-only contract and deterministic arithmetic regression vectors."""

from __future__ import annotations

import copy
import itertools
import json
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks._pipeline_qualification.manifest import (
    CLOCK_FIELDS,
    SCHEMA_HASH,
    SCHEMA_VERSION,
    EvidenceError,
    canonical_bytes,
    compatible,
    digest,
    schema_receipt,
    validate_clock,
    validate_compatibility,
    validate_corpus,
    validate_excerpt,
    validate_projection,
    validate_span_map,
)
from benchmarks._pipeline_qualification.metrics import (
    _assignment,
    cosine,
    diarization,
    recording_interval,
    score_corpus,
    wer,
)

ROOT = Path(__file__).resolve().parents[1]


def compatibility() -> dict:
    return dict(
        model_id="fake-model",
        checkpoint_revision="fake-r1",
        dimension=2,
        normalization="l2",
        extraction_kind="exact_excerpt",
        preprocessing_revision="fake-p1",
        scoring_revision="fake-s1",
        calibration_receipt_id="fake-calibration",
    )


def segments(*items: tuple) -> list[dict]:
    return [
        dict(start=start, end=end, speaker=speaker) for start, end, speaker in items
    ]


def seal(value: dict, key: str) -> dict:
    value[key] = digest({k: v for k, v in value.items() if k != key})
    return value


def entry(index: int) -> dict:
    recording = f"fake-recording-{index}"
    source = f"fake-source-{index}"
    clock = dict(
        schema_version=1,
        recording_id=recording,
        capture_generation=0,
        clock_epoch_id="fake-epoch",
        source="mic",
        segment_id="fake-segment",
        audio_asset_id=source,
        sample_rate=10,
        channel_layout=["mic"],
        archive_sample_start=0,
        sample_count=30,
        monotonic_start_ns=0,
        monotonic_end_ns=3_000_000_000,
        routing_revision="fake-route",
        aec_revision="fake-no-aec",
        availability="available",
        config_digest=digest({"fake": index}),
    )
    projection = seal(
        dict(
            schema_version=1,
            recording_id=recording,
            base_revision=0,
            current_revision=1,
            source_prefix=source,
            source_checkpoint={"fake": index},
            mapping=[],
            mapping_digest=digest([]),
            effective_fields={},
            visibility={},
            selected_summary_version_id=None,
            human_history=dict(
                retained_operations=[],
                base_revision=0,
                earliest_undoable_revision=0,
                retained_count=0,
                retained_bytes=2,
                compaction_state="none",
            ),
            machine_stream=dict(checkpoint={}, deltas=[], byte_budget=1024),
        ),
        "projection_digest",
    )
    artifact = f"fake-excerpt-{index}"
    pcm_hash = digest({"fake_pcm": index})
    excerpt = seal(
        dict(
            schema_version=1,
            recording_id=recording,
            audio_asset_id=source,
            source_digest=digest({"fake_source": index}),
            archive_sample_start=0,
            sample_count=30,
            sample_rate=10,
            channel_layout=["mic"],
            artifact_id=artifact,
            pcm_digest=pcm_hash,
            pcm_format="f32le_interleaved",
            compatibility=compatibility(),
            membership=dict(
                speaker_id="A", evidence_kind="exact_excerpt", confirmed=True
            ),
            pages=[
                dict(
                    artifact_id=artifact,
                    pcm_digest=pcm_hash,
                    cursor=0,
                    offset=0,
                    byte_count=120,
                )
            ],
        ),
        "excerpt_digest",
    )
    result = dict(
        recording_id=recording,
        partition="held_out",
        source_id=source,
        source_digest=excerpt["source_digest"],
        excerpt_id=artifact,
        excerpt_digest=excerpt["excerpt_digest"],
        clock=clock,
        span_map=dict(frozen=True, spans=[clock], digest=digest([clock])),
        projection=projection,
        excerpt=excerpt,
        reference_words=["a", "b", "c"],
        hypothesis_words=["a", "x", "c", "d"],
        gold_segments=segments((0, 2, "A"), (1, 3, "B")),
        hypothesis_segments=segments((0, 2, "X"), (1, 3, "Y")),
        gold_names={"A": "Alice", "B": "Bob"},
        hypothesis_names={"X": "Alice", "Y": "Bob"},
        provenance=dict(
            annotation_id=f"fake-gold-{index}",
            annotator="fake-human",
            evidence_kind="synthetic",
        ),
    )
    result["gold_digest"] = digest(
        {
            k: result[k]
            for k in ("reference_words", "gold_segments", "gold_names", "provenance")
        }
    )
    return result


def corpus(count: int = 3) -> dict:
    entries = [entry(i) for i in range(count)]
    hashes = {}
    for e in entries:
        hashes[e["source_id"]] = e["source_digest"]
        hashes[e["excerpt_id"]] = e["excerpt_digest"]
    return dict(
        schema_version=1,
        schema_hash=SCHEMA_HASH,
        compatibility=compatibility(),
        expected_compatibility=compatibility(),
        artifact_hashes=hashes,
        entries=entries,
        seed=31,
    )


@pytest.mark.parametrize(
    ("ref", "hyp", "counts", "rate"),
    [
        (["a", "b", "c"], ["a", "x", "c", "d"], (1, 0, 1, 3), 2 / 3),
        (["a", "b", "c"], ["a", "c"], (0, 1, 0, 3), 1 / 3),
        ([], ["x"], (0, 0, 1, 0), None),
        ([], [], (0, 0, 0, 0), None),
    ],
)
def test_wer_known_vectors(ref, hyp, counts, rate):
    result = wer(ref, hyp)
    assert tuple(result[k] for k in ("S", "D", "I", "N")) == counts
    assert result["wer"] == rate
    assert result["silence_insertions"] == (len(hyp) if not ref else 0)
    assert [a[1] for a in result["alignment"] if a[1] is not None] == ref
    assert [a[2] for a in result["alignment"] if a[2] is not None] == hyp


def test_overlap_and_permutation():
    gold = segments((0, 2, "A"), (1, 3, "B"))
    hypothesis = segments((0, 2, "X"), (1, 3, "Y"))
    result = diarization(gold, hypothesis)
    assert result["gold_speaker_time"] == 4
    assert result["der"] == result["jer"] == 0
    swapped = segments((1, 3, "X"), (0, 2, "Y"))
    assert diarization(gold, swapped)["der"] == result["der"]
    missed = diarization(gold, segments((0, 3, "X")))
    assert missed["missed"] == 1
    assert missed["false_alarm"] == 0
    assert missed["confusion"] == 1
    assert missed["gold_speaker_time"] == 4
    assert missed["der"] == 0.5
    assert missed["der_convention"] == "global_one_to_one_v1"
    assert "strict_der" not in missed
    assert "strict_confusion" not in missed
    assert missed["jer"] == pytest.approx(2 / 3)
    assert missed["count_error"] == 1


def test_connected_overlap_never_equates_distinct_speakers():
    # A overlaps B, B overlaps C, and A never overlaps C. X must stay mapped
    # to A (the unique largest overlap), even after A stops speaking.
    gold = segments((0, 4, "A"), (3, 6, "B"), (5, 7, "C"))
    result = diarization(gold, segments((0, 7, "X")))
    assert result["mapping"] == {"X": "A"}
    assert result["missed"] == 2
    assert result["false_alarm"] == 0
    assert result["confusion"] == 3
    assert result["gold_speaker_time"] == 9
    assert result["der"] == 5 / 9


def test_corpus_der_interval_uses_corrected_default_counts():
    value = corpus()
    for item in value["entries"]:
        item["hypothesis_segments"] = segments((0, 3, "X"))
        item["hypothesis_names"] = {}
    result = score_corpus(value)
    assert result["status"] == "QUALIFIED_SYNTHETIC"
    for scored in result["entries"]:
        turns = scored["diarization"]
        assert tuple(
            turns[k]
            for k in ("missed", "false_alarm", "confusion", "gold_speaker_time")
        ) == (1, 0, 1, 4)
        assert turns["der"] == 0.5
    interval = result["der_interval"]
    assert interval["estimate"] == interval["lower"] == interval["upper"] == 0.5
    assert interval["recording_groups"] == 3


def test_false_alarm_confusion_duplicate_union_and_names():
    gold = segments((0, 1, "A"), (1, 2, "B"))
    hyp = segments((0, 2, "X"), (2, 3, "X"))
    result = diarization(gold, hyp, {"A": "Alice", "B": "Bob"}, {"X": "Wrong"})
    assert result["false_alarm"] == result["confusion"] == 1
    assert result["der"] == 1
    assert result["name_confusion_time"] == 0
    assert result["name_unknown_time"] == 2
    duplicate = segments((0, 1, "A"), (0, 1, "A"))
    assert diarization(duplicate, segments((0, 1, "X")))["gold_speaker_time"] == 1
    assert diarization([], segments((0, 1, "X")))["der"] is None


def test_optimal_assignment_is_not_greedy():
    weights = [[9, 8, 0], [8, 0, 0], [0, 7, 6]]
    pairs = _assignment(weights)
    optimum = max(
        sum(weights[i][j] for i, j in enumerate(p))
        for p in itertools.permutations(range(3))
    )
    assert sum(weights[i][j] for i, j in pairs) == optimum == 22
    assert len(_assignment([[1], [2]])) == 1
    assert _assignment([[], []]) == []


def test_vectors_and_route_separation():
    c = compatibility()
    assert cosine([1.0, 0.0], [0.0, 1.0], c) == 0
    assert cosine([1.0, 0.0], [1.0, 0.0], c) == 1
    assert not compatible(c, {**c, "extraction_kind": "legacy_centroid"})
    assert not compatible(c, {**c, "calibration_receipt_id": None})
    with pytest.raises(EvidenceError):
        cosine([0, 0], [1, 0], c)
    with pytest.raises(EvidenceError):
        cosine([2, 0], [1, 0], c)


def test_seeded_recording_group_bounds():
    rows = [dict(recording_id=f"r{i}", numerator=i, denominator=3) for i in range(3)]
    first = recording_interval(rows, seed=42)
    assert first == recording_interval(list(reversed(rows)), seed=42)
    assert first["estimate"] == 1 / 3
    assert first["lower"] <= first["estimate"] <= first["upper"]
    split = [
        dict(
            recording_id=r["recording_id"],
            numerator=r["numerator"] / 2,
            denominator=1.5,
        )
        for r in rows
        for _ in range(2)
    ]
    assert first == recording_interval(split, seed=42)
    with pytest.raises(EvidenceError, match="independent"):
        recording_interval([rows[0]] * 10, seed=42)


def test_schema_receipt_and_valid_corpus():
    assert schema_receipt()["schema_version"] == SCHEMA_VERSION == 1
    assert SCHEMA_HASH == (
        "62afa42c937398cfe97cfa929bbc7cc2c57819f5a5ba4d97ce2789c7b61bf85e"
    )
    document = (ROOT / "docs/pipeline-qualification.md").read_text(encoding="utf-8")
    receipt_json = document.split("```json\n", 1)[1].split("```", 1)[0]
    assert json.loads(receipt_json) == schema_receipt()
    assert schema_receipt()["required_fields"]["clock"] == list(CLOCK_FIELDS)
    value = corpus()
    validate_corpus(value)
    result = score_corpus(value)
    assert result["status"] == "QUALIFIED_SYNTHETIC"
    assert result["wer_interval"]["estimate"] == 2 / 3
    assert result["der_interval"]["estimate"] == 0
    assert score_corpus(corpus(1))["status"] == "UNQUALIFIED"


@pytest.mark.parametrize(
    "change",
    [
        "schema",
        "revision",
        "hash",
        "gold",
        "provenance",
        "source_leak",
        "excerpt_leak",
        "partition",
        "clock",
        "channel",
        "span",
        "projection",
        "silence",
    ],
)
def test_fail_closed_evidence(change):
    value = corpus()
    e = value["entries"][0]
    if change == "schema":
        value["schema_hash"] = "0" * 64
    elif change == "revision":
        value["compatibility"]["checkpoint_revision"] = "drift"
    elif change == "hash":
        value["artifact_hashes"][e["source_id"]] = "0" * 64
    elif change == "gold":
        e["reference_words"].append("changed")
    elif change == "provenance":
        del e["provenance"]
    elif change in ("source_leak", "excerpt_leak"):
        other = copy.deepcopy(e)
        other["partition"] = "calibration"
        if change == "excerpt_leak":
            other["recording_id"] = "different"
            other["source_id"] = "different-source"
            other["source_digest"] = digest("different-source")
            value["artifact_hashes"][other["source_id"]] = other["source_digest"]
        value["entries"].append(other)
    elif change == "partition":
        e["partition"] = "unknown"
    elif change == "clock":
        e["clock"]["monotonic_end_ns"] = -1
    elif change == "channel":
        e["excerpt"]["channel_layout"] = ["wrong"]
    elif change == "span":
        e["span_map"]["frozen"] = False
    elif change == "projection":
        e["projection"]["mapping"].append({"changed": True})
    elif change == "silence":
        for item in value["entries"]:
            item["reference_words"] = []
            item["gold_digest"] = digest(
                {
                    k: item[k]
                    for k in (
                        "reference_words",
                        "gold_segments",
                        "gold_names",
                        "provenance",
                    )
                }
            )
    assert score_corpus(value)["status"] == "UNQUALIFIED"


def test_unknown_clock_and_explicit_gaps():
    clock = entry(0)["clock"]
    unknown = {
        **clock,
        "availability": "unavailable",
        "archive_sample_start": None,
        "sample_count": None,
        "monotonic_start_ns": None,
        "monotonic_end_ns": None,
        "unknown_reason": "legacy positions absent",
        "evidence_kind": "legacy",
    }
    validate_clock(unknown)
    assert unknown["archive_sample_start"] is None
    with pytest.raises(EvidenceError):
        validate_clock({k: v for k, v in unknown.items() if k != "unknown_reason"})
    second = {
        **clock,
        "archive_sample_start": 40,
        "monotonic_start_ns": 4_000_000_000,
        "monotonic_end_ns": 7_000_000_000,
    }
    gap = {
        **clock,
        "archive_sample_start": 30,
        "sample_count": 10,
        "monotonic_start_ns": 3_000_000_000,
        "monotonic_end_ns": 4_000_000_000,
        "availability": "unavailable",
    }
    spans = [clock, gap, second]
    validate_span_map(dict(frozen=True, spans=spans, digest=digest(spans)))
    with pytest.raises(EvidenceError, match="gap"):
        validate_span_map(
            dict(frozen=True, spans=[clock, second], digest=digest([clock, second]))
        )
    c = {**compatibility(), "checkpoint_revision": None}
    validate_compatibility(c, eligible=False)
    assert not compatible(c, c)


def test_projection_budgets_and_excerpt_page_identity():
    e = entry(0)
    projection = copy.deepcopy(e["projection"])
    projection["human_history"]["retained_count"] = 101
    seal(projection, "projection_digest")
    with pytest.raises(EvidenceError, match="count"):
        validate_projection(projection)
    projection = copy.deepcopy(e["projection"])
    projection["machine_stream"]["byte_budget"] = 1
    seal(projection, "projection_digest")
    with pytest.raises(EvidenceError, match="machine"):
        validate_projection(projection)
    for key, value in (
        ("offset", 1),
        ("cursor", 1),
        ("byte_count", 65537),
        ("pcm_digest", "0" * 64),
    ):
        excerpt = copy.deepcopy(e["excerpt"])
        excerpt["pages"][0][key] = value
        seal(excerpt, "excerpt_digest")
        with pytest.raises(EvidenceError):
            validate_excerpt(excerpt, e["clock"])
    excerpt = copy.deepcopy(e["excerpt"])
    excerpt["membership"]["evidence_kind"] = "batch"
    seal(excerpt, "excerpt_digest")
    with pytest.raises(EvidenceError, match="membership"):
        validate_excerpt(excerpt, e["clock"])


def test_cli_explicit_files_and_no_neural_imports(tmp_path):
    path = tmp_path / "fake.json"
    path.write_bytes(canonical_bytes(corpus()))
    script = ROOT / "benchmarks/pipeline_qualification.py"
    for command, expected in (
        ("validate", "VALID_SCHEMA"),
        ("score", "QUALIFIED_SYNTHETIC"),
    ):
        run = subprocess.run(
            [sys.executable, str(script), command, str(path)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert run.returncode == 0, run.stderr
        assert json.loads(run.stdout)["status"] == expected
    for payload in ('{"schema_version":1,"schema_version":2}', '{"x":NaN}', "{}"):
        path.write_text(payload)
        run = subprocess.run(
            [sys.executable, str(script), "score", str(path)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert run.returncode == 2
        assert json.loads(run.stdout)["status"] == "UNQUALIFIED"
    path.write_bytes(canonical_bytes(corpus(1)))
    for command in ("validate", "score"):
        run = subprocess.run(
            [sys.executable, str(script), command, str(path)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert run.returncode == 2
        assert json.loads(run.stdout)["status"] == "UNQUALIFIED"
    probe = """
import sys
from benchmarks._pipeline_qualification import manifest, metrics
assert not any(n.split('.')[0] in {'torch', 'mlx', 'pyannote', 'parakeet_mlx',
                                  'scarecrow', 'numpy', 'sounddevice'}
               for n in sys.modules)
print(manifest.SCHEMA_HASH)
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
    assert run.stdout.strip() == SCHEMA_HASH


def refresh_gold(item):
    item["gold_digest"] = digest(
        {
            k: item[k]
            for k in ("reference_words", "gold_segments", "gold_names", "provenance")
        }
    )


def consecutive_corpus(label="X"):
    value = corpus()
    first = value["entries"][0]
    second = copy.deepcopy(first)
    for index, item in enumerate((first, second)):
        excerpt = item["excerpt"]
        excerpt["archive_sample_start"] = index * 10
        excerpt["sample_count"] = 10
        excerpt["artifact_id"] = f"fake-consecutive-{index}"
        excerpt["pcm_digest"] = digest(["fake-consecutive", index])
        excerpt["pages"][0].update(
            artifact_id=excerpt["artifact_id"],
            pcm_digest=excerpt["pcm_digest"],
            byte_count=40,
        )
        seal(excerpt, "excerpt_digest")
        item["excerpt_id"] = excerpt["artifact_id"]
        item["excerpt_digest"] = excerpt["excerpt_digest"]
        value["artifact_hashes"][item["excerpt_id"]] = item["excerpt_digest"]
        item["gold_segments"] = segments((0, 1, "A" if index == 0 else "B"))
        item["hypothesis_segments"] = segments((0, 1, label))
        item["gold_names"] = item["hypothesis_names"] = {}
        refresh_gold(item)
    value["entries"].insert(1, second)
    return value


def test_recording_wide_mapping_and_label_permutation():
    scores = []
    for label in ("X", "Z"):
        result = score_corpus(consecutive_corpus(label))
        assert result["status"] == "QUALIFIED_SYNTHETIC"
        turns = [e["diarization"] for e in result["entries"][:2]]
        assert turns[0]["mapping"] == turns[1]["mapping"]
        assert sum(t["confusion"] for t in turns) == 1
        assert sum(t["gold_speaker_time"] for t in turns) == 2
        assert result["der_interval"]["recording_groups"] == 3
        assert result["der_interval"]["estimate"] == 0.1
        scores.append(result["der_interval"])
    assert scores[0] == scores[1]
    value = consecutive_corpus()
    value["entries"] = value["entries"][:2]
    assert "independent" in score_corpus(value)["reason"]


def test_recording_coordinates_cannot_be_inferred():
    value = consecutive_corpus()
    other = value["entries"][1]
    other["clock"]["clock_epoch_id"] = "different-epoch"
    other["span_map"]["digest"] = digest(other["span_map"]["spans"])
    result = score_corpus(value)
    assert result["status"] == "UNQUALIFIED"
    assert "common recording clock" in result["reason"]
    value = consecutive_corpus()
    other = value["entries"][1]
    other["clock"]["monotonic_start_ns"] = 3_000_000_000
    other["clock"]["monotonic_end_ns"] = 6_000_000_000
    other["span_map"]["digest"] = digest(other["span_map"]["spans"])
    result = score_corpus(value)
    assert result["status"] == "UNQUALIFIED"
    assert "ambiguous common recording clock coordinates" in result["reason"]


@pytest.mark.parametrize("identity", ["source_id", "source_digest", "both"])
def test_source_reuse_cannot_fabricate_independent_recordings(identity):
    value = corpus()
    first = value["entries"][0]
    for item in value["entries"][1:]:
        if identity in ("source_id", "both"):
            item["source_id"] = first["source_id"]
            item["clock"]["audio_asset_id"] = first["source_id"]
            item["excerpt"]["audio_asset_id"] = first["source_id"]
        if identity in ("source_digest", "both", "source_id"):
            item["source_digest"] = first["source_digest"]
            item["excerpt"]["source_digest"] = first["source_digest"]
        seal(item["excerpt"], "excerpt_digest")
        item["excerpt_digest"] = item["excerpt"]["excerpt_digest"]
        item["span_map"]["digest"] = digest(item["span_map"]["spans"])
        value["artifact_hashes"][item["source_id"]] = item["source_digest"]
        value["artifact_hashes"][item["excerpt_id"]] = item["excerpt_digest"]
    result = score_corpus(value)
    assert result["status"] == "UNQUALIFIED"
    assert "conflicting source recording" in result["reason"]


def test_tied_names_unknown_under_anonymous_permutation():
    gold = segments((0, 1, "A"), (0, 1, "B"))
    for labels in (("X", "Y"), ("Z", "Y"), ("Y", "X")):
        hyp = segments((0, 1, labels[0]), (0, 1, labels[1]))
        result = diarization(
            gold,
            hyp,
            {"A": "Alice", "B": "Bob"},
            {labels[0]: "Alice", labels[1]: "Bob"},
        )
        assert result["der"] == 0
        assert result["name_confusion_time"] == 0
        assert result["name_unknown_time"] == result["name_speaker_time"] == 2
    unique = diarization(
        segments((0, 2, "A")), segments((0, 2, "X")), {"A": "Alice"}, {"X": "Wrong"}
    )
    assert unique["name_confusion_time"] == 2
    assert unique["name_unknown_time"] == 0


@pytest.mark.parametrize("key", ["source", "segment_id", "clock_epoch_id"])
def test_null_gap_retains_unresolved_clock_transition(key):
    first = entry(0)["clock"]
    gap = {
        **first,
        key: "changed",
        "availability": "unavailable",
        "archive_sample_start": None,
        "sample_count": None,
        "monotonic_start_ns": None,
        "monotonic_end_ns": None,
        "unknown_reason": "synthetic gap",
        "evidence_kind": "legacy",
    }
    resumed = {
        **first,
        key: "changed",
        "archive_sample_start": 40,
        "monotonic_start_ns": 4_000_000_000,
        "monotonic_end_ns": 7_000_000_000,
    }
    spans = [first, gap, resumed]
    with pytest.raises(EvidenceError, match="verified offset"):
        validate_span_map(dict(frozen=True, spans=spans, digest=digest(spans)))
    resumed.update(evidence_kind="verified_clock_offset", offset_receipt_id="fake")
    validate_span_map(dict(frozen=True, spans=spans, digest=digest(spans)))
    gap[key] = resumed[key] = first[key]
    resumed.pop("evidence_kind")
    resumed.pop("offset_receipt_id")
    validate_span_map(dict(frozen=True, spans=spans, digest=digest(spans)))


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
@pytest.mark.parametrize("location", ["corpus", "entry", "clock", "projection"])
def test_nonfinite_preserved_extras_fail_before_schema_acceptance(bad, location):
    value = corpus()
    target = value if location == "corpus" else value["entries"][0]
    if location in ("clock", "projection"):
        target = target[location]
    target["legacy_extra"] = {"nested": [1, {"value": bad}]}
    with pytest.raises(EvidenceError, match="nonfinite"):
        validate_corpus(value)
    assert "nonfinite" in score_corpus(value)["reason"]


def test_finite_extras_preserved_and_cli_exponent_overflow(tmp_path):
    value = corpus()
    value["legacy_extra"] = {"nested": [1, 2.5, None, {"opaque": "retained"}]}
    item = value["entries"][0]
    for target in (
        item,
        item["clock"],
        item["projection"],
        item["excerpt"],
        item["excerpt"]["pages"][0],
    ):
        target["legacy_extra"] = copy.deepcopy(value["legacy_extra"])
    item["span_map"]["digest"] = digest(item["span_map"]["spans"])
    seal(item["projection"], "projection_digest")
    seal(item["excerpt"], "excerpt_digest")
    item["excerpt_digest"] = item["excerpt"]["excerpt_digest"]
    value["artifact_hashes"][item["excerpt_id"]] = item["excerpt_digest"]
    original = copy.deepcopy(value)
    validate_corpus(value)
    assert score_corpus(value)["status"] == "QUALIFIED_SYNTHETIC"
    assert value == original
    payload = json.dumps(value).replace(
        '"legacy_extra": {', '"overflow": 1e999, "legacy_extra": {'
    )
    assert json.loads(payload)["overflow"] == float("inf")
    path = tmp_path / "overflow.json"
    path.write_text(payload)
    for command in ("validate", "score"):
        run = subprocess.run(
            [
                sys.executable,
                str(ROOT / "benchmarks/pipeline_qualification.py"),
                command,
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert run.returncode == 2
        assert "nonfinite" in json.loads(run.stdout)["reason"]


@pytest.mark.parametrize("channels", [1, 2])
@pytest.mark.parametrize(
    "change,reason",
    [
        (change, reason)
        for reason, changes in (
            (None, "valid"),
            ("missing required", "missing"),
            ("pcm_format", "s16le f32be planar f64le_interleaved unknown null"),
            ("PCM byte count", "16bit short long"),
            ("page frame cap", "partial truncated zero oversize"),
            ("page ordering", "offset cursor reversed"),
            ("channels", "channels0"),
            ("channel count", "channels3"),
        )
        for change in changes.split()
    ],
)
def test_canonical_pcm_geometry(channels, change, reason):
    item = entry(0)
    excerpt, clock = item["excerpt"], item["clock"]
    clock["channel_layout"] = excerpt["channel_layout"] = ["L", "R"][:channels]
    frame = 4 * channels
    excerpt["pages"] = [
        dict(excerpt["pages"][0], cursor=i, offset=offset, byte_count=count)
        for i, (offset, count) in enumerate(((0, 10 * frame), (10 * frame, 20 * frame)))
    ]
    first, last = excerpt["pages"]
    if change == "missing":
        excerpt.pop("pcm_format")
    elif change in ("s16le", "f32be", "planar", "f64le_interleaved", "unknown", "null"):
        excerpt["pcm_format"] = None if change == "null" else change
    elif change in ("channels0", "channels3"):
        clock["channel_layout"] = excerpt["channel_layout"] = (
            [] if change == "channels0" else ["L", "R", "C"]
        )
    elif reason in ("PCM byte count", "page frame cap"):
        if change == "16bit":
            first["byte_count"], last["byte_count"] = 5 * frame, 10 * frame
        elif change == "partial":
            first["byte_count"] += 1
            last["byte_count"] -= 1  # Total still matches, both pages split frames.
        else:
            last["byte_count"] += {
                "short": -frame,
                "long": frame,
                "truncated": -1,
                "zero": -20 * frame,
                "oversize": 65536,
            }[change]
        last["offset"] = first["byte_count"]
    elif change in ("offset", "cursor"):
        last[change] += 1
    elif change == "reversed":
        excerpt["pages"].reverse()
    seal(excerpt, "excerpt_digest")
    if reason is None:
        validate_excerpt(excerpt, clock)
    else:
        with pytest.raises(EvidenceError, match=reason):
            validate_excerpt(excerpt, clock)

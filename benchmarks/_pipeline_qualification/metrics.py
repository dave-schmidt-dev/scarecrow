"""Deterministic, standard-library-only arithmetic on supplied fake evidence."""

from __future__ import annotations

import math
import random
from collections import defaultdict
from itertools import pairwise
from typing import Any

from .manifest import (
    EvidenceError,
    integer,
    number,
    require,
    text,
    validate_compatibility,
    validate_corpus,
    validate_segments,
)

MIN_RECORDING_GROUPS = 3


def wer(reference: list[str], hypothesis: list[str]) -> dict:
    """Align tokens with deterministic match/substitution/deletion/insertion ties.

    Silence has no lexical denominator; its insertions remain separately visible.
    Tokens are supplied explicitly: no hidden case/punctuation normalization.
    """
    require(
        isinstance(reference, list)
        and isinstance(hypothesis, list)
        and all(text(w) for w in reference + hypothesis),
        "WER token lists",
    )
    n, m = len(reference), len(hypothesis)
    costs = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        costs[i][0] = i
    for j in range(m + 1):
        costs[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            costs[i][j] = min(
                costs[i - 1][j - 1] + (reference[i - 1] != hypothesis[j - 1]),
                costs[i - 1][j] + 1,
                costs[i][j - 1] + 1,
            )
    i, j = n, m
    counts = {"S": 0, "D": 0, "I": 0, "N": n}
    alignment = []
    while i or j:
        if (
            i
            and j
            and costs[i][j]
            == costs[i - 1][j - 1] + (reference[i - 1] != hypothesis[j - 1])
        ):
            operation = "M" if reference[i - 1] == hypothesis[j - 1] else "S"
            alignment.append([operation, reference[i - 1], hypothesis[j - 1]])
            if operation == "S":
                counts["S"] += 1
            i, j = i - 1, j - 1
        elif i and costs[i][j] == costs[i - 1][j] + 1:
            counts["D"] += 1
            alignment.append(["D", reference[i - 1], None])
            i -= 1
        else:
            counts["I"] += 1
            alignment.append(["I", None, hypothesis[j - 1]])
            j -= 1
    return {
        **counts,
        "wer": costs[n][m] / n if n else None,
        "silence_insertions": counts["I"] if not n else 0,
        "alignment": list(reversed(alignment)),
    }


def _assignment(weights: list[list[float]]) -> list[tuple[int, int]]:
    """Maximum-weight one-to-one assignment using a padded Hungarian algorithm."""
    rows, cols = len(weights), len(weights[0]) if weights else 0
    size = max(rows, cols)
    if not size:
        return []
    matrix = [
        [-weights[i][j] if i < rows and j < cols else 0.0 for j in range(size)]
        for i in range(size)
    ]
    u, v = [0.0] * (size + 1), [0.0] * (size + 1)
    p, way = [0] * (size + 1), [0] * (size + 1)
    for row in range(1, size + 1):
        p[0], column = row, 0
        minimum, used = [math.inf] * (size + 1), [False] * (size + 1)
        while True:
            used[column] = True
            active = p[column]
            delta, following = math.inf, 0
            for j in range(1, size + 1):
                if not used[j]:
                    cost = matrix[active - 1][j - 1] - u[active] - v[j]
                    if cost < minimum[j]:
                        minimum[j], way[j] = cost, column
                    if minimum[j] < delta:
                        delta, following = minimum[j], j
            for j in range(size + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minimum[j] -= delta
            column = following
            if p[column] == 0:
                break
        while column:
            previous = way[column]
            p[column] = p[previous]
            column = previous
    return [
        (p[j] - 1, j - 1) for j in range(1, size + 1) if 0 < p[j] <= rows and j <= cols
    ]


def _resolve_mapping(overlaps: list[list[float]], refs: list[str], hyps: list[str]):
    """Return a maximum-overlap mapping and gold speakers without forced matches."""
    pairs = _assignment(overlaps)
    optimum = math.fsum(overlaps[i][j] for i, j in pairs)
    ambiguous = set(refs)
    penalty = -(sum(map(sum, overlaps)) + 1)
    for i, j in pairs:
        alternative = [row[:] for row in overlaps]
        alternative[i][j] = penalty
        score = math.fsum(alternative[a][b] for a, b in _assignment(alternative))
        if not math.isclose(score, optimum, rel_tol=1e-12, abs_tol=1e-12):
            ambiguous.discard(refs[i])
    return {hyps[j]: refs[i] for i, j in pairs}, ambiguous


def _recording_mapping(entries: list[dict]):
    """Use only a shared explicit source clock and archive sample coordinates."""
    clock_keys = (
        "source",
        "segment_id",
        "clock_epoch_id",
        "capture_generation",
        "sample_rate",
    )
    first = entries[0]
    identity = (
        first["source_id"],
        first["source_digest"],
        *(first["clock"][k] for k in clock_keys),
    )
    gold, hypothesis, intervals = [], [], []
    for entry in entries:
        require(
            (
                entry["source_id"],
                entry["source_digest"],
                *(entry["clock"][k] for k in clock_keys),
            )
            == identity,
            "missing or ambiguous common recording clock",
        )
        clock, base = entry["clock"], first["clock"]
        require(
            abs(
                (clock["monotonic_start_ns"] - base["monotonic_start_ns"])
                * clock["sample_rate"]
                - (clock["archive_sample_start"] - base["archive_sample_start"])
                * 1_000_000_000
            )
            <= 2 * clock["sample_rate"],
            "ambiguous common recording clock coordinates",
        )
        start = entry["excerpt"]["archive_sample_start"]
        intervals.append(
            (start, start + entry["excerpt"]["sample_count"], entry["excerpt_id"])
        )
        origin = (
            entry["excerpt"]["archive_sample_start"] / entry["clock"]["sample_rate"]
        )
        for key, target in (
            ("gold_segments", gold),
            ("hypothesis_segments", hypothesis),
        ):
            target.extend(
                {**s, "start": s["start"] + origin, "end": s["end"] + origin}
                for s in entry[key]
            )
    # The mapping unions coverage, while scoring counts each excerpt. Reject
    # repeated samples on the validated common clock before deriving a mapping.
    for previous, following in pairwise(sorted(intervals)):
        require(
            previous[1] <= following[0],
            f"overlapping scored excerpts in recording {first['recording_id']}: "
            f"{previous[2]} [{previous[0]}, {previous[1]}) and "
            f"{following[2]} [{following[0]}, {following[1]})",
        )
    refs = sorted({s["speaker"] for s in gold})
    hyps = sorted(
        {s["speaker"] for s in hypothesis},
        key=lambda label: (
            sorted((s["start"], s["end"]) for s in hypothesis if s["speaker"] == label),
            label,
        ),
    )
    overlaps = [[0.0] * len(hyps) for _ in refs]
    boundaries = sorted({s[k] for s in gold + hypothesis for k in ("start", "end")})
    for start, end in pairwise(boundaries):
        r = {s["speaker"] for s in gold if s["start"] <= start < s["end"]}
        h = {s["speaker"] for s in hypothesis if s["start"] <= start < s["end"]}
        for i, speaker in enumerate(refs):
            for j, cluster in enumerate(hyps):
                if speaker in r and cluster in h:
                    overlaps[i][j] += end - start
    return _resolve_mapping(overlaps, refs, hyps)


def diarization(
    gold: list[dict],
    hypothesis: list[dict],
    gold_names: dict[str, str] | None = None,
    hypothesis_names: dict[str, str] | None = None,
    *,
    fixed_correspondence: tuple[dict[str, str], set[str]] | None = None,
) -> dict:
    """Zero-collar overlap DER, optimal JER, speaker count and name confusion.

    Each distinct active speaker contributes time even in overlap. Duplicate
    tracks for one speaker are unioned. DER and JER use separate optimal global
    one-to-one assignments. DER maximizes total overlap and fixes its mapping
    across the whole recording. Name scoring uses that mapping and explicit names.
    """
    validate_segments(gold)
    validate_segments(hypothesis)
    gold_names = {} if gold_names is None else gold_names
    hypothesis_names = {} if hypothesis_names is None else hypothesis_names
    refs = sorted({s["speaker"] for s in gold})
    # Temporal signatures, rather than anonymous names, break assignment ties.
    # Identical signatures are interchangeable for DER; names are separate.
    hyps = sorted(
        {s["speaker"] for s in hypothesis},
        key=lambda label: (
            sorted((s["start"], s["end"]) for s in hypothesis if s["speaker"] == label),
            label,
        ),
    )
    for names, speakers in ((gold_names, refs), (hypothesis_names, hyps)):
        require(
            isinstance(names, dict)
            and set(names) <= set(speakers)
            and all(text(v) for v in names.values()),
            "name labels",
        )
    boundaries = sorted({s[k] for s in gold + hypothesis for k in ("start", "end")})
    cells = []
    overlaps = [[0.0] * len(hyps) for _ in refs]
    ref_time, hyp_time = dict.fromkeys(refs, 0.0), dict.fromkeys(hyps, 0.0)
    for start, end in pairwise(boundaries):
        r = {s["speaker"] for s in gold if s["start"] <= start < s["end"]}
        h = {s["speaker"] for s in hypothesis if s["start"] <= start < s["end"]}
        duration = end - start
        cells.append((duration, r, h))
        for speaker in r:
            ref_time[speaker] += duration
        for speaker in h:
            hyp_time[speaker] += duration
        for i, speaker in enumerate(refs):
            for j, cluster in enumerate(hyps):
                if speaker in r and cluster in h:
                    overlaps[i][j] += duration
    # One maximum-overlap mapping is fixed for every interval in the recording.
    mapping, ambiguous = (
        _resolve_mapping(overlaps, refs, hyps)
        if fixed_correspondence is None
        else fixed_correspondence
    )
    missed = false_alarm = confusion = name_error = name_unknown = name_total = 0.0
    for duration, r, h in cells:
        correct = sum(mapping.get(cluster) in r for cluster in h)
        missed += max(len(r) - len(h), 0) * duration
        false_alarm += max(len(h) - len(r), 0) * duration
        confusion += (min(len(r), len(h)) - correct) * duration
        for speaker in r & gold_names.keys():
            name_total += duration
            cluster = next((c for c in h if mapping.get(c) == speaker), None)
            if (
                speaker in ambiguous
                or cluster is None
                or cluster not in hypothesis_names
            ):
                name_unknown += duration
            elif hypothesis_names[cluster] != gold_names[speaker]:
                name_error += duration
    jaccard = [
        [
            overlaps[i][j] / (ref_time[r] + hyp_time[h] - overlaps[i][j])
            for j, h in enumerate(hyps)
        ]
        for i, r in enumerate(refs)
    ]
    total = sum(ref_time.values())
    matched_jaccard = sum(jaccard[i][j] for i, j in _assignment(jaccard))
    return {
        "der": (missed + false_alarm + confusion) / total if total else None,
        "der_convention": "global_one_to_one_v1",
        "missed": missed,
        "false_alarm": false_alarm,
        "confusion": confusion,
        "gold_speaker_time": total,
        "mapping": mapping,
        "jer": (len(refs) - matched_jaccard) / len(refs) if refs else None,
        "gold_speaker_count": len(refs),
        "hypothesis_speaker_count": len(hyps),
        "count_error": abs(len(refs) - len(hyps)),
        "name_confusion_time": name_error,
        "name_unknown_time": name_unknown,
        "name_speaker_time": name_total,
        "name_confusion": name_error / name_total if name_total else None,
    }


def cosine(left: list[float], right: list[float], compatibility: dict) -> float:
    """Score only finite nonzero supplied vectors with a complete tuple."""
    validate_compatibility(compatibility)
    require(
        isinstance(left, list)
        and isinstance(right, list)
        and len(left) == len(right) == compatibility["dimension"]
        and all(number(v) for v in left + right),
        "vector dimensions/values",
    )
    a, b = math.hypot(*left), math.hypot(*right)
    require(
        a > 0 and b > 0 and math.isfinite(a) and math.isfinite(b), "zero/invalid vector"
    )
    if compatibility["normalization"] == "l2":
        require(abs(a - 1) < 1e-6 and abs(b - 1) < 1e-6, "vector normalization")
    return max(
        -1.0,
        min(
            1.0, math.fsum((x / a) * (y / b) for x, y in zip(left, right, strict=True))
        ),
    )


def recording_interval(rows: list[dict], *, seed: int, repetitions: int = 1000) -> dict:
    """Seeded percentile ratio bootstrap, resampling entire recording groups.

    Rows contain recording_id, numerator, denominator. Multiple excerpts of
    one recording are aggregated before resampling; never independent samples.
    """
    require(integer(seed) and integer(repetitions, 100), "bootstrap configuration")
    require(isinstance(rows, list) and bool(rows), "missing interval rows")
    grouped: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for row in rows:
        require(
            isinstance(row, dict)
            and text(row.get("recording_id"))
            and number(row.get("numerator"))
            and row["numerator"] >= 0
            and number(row.get("denominator"))
            and row["denominator"] >= 0,
            "interval row",
        )
        group = grouped[row["recording_id"]]
        group[0] += row["numerator"]
        group[1] += row["denominator"]
    require(
        len(grouped) >= MIN_RECORDING_GROUPS,
        "insufficient independent recording groups",
    )
    groups = [grouped[key] for key in sorted(grouped)]
    require(all(g[1] > 0 for g in groups), "zero recording denominator")
    rng = random.Random(seed)
    samples = []
    for _ in range(repetitions):
        selected = [rng.choice(groups) for _ in groups]
        samples.append(
            math.fsum(g[0] for g in selected) / math.fsum(g[1] for g in selected)
        )
    samples.sort()
    return {
        "estimate": math.fsum(g[0] for g in groups) / math.fsum(g[1] for g in groups),
        "lower": samples[int((repetitions - 1) * 0.025)],
        "upper": samples[math.ceil((repetitions - 1) * 0.975)],
        "confidence": 0.95,
        "seed": seed,
        "repetitions": repetitions,
        "recording_groups": len(groups),
    }


def score_corpus(value: dict) -> dict[str, Any]:
    """Validate first; qualify arithmetic only when held-out groups suffice."""
    try:
        validate_corpus(value)
        results, lexical, speaker = [], [], []
        grouped = defaultdict(list)
        for entry in value["entries"]:
            if entry["partition"] == "held_out":
                grouped[entry["recording_id"]].append(entry)
        correspondences = {
            recording: _recording_mapping(entries)
            for recording, entries in grouped.items()
        }
        for entry in value["entries"]:
            if entry["partition"] != "held_out":
                continue
            words = wer(entry["reference_words"], entry["hypothesis_words"])
            turns = diarization(
                entry["gold_segments"],
                entry["hypothesis_segments"],
                entry["gold_names"],
                entry["hypothesis_names"],
                fixed_correspondence=correspondences[entry["recording_id"]],
            )
            results.append(
                {
                    "recording_id": entry["recording_id"],
                    "wer": words,
                    "diarization": turns,
                }
            )
            lexical.append(
                {
                    "recording_id": entry["recording_id"],
                    "numerator": words["S"] + words["D"] + words["I"],
                    "denominator": words["N"],
                }
            )
            speaker.append(
                {
                    "recording_id": entry["recording_id"],
                    "numerator": turns["missed"]
                    + turns["false_alarm"]
                    + turns["confusion"],
                    "denominator": turns["gold_speaker_time"],
                }
            )
        return {
            "status": "QUALIFIED_SYNTHETIC",
            "evidence_boundary": "schema/arithmetic only",
            "entries": results,
            "wer_interval": recording_interval(lexical, seed=value["seed"]),
            "der_interval": recording_interval(speaker, seed=value["seed"]),
        }
    except (EvidenceError, ValueError, TypeError, KeyError, OverflowError) as exc:
        return {"status": "UNQUALIFIED", "reason": str(exc)}

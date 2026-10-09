"""Calibrate the live mid-line speaker split similarity threshold.

Builds deterministic synthetic lines from LibriSpeech test-clean by joining two
utterances into one 3-12 s line with a 0.1-0.3 s silence gap: positives join
two speakers, negatives join one speaker twice. Because the corpus has no
forced alignment, each utterance's word times are distributed uniformly over
its duration (word ``i`` of ``n`` spans ``[i / n, (i + 1) / n]`` of it).

For every candidate threshold this runs the detector's pure change-point
function (``live_speaker_changes.change_word_indexes``) over embeddings from
the real ``ProcessEmbedder``: a positive is a hit when a split lands within one
word of the true join, and any split on a negative is a false positive. The
selected threshold keeps precision at or above ``PRECISION_FLOOR`` and has the
best F0.5 (precision weighted over recall). Model loading stays behind ``main()``; importing this module
loads no model and needs no corpus.

Usage::

    .venv/bin/python benchmarks/live_split_calibration.py --pairs 200
    .venv/bin/python benchmarks/live_split_calibration.py --check \
        .logs/live-split-calibration/results.json
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf

from scarecrow.live_speaker_changes import (
    SPLIT_HOP_SECONDS,
    SPLIT_MAX_WINDOWS,
    SPLIT_WINDOW_SECONDS,
    change_word_indexes,
)

try:
    from .build_librispeech_mix_corpus import RATE, Utterance, discover, read_pcm
except ImportError:  # executed as a script: benchmarks/ is on sys.path
    from build_librispeech_mix_corpus import (  # type: ignore[no-redef]
        RATE,
        Utterance,
        discover,
        read_pcm,
    )

ROOT = Path(__file__).resolve().parents[1]
DATA_ROOT = ROOT / "benchmarks/data/LibriSpeech/test-clean"
DEFAULT_OUT = ROOT / ".logs/live-split-calibration/results.json"
DEFAULT_PAIRS = 200
DEFAULT_SEED = 2405
PRECISION_FLOOR = 0.9
THRESHOLDS = [round(0.30 + 0.05 * step, 2) for step in range(11)]  # 0.30..0.80
MIN_LINE_SECONDS, MAX_LINE_SECONDS = 3.0, 12.0
GAP_SECONDS = (0.1, 0.3)
MIN_UTTERANCE_SECONDS, MAX_UTTERANCE_SECONDS = 1.2, 5.0
PAIR_ATTEMPTS = 200


@dataclass(frozen=True)
class _Clip:
    uid: str
    words: tuple[str, ...]
    pcm: np.ndarray


@dataclass(frozen=True)
class _Case:
    pcm: np.ndarray
    words: list[tuple[float, float, str]]
    join: int
    positive: bool


def eligible_pool(data_root: Path) -> dict[str, list[Utterance]]:
    """Utterances of 1.2-5 s grouped by speaker; keep speakers with at least 2."""
    pool: dict[str, list[Utterance]] = {}
    for speaker, chapters in sorted(discover(data_root).items()):
        chosen = []
        for chapter in sorted(chapters):
            for utterance in chapters[chapter]:
                info = sf.info(str(utterance.path))
                length = info.frames / float(info.samplerate)
                if (
                    info.samplerate == RATE
                    and MIN_UTTERANCE_SECONDS <= length <= MAX_UTTERANCE_SECONDS
                ):
                    chosen.append(utterance)
        if len(chosen) >= 2:
            pool[speaker] = chosen
    return pool


def _pick(
    rng: random.Random,
    utterances: list[Utterance],
    cache: dict[str, np.ndarray],
    exclude: str | None = None,
) -> _Clip:
    for _ in range(4 * len(utterances)):
        utterance = utterances[rng.randrange(len(utterances))]
        if exclude is not None and utterance.uid == exclude:
            continue
        pcm = cache.get(utterance.uid)
        if pcm is None:
            pcm = read_pcm(utterance.path)
            cache[utterance.uid] = pcm
        return _Clip(utterance.uid, tuple(utterance.words), pcm)
    raise RuntimeError("no alternative utterance in the pool")


def _word_spans(
    words: tuple[str, ...], start: float, duration: float
) -> list[tuple[float, float, str]]:
    """Uniform word times: word i of n occupies [i / n, (i + 1) / n] of the clip."""
    step = duration / max(1, len(words))
    return [
        (start + index * step, start + (index + 1) * step, str(word))
        for index, word in enumerate(words)
    ]


def _case(
    rng: random.Random,
    speakers: list[str],
    pool: dict[str, list[Utterance]],
    cache: dict[str, np.ndarray],
    *,
    positive: bool,
) -> _Case:
    for _ in range(PAIR_ATTEMPTS):
        first_speaker = speakers[rng.randrange(len(speakers))]
        if positive:
            others = [speaker for speaker in speakers if speaker != first_speaker]
            second_speaker = others[rng.randrange(len(others))]
        else:
            second_speaker = first_speaker
        first = _pick(rng, pool[first_speaker], cache)
        second = _pick(rng, pool[second_speaker], cache, exclude=first.uid)
        gap = rng.uniform(*GAP_SECONDS)
        head, tail = len(first.pcm) / RATE, len(second.pcm) / RATE
        if not MIN_LINE_SECONDS <= head + gap + tail <= MAX_LINE_SECONDS:
            continue
        silence = np.zeros(int(gap * RATE), np.float32)
        pcm = np.concatenate((first.pcm, silence, second.pcm))
        words = _word_spans(first.words, 0.0, head)
        words += _word_spans(second.words, head + len(silence) / RATE, tail)
        return _Case(
            pcm.astype(np.float32, copy=False), words, len(first.words), positive
        )
    raise RuntimeError("could not build a calibration line")


def _window_vectors(embedder, pcm: np.ndarray) -> list[np.ndarray]:
    width, hop = int(SPLIT_WINDOW_SECONDS * RATE), int(SPLIT_HOP_SECONDS * RATE)
    count = int((len(pcm) - width) // hop) + 1
    return [
        embedder.embed(pcm[index * hop : index * hop + width], RATE)
        for index in range(min(SPLIT_MAX_WINDOWS, count))
    ]


def calibrate(pairs: int, data_root: Path, seed: int, progress=print) -> dict:
    """Embed every case once and score each threshold; loads the model here."""
    from scarecrow.live_speaker_detection import ProcessEmbedder

    rng = random.Random(f"{seed}:live-split")
    pool = eligible_pool(data_root)
    speakers = sorted(pool)
    if len(speakers) < 2:
        raise RuntimeError(f"need two speakers with utterances in {data_root}")
    cache: dict[str, np.ndarray] = {}
    cases = [_case(rng, speakers, pool, cache, positive=True) for _ in range(pairs)]
    cases += [_case(rng, speakers, pool, cache, positive=False) for _ in range(pairs)]
    scores = {threshold: [0, 0, 0] for threshold in THRESHOLDS}
    embedder = ProcessEmbedder()
    try:
        for index, case in enumerate(cases, 1):
            vectors = _window_vectors(embedder, case.pcm)
            duration = len(case.pcm) / RATE
            for threshold in THRESHOLDS:
                at_words = change_word_indexes(
                    vectors, case.words, duration, similarity=threshold
                )
                if case.positive:
                    scores[threshold][2] += 1
                    if any(abs(gap - case.join) <= 1 for gap in at_words):
                        scores[threshold][0] += 1
                elif at_words:
                    scores[threshold][1] += 1
            if progress and index % 25 == 0:
                progress(f"[{index}/{len(cases)}] lines embedded")
    finally:
        embedder.close()
    return _summarize(scores, pairs, seed)


def _f_half(row: dict) -> float:
    """F0.5: a false split shows the owner a wrong row, so precision counts double."""
    precision, recall = row["precision"], row["recall"]
    denominator = 0.25 * precision + recall
    return 1.25 * precision * recall / denominator if denominator else 0.0


def _summarize(scores: dict, pairs: int, seed: int) -> dict:
    rows = []
    for threshold in THRESHOLDS:
        hits, false_positives, positives = scores[threshold]
        predicted = hits + false_positives
        rows.append(
            {
                "threshold": threshold,
                "precision": round(hits / predicted, 4) if predicted else 0.0,
                "recall": round(hits / positives, 4) if positives else 0.0,
                "hits": hits,
                "false_positives": false_positives,
                "positives": positives,
            }
        )
    eligible = [row for row in rows if row["precision"] >= PRECISION_FLOOR]
    selected = (
        max(eligible, key=lambda row: (_f_half(row), -row["threshold"]))
        if eligible
        else None
    )
    return {
        "seed": seed,
        "pairs": pairs,
        "thresholds": rows,
        "selected": selected["threshold"] if selected else None,
        "precision": selected["precision"] if selected else None,
        "recall": selected["recall"] if selected else None,
    }


def check_results(path: Path) -> int:
    """Exit 0 only when the recorded selection matches the module constant."""
    from scarecrow.live_speaker_detection import SPLIT_SIMILARITY

    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"live-split calibration check failed: {exc}", file=sys.stderr)
        return 1
    selected, precision = data.get("selected"), data.get("precision")
    matches = (
        isinstance(selected, (int, float))
        and not isinstance(selected, bool)
        and abs(float(selected) - SPLIT_SIMILARITY) < 1e-9
    )
    precise = (
        isinstance(precision, (int, float))
        and not isinstance(precision, bool)
        and float(precision) >= PRECISION_FLOOR
    )
    ok = matches and precise
    print(
        f"live-split calibration check {'ok' if ok else 'failed'}: "
        f"selected={selected} precision={precision} "
        f"module SPLIT_SIMILARITY={SPLIT_SIMILARITY}"
    )
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=DEFAULT_PAIRS)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--check", type=Path, metavar="PATH")
    parser.add_argument("--data-root", type=Path, default=DATA_ROOT)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    args = parser.parse_args(argv)
    if args.check is not None:
        return check_results(args.check)
    if args.pairs < 1:
        parser.error("--pairs must be at least 1")
    results = calibrate(
        args.pairs,
        args.data_root,
        args.seed,
        progress=lambda message: print(message, file=sys.stderr, flush=True),
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(results, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

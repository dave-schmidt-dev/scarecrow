"""LibriSpeech mix corpus builder: determinism and partition hygiene on a tiny tree."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from benchmarks._pipeline_qualification.manifest import validate_corpus
from benchmarks.build_librispeech_mix_corpus import RATE, Config, build

SPEAKERS = [f"{100 + i}" for i in range(10)]


def _make_tree(root: Path) -> None:
    """Ten speakers x two chapters x four 3-5 s noise utterances."""
    rng = np.random.default_rng(7)
    for spk in SPEAKERS:
        for chap in ("1", "2"):
            folder = root / spk / f"{spk}{chap}"
            folder.mkdir(parents=True)
            lines = []
            for n in range(4):
                uid = f"{spk}-{spk}{chap}-{n:04d}"
                seconds = 3 + (n % 3)
                pcm = (rng.standard_normal(seconds * RATE) * 0.05).astype("float32")
                sf.write(folder / f"{uid}.flac", pcm, RATE, subtype="PCM_16")
                lines.append(f"{uid} WORD{n} OF {spk} CHAPTER {chap}")
            (folder / f"{spk}-{spk}{chap}.trans.txt").write_text("\n".join(lines))


@pytest.fixture(scope="module")
def tree(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("ls") / "test-clean"
    _make_tree(root)
    return root


def _cfg(tree: Path, out: Path) -> Config:
    return replace(
        Config(),
        data_root=tree,
        out_dir=out,
        calibration_mixes=2,
        held_out_mixes=3,
        held_only_speakers=3,
        shared_speakers=3,
        min_seconds=25.0,
        max_seconds=30.0,
        min_speakers=2,
        max_speakers=3,
        held_only_per_mix=1,
    )


@pytest.fixture(scope="module")
def built(tree, tmp_path_factory):
    out = tmp_path_factory.mktemp("out")
    corpus = build(_cfg(tree, out), progress=lambda _m: None)
    return out, corpus


def _chapters(corpus: dict, partition: str) -> set[str]:
    return {
        s["utterance_id"].rsplit("-", 1)[0]
        for e in corpus["entries"]
        if e["partition"] == partition
        for s in e["gold_segments"]
    }


def _speakers(corpus: dict, partition: str) -> set[str]:
    return {
        s["speaker"]
        for e in corpus["entries"]
        if e["partition"] == partition
        for s in e["gold_segments"]
    }


def test_valid_and_deterministic(tree, built, tmp_path):
    out, corpus = built
    validate_corpus(corpus)
    again = tmp_path / "again"
    build(_cfg(tree, again), progress=lambda _m: None)
    names = sorted(p.name for p in out.iterdir())
    assert names == sorted(p.name for p in again.iterdir())
    for name in names:
        assert (out / name).read_bytes() == (again / name).read_bytes()


def test_idempotent_rebuild_rewrites_nothing(tree, built):
    out, _ = built
    before = {p.name: p.stat().st_mtime_ns for p in out.iterdir()}
    lines: list[str] = []
    build(_cfg(tree, out), progress=lines.append)
    assert {p.name: p.stat().st_mtime_ns for p in out.iterdir()} == before
    assert all("unchanged" in line for line in lines)


def test_chapters_disjoint_and_held_out_only_speakers(built):
    _, corpus = built
    assert _chapters(corpus, "calibration").isdisjoint(_chapters(corpus, "held_out"))
    only = set(corpus["construction"]["held_only_speakers"])
    assert len(only) == 3
    assert only.isdisjoint(_speakers(corpus, "calibration"))
    assert only & _speakers(corpus, "held_out")


def test_gold_intervals_inside_excerpt(built):
    _, corpus = built
    for entry in corpus["entries"]:
        duration = entry["excerpt"]["sample_count"] / entry["clock"]["sample_rate"]
        assert entry["clock"]["sample_rate"] == RATE
        for seg in entry["gold_segments"]:
            assert 0 <= seg["start"] < seg["end"] <= duration
        assert entry["reference_words"] == [
            w for s in entry["gold_segments"] for w in s["words"]
        ]
        assert set(entry["gold_names"]) == {
            s["speaker"] for s in entry["gold_segments"]
        }


def test_no_cross_partition_digest_reuse(built):
    out, corpus = built
    seen: dict[str, str] = {}
    for entry in corpus["entries"]:
        keys = (
            entry["recording_id"],
            entry["source_digest"],
            entry["excerpt_digest"],
            entry["excerpt"]["pcm_digest"],
        )
        for key in keys:
            assert seen.setdefault(key, entry["partition"]) == entry["partition"]
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["artifact_hashes"] == corpus["artifact_hashes"]

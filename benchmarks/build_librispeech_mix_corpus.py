"""Build a public multi-speaker qualification corpus from LibriSpeech test-clean.

Stitches real LibriSpeech utterances (CC-BY-4.0) into long mono 16 kHz mixes
with natural gaps and short overlaps, and emits a corpus manifest in the
``benchmarks/_pipeline_qualification`` schema.  Gold is exact by construction:
speaker intervals are the placed utterance extents (half-open, relative to
frame 0), words come from the LibriSpeech ``*.trans.txt`` files and gold names
are the LibriSpeech speaker IDs.

Headless and deterministic: stdlib + numpy + soundfile only; no model is loaded
and nothing is downloaded.  Re-running with the same inputs rewrites no file.

Usage::

    .venv/bin/python benchmarks/build_librispeech_mix_corpus.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from collections import defaultdict
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
import soundfile as sf

try:
    from ._pipeline_qualification.manifest import (
        SCHEMA_HASH,
        digest,
        validate_corpus,
    )
except ImportError:  # executed as a script: benchmarks/ is on sys.path
    from _pipeline_qualification.manifest import (  # type: ignore[no-redef]
        SCHEMA_HASH,
        digest,
        validate_corpus,
    )

ROOT = Path(__file__).resolve().parents[1]
RATE = 16000  # canonical rate: LibriSpeech native, f32le mono (manifest.py)
PAGE_BYTES = 65536  # manifest.py page cap (raw bytes per page)
EVIDENCE_KIND = "librispeech_derived_construction"
ANNOTATOR = "LibriSpeech test-clean (OpenSLR 12, CC-BY-4.0) transcripts and speaker IDs"


@dataclass(frozen=True)
class Config:
    """Builder parameters; defaults match plan task 32.1."""

    data_root: Path = ROOT / "benchmarks/data/LibriSpeech/test-clean"
    out_dir: Path = ROOT / ".logs/pipeline-qualification/corpus-librispeech-mix"
    seed: int = 3201
    calibration_mixes: int = 5
    held_out_mixes: int = 5
    held_only_speakers: int = 8
    shared_speakers: int = 12
    min_seconds: float = 490.0
    max_seconds: float = 560.0
    min_speakers: int = 4
    max_speakers: int = 6
    held_only_per_mix: int = 2
    overlap_probability: float = 0.15


@dataclass(frozen=True)
class Utterance:
    """One LibriSpeech utterance."""

    uid: str
    speaker: str
    chapter: str
    path: Path
    words: tuple[str, ...]


def compatibility() -> dict:
    """Gold-only compatibility tuple; no embedding model is bound to this corpus."""
    return dict(
        model_id="librispeech-gold-only",
        checkpoint_revision="none",
        dimension=1,
        normalization="none",
        extraction_kind="exact_excerpt",
        preprocessing_revision="librispeech-mix-v1",
        scoring_revision="unbound",
        calibration_receipt_id="unbound-corpus-authoring",
    )


def discover(root: Path) -> dict[str, dict[str, list[Utterance]]]:
    """Return {speaker: {chapter: [utterances]}} from the LibriSpeech tree."""
    tree: dict[str, dict[str, list[Utterance]]] = defaultdict(dict)
    for trans in sorted(root.glob("*/*/*.trans.txt")):
        chapter_dir = trans.parent
        speaker, chapter = chapter_dir.parent.name, chapter_dir.name
        rows = []
        for line in trans.read_text(encoding="utf-8").splitlines():
            uid, _, transcript = line.partition(" ")
            flac = chapter_dir / f"{uid}.flac"
            if uid and transcript.strip() and flac.exists():
                rows.append(
                    Utterance(
                        uid, speaker, chapter, flac, tuple(transcript.lower().split())
                    )
                )
        if rows:
            tree[speaker][chapter] = rows
    return tree


def split_speakers(tree: dict, cfg: Config) -> dict:
    """Assign speakers/chapters to partitions.

    Held-out-only speakers never appear in calibration.  Shared speakers have
    chapters on both sides (disjoint).  Everyone else is calibration-only.
    """
    rng = random.Random(f"{cfg.seed}:speakers")
    speakers = sorted(tree)
    rng.shuffle(speakers)
    multi = [s for s in speakers if len(tree[s]) >= 2]
    shared = multi[: cfg.shared_speakers]
    rest = [s for s in speakers if s not in shared]
    held_only = rest[: cfg.held_only_speakers]
    cal_only = rest[cfg.held_only_speakers :]
    cal: dict[str, list[str]] = {}
    held: dict[str, list[str]] = {}
    for s in shared:
        chapters = sorted(tree[s])
        cal[s] = chapters[:1]
        held[s] = chapters[1:]
    for s in cal_only:
        cal[s] = sorted(tree[s])
    for s in held_only:
        held[s] = sorted(tree[s])
    return dict(
        calibration=cal,
        held_out=held,
        shared=shared,
        held_only=held_only,
        cal_only=cal_only,
    )


def pick_speakers(partition: str, index: int, plan: dict, cfg: Config) -> list[str]:
    """Deterministically choose the speaker set for one mix."""
    rng = random.Random(f"{cfg.seed}:{partition}:{index}:speakers")
    count = rng.randint(cfg.min_speakers, cfg.max_speakers)
    if partition == "held_out":
        pool = plan["held_only"]
        take = min(cfg.held_only_per_mix, len(pool), count)
        chosen = [pool[(index * take + k) % len(pool)] for k in range(take)]
        others = [s for s in plan["shared"] if s not in chosen]
    else:
        chosen = []
        others = list(plan["calibration"])
    rng.shuffle(others)
    chosen += others[: count - len(chosen)]
    return sorted(dict.fromkeys(chosen))


def read_pcm(path: Path) -> np.ndarray:
    """Read a mono 16 kHz utterance as float32 (exact int16 / 32768)."""
    data, rate = sf.read(path, dtype="float32", always_2d=False)
    if rate != RATE or data.ndim != 1:
        raise ValueError(f"{path}: expected mono {RATE} Hz, got {rate} Hz")
    return data


def build_mix(
    partition: str,
    index: int,
    speakers: list[str],
    pools: dict[str, list[Utterance]],
    cfg: Config,
) -> tuple[np.ndarray, list[dict]]:
    """Place utterances turn by turn; return PCM and gold segments."""
    rng = random.Random(f"{cfg.seed}:{partition}:{index}:layout")
    target = int(rng.uniform(cfg.min_seconds, cfg.max_seconds) * RATE)
    queues = {s: list(pools[s]) for s in speakers}
    for q in queues.values():
        rng.shuffle(q)
    clips: list[tuple[int, np.ndarray, Utterance]] = []
    cursor = 0  # end sample of the latest placed utterance
    prev: tuple[int, int] | None = None
    previous_speaker = None
    while cursor < target:
        live = [s for s in speakers if queues[s] and s != previous_speaker]
        live = live or [s for s in speakers if queues[s]]
        if not live:
            raise RuntimeError(f"{partition} mix {index}: ran out of utterances")
        speaker = rng.choice(live)
        utt = queues[speaker].pop()
        pcm = read_pcm(utt.path)
        length = len(pcm)
        gap = rng.uniform(0.3, 1.6) if rng.random() > 0.1 else rng.uniform(2.0, 3.5)
        start = cursor + int(gap * RATE)
        if prev and clips and rng.random() < cfg.overlap_probability:
            span = int(0.4 * min(prev[1] - prev[0], length))
            if span > RATE // 4:
                start = prev[1] - int(rng.uniform(0.25 * RATE, span))
        if not clips:
            start = int(0.5 * RATE)
        clips.append((start, pcm, utt))
        prev = (start, start + length)
        cursor = max(cursor, start + length)
        previous_speaker = speaker
    total = cursor + int(0.5 * RATE)
    mix = np.zeros(total, dtype=np.float32)
    segments = []
    for start, pcm, utt in sorted(clips, key=lambda c: (c[0], c[2].uid)):
        mix[start : start + len(pcm)] += pcm
        segments.append(
            dict(
                start=start / RATE,
                end=(start + len(pcm)) / RATE,
                speaker=utt.speaker,
                utterance_id=utt.uid,
                words=list(utt.words),
            )
        )
    peak = float(np.max(np.abs(mix)))
    if peak > 0.99:
        mix *= np.float32(0.99 / peak)
    return mix, segments


def seal(value: dict, key: str) -> dict:
    """Attach a self-binding digest."""
    value[key] = digest({k: v for k, v in value.items() if k != key})
    return value


def make_entry(
    partition: str, index: int, pcm: np.ndarray, segments: list[dict], cfg: Config
) -> tuple[dict, bytes]:
    """Build one corpus entry for a mix; returns (entry, raw f32le bytes)."""
    raw = pcm.astype("<f4").tobytes()
    pcm_hash = hashlib.sha256(raw).hexdigest()
    name = f"librispeech-mix-{partition.replace('_', '-')}-{index:02d}"
    source, artifact, samples = f"{name}-source", f"{name}-excerpt", len(pcm)
    clock = dict(
        schema_version=1,
        recording_id=name,
        capture_generation=0,
        clock_epoch_id=f"{name}-epoch",
        source="mic",
        segment_id=f"{name}-segment",
        audio_asset_id=source,
        sample_rate=RATE,
        channel_layout=["mic"],
        archive_sample_start=0,
        sample_count=samples,
        monotonic_start_ns=0,
        monotonic_end_ns=samples * 1_000_000_000 // RATE,
        routing_revision="librispeech-mix-no-routing",
        aec_revision="librispeech-mix-no-aec",
        availability="available",
        config_digest=digest({"seed": cfg.seed, "builder": "librispeech-mix-v1"}),
    )
    projection = seal(
        dict(
            schema_version=1,
            recording_id=name,
            base_revision=0,
            current_revision=1,
            source_prefix=source,
            source_checkpoint={"mix": name},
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
    pages, offset = [], 0
    while offset < len(raw):
        count = min(PAGE_BYTES, len(raw) - offset)
        pages.append(
            dict(
                artifact_id=artifact,
                pcm_digest=pcm_hash,
                cursor=len(pages),
                offset=offset,
                byte_count=count,
            )
        )
        offset += count
    speakers = sorted({s["speaker"] for s in segments})
    excerpt = seal(
        dict(
            schema_version=1,
            recording_id=name,
            audio_asset_id=source,
            source_digest=pcm_hash,
            archive_sample_start=0,
            sample_count=samples,
            sample_rate=RATE,
            channel_layout=["mic"],
            artifact_id=artifact,
            pcm_digest=pcm_hash,
            pcm_format="f32le_interleaved",
            compatibility=compatibility(),
            membership=dict(
                speaker_id=speakers[0], evidence_kind="exact_excerpt", confirmed=True
            ),
            pages=pages,
        ),
        "excerpt_digest",
    )
    provenance = dict(
        annotation_id=f"{name}-gold",
        annotator=ANNOTATOR,
        evidence_kind=EVIDENCE_KIND,
    )
    entry = dict(
        recording_id=name,
        partition=partition,
        source_id=source,
        source_digest=pcm_hash,
        excerpt_id=artifact,
        excerpt_digest=excerpt["excerpt_digest"],
        clock=clock,
        span_map=dict(frozen=True, spans=[clock], digest=digest([clock])),
        projection=projection,
        excerpt=excerpt,
        reference_words=[w for s in segments for w in s["words"]],
        hypothesis_words=[],
        gold_segments=segments,
        hypothesis_segments=[],
        gold_names={s: s for s in speakers},
        hypothesis_names={},
        provenance=provenance,
    )
    entry["gold_digest"] = digest(
        {
            k: entry[k]
            for k in ("reference_words", "gold_segments", "gold_names", "provenance")
        }
    )
    return entry, raw


def write_if_changed(path: Path, data: bytes) -> bool:
    """Idempotent write; returns True when the file changed."""
    if path.exists() and path.read_bytes() == data:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    return True


def build(cfg: Config, progress=print) -> dict:
    """Build every mix and the manifest; return the corpus dict."""
    tree = discover(cfg.data_root)
    plan = split_speakers(tree, cfg)
    entries, hashes = [], {}
    jobs = [("calibration", i) for i in range(cfg.calibration_mixes)] + [
        ("held_out", i) for i in range(cfg.held_out_mixes)
    ]
    for n, (partition, index) in enumerate(jobs, 1):
        speakers = pick_speakers(partition, index, plan, cfg)
        pools = {
            s: [u for c in plan[partition][s] for u in tree[s][c]] for s in speakers
        }
        pcm, segments = build_mix(partition, index, speakers, pools, cfg)
        entry, raw = make_entry(partition, index, pcm, segments, cfg)
        changed = write_if_changed(cfg.out_dir / f"{entry['recording_id']}.f32le", raw)
        hashes[entry["source_id"]] = entry["source_digest"]
        hashes[entry["excerpt_id"]] = entry["excerpt_digest"]
        entries.append(entry)
        progress(
            f"[{n}/{len(jobs)}] {entry['recording_id']}: {len(pcm) / RATE / 60:.2f} min, "
            f"{len(speakers)} speakers, {len(segments)} utterances, "
            f"{'written' if changed else 'unchanged'}"
        )
    corpus = dict(
        schema_version=1,
        schema_hash=SCHEMA_HASH,
        compatibility=compatibility(),
        expected_compatibility=compatibility(),
        artifact_hashes=hashes,
        entries=entries,
        seed=cfg.seed,
        construction=dict(
            source="LibriSpeech test-clean (OpenSLR 12), CC-BY-4.0",
            builder="benchmarks/build_librispeech_mix_corpus.py",
            pcm_files="<recording_id>.f32le: raw float32 little-endian mono, 16 kHz",
            held_only_speakers=sorted(plan["held_only"]),
            shared_speakers=sorted(plan["shared"]),
            calibration_only_speakers=sorted(plan["cal_only"]),
        ),
    )
    validate_corpus(corpus)
    data = json.dumps(corpus, sort_keys=True, indent=1, allow_nan=False) + "\n"
    changed = write_if_changed(cfg.out_dir / "manifest.json", data.encode("utf-8"))
    progress(f"manifest.json: {'written' if changed else 'unchanged'}")
    return corpus


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    p = argparse.ArgumentParser(description=__doc__)
    d = Config()
    p.add_argument("--data-root", type=Path, default=d.data_root)
    p.add_argument("--out-dir", type=Path, default=d.out_dir)
    p.add_argument("--seed", type=int, default=d.seed)
    p.add_argument("--calibration-mixes", type=int, default=d.calibration_mixes)
    p.add_argument("--held-out-mixes", type=int, default=d.held_out_mixes)
    a = p.parse_args(argv)
    cfg = replace(
        d,
        data_root=a.data_root,
        out_dir=a.out_dir,
        seed=a.seed,
        calibration_mixes=a.calibration_mixes,
        held_out_mixes=a.held_out_mixes,
    )
    build(cfg, progress=lambda m: print(m, file=sys.stderr, flush=True))
    print(cfg.out_dir / "manifest.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

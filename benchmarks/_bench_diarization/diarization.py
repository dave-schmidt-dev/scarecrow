"""
Load the pyannote pipeline, run diarization on one file, and flag degenerate outputs.
"""

from __future__ import annotations

import time
from pathlib import Path

from .models import AudioFile, DiarResult, SpeakerSegment, SpeakerStats
from .resources import ResourceMonitor, peak_rss

# ---------------------------------------------------------------------------
# Diarization
# ---------------------------------------------------------------------------


def load_pipeline(model_id: str, device: str, hf_token: str):
    """Load a pyannote diarization pipeline."""
    from pyannote.audio import Pipeline

    print(f"  Loading pipeline: {model_id} (device={device})")
    t0 = time.perf_counter()
    pipeline = Pipeline.from_pretrained(model_id, token=hf_token)
    load_time = time.perf_counter() - t0
    print(f"  Pipeline loaded in {load_time:.1f}s")

    if device != "cpu":
        import torch

        pipeline.to(torch.device(device))
        print(f"  Moved to {device}")

    return pipeline, load_time


def run_diarization(
    pipeline,
    audio_path: Path,
    audio_file: AudioFile,
    num_speakers: int | None,
    effective_duration: float | None = None,
) -> DiarResult:
    """Run diarization on one audio file."""
    monitor = ResourceMonitor(interval=0.5)
    monitor.start()

    kwargs = {}
    if num_speakers is not None:
        kwargs["num_speakers"] = num_speakers

    # Progress hook — prints each pipeline step as it completes
    def _progress_hook(step_name, step_artefact, file, **kw):
        elapsed = time.perf_counter() - t0
        print(f"    [{elapsed:6.1f}s] {step_name}", flush=True)

    kwargs["hook"] = _progress_hook

    t0 = time.perf_counter()
    output = pipeline(str(audio_path), **kwargs)
    wall_time = time.perf_counter() - t0

    snapshots = monitor.stop()
    rss = peak_rss(snapshots)

    # pyannote 4.0 returns DiarizeOutput; extract the Annotation
    annotation = getattr(output, "speaker_diarization", output)

    # Extract segments
    segments: list[SpeakerSegment] = []
    for turn, _, speaker in annotation.itertracks(yield_label=True):
        segments.append(SpeakerSegment(start=turn.start, end=turn.end, speaker=speaker))

    # Compute per-speaker stats
    speakers: dict[str, list[SpeakerSegment]] = {}
    for seg in segments:
        speakers.setdefault(seg.speaker, []).append(seg)

    stats: list[SpeakerStats] = []
    for spk, segs in sorted(speakers.items()):
        durations = [s.duration for s in segs]
        stats.append(
            SpeakerStats(
                speaker=spk,
                speech_time_s=sum(durations),
                segment_count=len(segs),
                avg_duration_s=sum(durations) / len(durations),
                min_duration_s=min(durations),
                max_duration_s=max(durations),
            )
        )

    total_speech = sum(s.speech_time_s for s in stats)
    duration = effective_duration or audio_file.duration_s
    coverage = (total_speech / duration * 100) if duration > 0 else 0.0

    # Degenerate flags
    flags = _compute_flags(stats, num_speakers)

    return DiarResult(
        audio_file=audio_file,
        segments=segments,
        speaker_count=len(speakers),
        speaker_stats=stats,
        total_speech_s=total_speech,
        coverage_pct=min(coverage, 100.0),  # can exceed 100% with overlap
        wall_time_s=wall_time,
        rss_peak_mb=rss,
        flags=flags,
    )


def _compute_flags(
    stats: list[SpeakerStats], expected_speakers: int | None
) -> list[str]:
    flags = []
    if not stats:
        flags.append("NO_SPEECH: no speakers detected")
        return flags

    total = sum(s.speech_time_s for s in stats)
    if total > 0:
        dominant_pct = max(s.speech_time_s for s in stats) / total * 100
        if dominant_pct > 90 and len(stats) > 1:
            flags.append(f"DOMINANT: one speaker has {dominant_pct:.0f}% of speech")

    if expected_speakers is not None and len(stats) != expected_speakers:
        flags.append(
            f"COUNT_MISMATCH: detected {len(stats)}, expected {expected_speakers}"
        )

    if len(stats) == 1 and expected_speakers is not None and expected_speakers > 1:
        flags.append("SINGLE_SPEAKER: only 1 speaker on multi-speaker audio")

    # Over-fragmentation: median segment < 1s
    all_durations = []
    for s in stats:
        all_durations.extend(
            [s.min_duration_s] * 1
        )  # approximate; use per-segment data
    # Better: check avg across all speakers
    all_seg_counts = sum(s.segment_count for s in stats)
    if total > 0 and all_seg_counts > 0:
        median_approx = total / all_seg_counts
        if median_approx < 1.0:
            flags.append(f"FRAGMENTED: avg segment {median_approx:.1f}s (< 1s)")

    return flags

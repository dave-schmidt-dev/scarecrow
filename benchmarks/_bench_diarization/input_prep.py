"""
Discover session audio/transcript files and prepare audio (downmix/clip) for the
pipeline.
"""

from __future__ import annotations

import json
from pathlib import Path

import soundfile as sf

from .models import AudioFile, TranscriptEntry

# ---------------------------------------------------------------------------
# Session discovery
# ---------------------------------------------------------------------------


def discover_audio_files(session_dir: Path, channels: str) -> list[AudioFile]:
    """Find mic and/or sys audio files in a session directory."""
    files: list[AudioFile] = []

    # Patterns: audio.flac, audio_seg2.flac, audio.wav, etc.
    for suffix in (".flac", ".wav"):
        # Mic files
        if channels in ("mic", "both"):
            mic_main = session_dir / f"audio{suffix}"
            if mic_main.exists():
                files.append(_make_audio_file(mic_main, "mic", 1))
            # Segments: audio_seg2.flac, audio_seg3.flac, ...
            for seg_file in sorted(session_dir.glob(f"audio_seg*{suffix}")):
                seg_num = _parse_segment_number(seg_file.stem)
                if seg_num:
                    files.append(_make_audio_file(seg_file, "mic", seg_num))

        # Sys files
        if channels in ("sys", "both"):
            sys_main = session_dir / f"audio_sys{suffix}"
            if sys_main.exists():
                files.append(_make_audio_file(sys_main, "sys", 1))
            for seg_file in sorted(session_dir.glob(f"audio_sys_seg*{suffix}")):
                seg_num = _parse_segment_number(seg_file.stem.replace("audio_sys_", ""))
                if seg_num:
                    files.append(_make_audio_file(seg_file, "sys", seg_num))

    # Deduplicate (prefer FLAC over WAV)
    seen: dict[tuple[str, int], AudioFile] = {}
    for af in files:
        key = (af.channel, af.segment)
        if key not in seen or af.path.suffix == ".flac":
            seen[key] = af
    return sorted(seen.values(), key=lambda f: (f.channel, f.segment))


def _make_audio_file(path: Path, channel: str, segment: int) -> AudioFile:
    info = sf.info(str(path))
    return AudioFile(
        path=path,
        channel=channel,
        segment=segment,
        duration_s=info.duration,
        sample_rate=info.samplerate,
        channels=info.channels,
    )


def _parse_segment_number(stem: str) -> int | None:
    """Extract segment number from 'seg2', 'seg3', etc."""
    import re

    m = re.search(r"seg(\d+)", stem)
    return int(m.group(1)) if m else None


def load_transcript(session_dir: Path) -> list[TranscriptEntry]:
    """Load transcript entries from session JSONL."""
    jsonl = session_dir / "transcript.jsonl"
    if not jsonl.exists():
        return []
    entries = []
    with open(jsonl) as f:
        for line in f:
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("type") != "transcript":
                continue
            entries.append(
                TranscriptEntry(
                    elapsed=obj.get("elapsed", 0),
                    text=obj.get("text", ""),
                    source=obj.get("source"),
                )
            )
    return entries


# ---------------------------------------------------------------------------
# Audio preprocessing
# ---------------------------------------------------------------------------


def prepare_audio(
    audio_file: AudioFile, clip_seconds: float | None, tmp_dir: Path
) -> Path:
    """Return a path suitable for pyannote: mono WAV, optionally clipped.

    If the file is already mono and no clipping is needed, returns the
    original path.  Otherwise writes a temp WAV to *tmp_dir*.
    """
    needs_conversion = audio_file.channels > 1
    needs_clip = clip_seconds is not None and clip_seconds < audio_file.duration_s

    if not needs_conversion and not needs_clip:
        return audio_file.path

    # Read audio
    data, sr = sf.read(str(audio_file.path), dtype="float32", always_2d=True)

    # Downmix stereo to mono
    if data.shape[1] > 1:
        data = data.mean(axis=1, keepdims=True)

    # Clip
    if needs_clip:
        max_frames = int(clip_seconds * sr)
        data = data[:max_frames]

    # Write temp mono WAV
    stem = f"{audio_file.channel}_seg{audio_file.segment}"
    tmp_path = tmp_dir / f"{stem}.wav"
    sf.write(str(tmp_path), data, sr, subtype="FLOAT")
    return tmp_path

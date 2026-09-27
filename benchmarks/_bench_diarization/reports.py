"""Time formatting and the per-session / aggregate Markdown timeline reports."""

from __future__ import annotations

import datetime
from pathlib import Path

from .models import DiarResult, TranscriptEntry

# ---------------------------------------------------------------------------
# Timeline output
# ---------------------------------------------------------------------------


def _fmt_time(seconds: float) -> str:
    """Format seconds as M:SS or H:MM:SS."""
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def _fmt_duration(seconds: float) -> str:
    """Format duration as human-readable string."""
    if seconds < 60:
        return f"{seconds:.0f}s"
    m = seconds / 60
    if m < 60:
        return f"{m:.0f}m {seconds % 60:.0f}s"
    h = m / 60
    return f"{h:.0f}h {m % 60:.0f}m"


def find_nearest_transcript(
    timestamp: float,
    transcript: list[TranscriptEntry],
    source_filter: str | None,
    tolerance: float = 10.0,
) -> str | None:
    """Find the transcript entry closest to a given timestamp."""
    best_text = None
    best_dist = tolerance
    for entry in transcript:
        # Filter by source if available
        if source_filter and entry.source and entry.source != source_filter:
            continue
        dist = abs(entry.elapsed - timestamp)
        if dist < best_dist:
            best_dist = dist
            best_text = entry.text
    return best_text


def write_session_report(
    session_dir: Path,
    results: list[DiarResult],
    transcript: list[TranscriptEntry],
    model_id: str,
    device: str,
    output_dir: Path,
) -> Path:
    """Write per-session diarization report to benchmarks/diarization_eval/."""
    slug = session_dir.name
    out_path = output_dir / f"{slug}.md"

    lines: list[str] = []
    lines.append(f"# Diarization: {slug}")
    lines.append("")
    lines.append(f"Model: `{model_id}` | Device: {device}")
    lines.append("")

    for result in results:
        af = result.audio_file
        ch_label = af.channel.upper()
        seg_label = f" seg{af.segment}" if af.segment > 1 else ""
        lines.append(
            f"## {ch_label}{seg_label} -- {af.path.name} "
            f"({_fmt_duration(af.duration_s)})"
        )
        lines.append("")

        # Speaker summary table
        lines.append("| Speaker | Speech | Segments | Avg | Min | Max |")
        lines.append("|---------|--------|----------|-----|-----|-----|")
        for s in result.speaker_stats:
            lines.append(
                f"| {s.speaker} | {_fmt_duration(s.speech_time_s)} "
                f"| {s.segment_count} | {s.avg_duration_s:.1f}s "
                f"| {s.min_duration_s:.1f}s | {s.max_duration_s:.1f}s |"
            )
        lines.append("")

        lines.append(
            f"Speakers: {result.speaker_count} | "
            f"Coverage: {result.coverage_pct:.0f}% | "
            f"RTF: {result.wall_time_s / af.duration_s:.2f}x | "
            f"Wall: {_fmt_duration(result.wall_time_s)} | "
            f"RSS peak: {result.rss_peak_mb:.0f} MB"
        )
        if result.flags:
            lines.append(f"**Flags:** {', '.join(result.flags)}")
        else:
            lines.append("Flags: none")
        lines.append("")

        # Timeline (first 80 segments)
        source_filter = af.channel if transcript else None
        lines.append("### Timeline")
        lines.append("")
        lines.append("| Time | Speaker | Nearest transcript |")
        lines.append("|------|---------|-------------------|")
        for seg in result.segments[:80]:
            nearest = find_nearest_transcript(seg.start, transcript, source_filter)
            if nearest and len(nearest) > 60:
                text_col = nearest[:60] + "..."
            else:
                text_col = nearest or ""
            lines.append(
                f"| {_fmt_time(seg.start)}--{_fmt_time(seg.end)} "
                f"| {seg.speaker} | {text_col} |"
            )
        if len(result.segments) > 80:
            lines.append(f"| ... | ({len(result.segments) - 80} more) | |")
        lines.append("")

    out_path.write_text("\n".join(lines))
    return out_path


def write_summary_report(
    all_results: list[tuple[Path, list[DiarResult]]],
    model_id: str,
    device: str,
    output_dir: Path,
) -> Path:
    """Write aggregate summary across all sessions."""
    now = datetime.datetime.now().strftime("%Y-%m-%d")
    model_tag = model_id.split("/")[-1]
    out_path = output_dir / f"summary_{model_tag}_{now}.md"

    lines: list[str] = []
    lines.append("# Diarization Evaluation Summary")
    lines.append("")
    lines.append(f"Date: {now} | Model: `{model_id}` | Device: {device}")
    lines.append("")

    lines.append(
        "| Session | Channel | Seg | Duration | Speakers | Coverage "
        "| RTF | Wall | RSS MB | Flags |"
    )
    lines.append(
        "|---------|---------|-----|----------|----------|----------"
        "|-----|------|--------|-------|"
    )

    total_audio = 0.0
    total_wall = 0.0

    for session_dir, results in all_results:
        slug = session_dir.name
        # Shorten slug for table readability
        short = slug[20:] if len(slug) > 20 else slug
        for r in results:
            af = r.audio_file
            seg_str = str(af.segment) if af.segment > 1 else ""
            flag_str = ", ".join(r.flags) if r.flags else ""
            rtf = r.wall_time_s / af.duration_s if af.duration_s > 0 else 0
            lines.append(
                f"| {short} | {af.channel} | {seg_str} "
                f"| {_fmt_duration(af.duration_s)} | {r.speaker_count} "
                f"| {r.coverage_pct:.0f}% | {rtf:.2f}x "
                f"| {_fmt_duration(r.wall_time_s)} | {r.rss_peak_mb:.0f} "
                f"| {flag_str} |"
            )
            total_audio += af.duration_s
            total_wall += r.wall_time_s

    lines.append("")
    lines.append(
        f"**Total audio:** {_fmt_duration(total_audio)} | "
        f"**Total wall time:** {_fmt_duration(total_wall)} | "
        f"**Overall RTF:** {total_wall / total_audio:.2f}x"
        if total_audio > 0
        else "No audio processed."
    )
    lines.append("")

    out_path.write_text("\n".join(lines))
    return out_path

#!/usr/bin/env python3
"""Generate daily or weekly session report from Scarecrow recordings.

Usage:
    python3 scripts/report.py                    # this week (default)
    python3 scripts/report.py --today
    python3 scripts/report.py --day 2026-04-03
    python3 scripts/report.py --this-week
    python3 scripts/report.py --week 2026-W14
    python3 scripts/report.py --output /tmp/report.md
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Date utilities
# ---------------------------------------------------------------------------


def _week_range(week_str: str) -> tuple[date, date]:
    """Parse 'YYYY-WNN' → (monday, sunday) of that ISO week."""
    year, w = week_str.split("-W")
    iso = datetime.strptime(f"{year}-W{w}-1", "%G-W%V-%u")
    monday = iso.date()
    sunday = monday + timedelta(days=6)
    return monday, sunday


def _this_week() -> tuple[date, date]:
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    sunday = monday + timedelta(days=6)
    return monday, sunday


def _last_week() -> tuple[date, date]:
    today = date.today()
    this_monday = today - timedelta(days=today.weekday())
    last_monday = this_monday - timedelta(days=7)
    last_sunday = last_monday + timedelta(days=6)
    return last_monday, last_sunday


def _week_label(start: date, end: date) -> str:
    iso = start.isocalendar()
    return (
        f"Week {iso[1]}, {iso[0]} ({start.strftime('%b %-d')}-{end.strftime('%b %-d')})"
    )


# ---------------------------------------------------------------------------
# Session discovery
# ---------------------------------------------------------------------------


# INV-5's liveness rule has one definition, in scarecrow.session — the in-app
# interrupted-session scan reads the same marker these tools do, so a divergent
# second copy here would mean the TUI and cleanup could disagree about whether a
# directory is safe to touch. Re-exported so importers of this module (and
# scripts/cleanup.py) keep their existing entry point.
from scarecrow.session import session_awaits_decision, session_is_live  # noqa: E402
from scarecrow.task_lines import parse_checkbox  # noqa: E402


def find_sessions(recordings_dir: Path, start: date, end: date) -> list[Path]:
    """Return session directories whose date falls within [start, end]."""
    dirs = []
    for d in sorted(recordings_dir.iterdir()):
        if not d.is_dir():
            continue
        name = d.name
        # Match YYYY-MM-DD prefix
        m = re.match(r"^(\d{4}-\d{2}-\d{2})_", name)
        if not m:
            continue
        try:
            sess_date = date.fromisoformat(m.group(1))
        except ValueError:
            continue
        if start <= sess_date <= end:
            if session_is_live(d) and not session_awaits_decision(d):
                # INV-5: hide active work. Awaiting-decision is deliberately
                # visible in reports but remains protected from mutation.
                continue
            dirs.append(d)
    return dirs


# ---------------------------------------------------------------------------
# Session metadata extraction
# ---------------------------------------------------------------------------


def read_session_meta(session_dir: Path) -> dict | None:
    """Read transcript.jsonl and return session metadata dict.

    Returns None if the directory has no transcript.
    """
    transcript = session_dir / "transcript.jsonl"
    if not transcript.exists():
        return None

    start_dt: datetime | None = None
    end_dt: datetime | None = None
    elapsed_seconds: int = 0
    word_count: int = 0

    try:
        with transcript.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    # Syntactically valid JSON (bare list/number/string) but
                    # not an event object — skip and keep parsing.
                    continue
                ev_type = ev.get("type", "")
                if ev_type == "session_start":
                    ts = ev.get("timestamp", "")
                    if ts:
                        with _suppress():
                            start_dt = datetime.fromisoformat(ts)
                elif ev_type == "session_metrics":
                    elapsed_seconds = int(ev.get("elapsed", 0))
                    word_count = int(ev.get("word_count", 0))
                elif ev_type == "session_end":
                    ts = ev.get("timestamp", "")
                    if ts:
                        with _suppress():
                            end_dt = datetime.fromisoformat(ts)
    except OSError:
        log.warning("Could not read %s", transcript)
        return None

    if start_dt is None:
        return None

    # Crash-safe duration fallback
    if elapsed_seconds == 0 and end_dt is not None:
        elapsed_seconds = int((end_dt - start_dt).total_seconds())
    if elapsed_seconds == 0:
        # Last resort: use directory mtime
        elapsed_seconds = int(session_dir.stat().st_mtime - start_dt.timestamp())

    # Parse slug from directory name
    name_part = session_dir.name[len("YYYY-MM-DD_HH-MM-SS_") :]
    slug = name_part if len(session_dir.name) > 19 else ""

    from scarecrow.report_summary_source import selected_summary_path

    return {
        "dir": session_dir,
        "summary_md": selected_summary_path(session_dir),
        "start_dt": start_dt,
        "elapsed_seconds": max(0, elapsed_seconds),
        "word_count": word_count,
        "slug": slug,
    }


_suppress = contextlib.suppress


def _summary_md(meta: dict) -> Path | None:
    """Selected summary file for a session (``None`` when it failed verification)."""
    if "summary_md" in meta:
        return meta["summary_md"]
    from scarecrow.report_summary_source import selected_summary_path

    return selected_summary_path(meta["dir"])


# ---------------------------------------------------------------------------
# Summary parsing
# ---------------------------------------------------------------------------


def extract_transcript_preview(session_dir: Path, max_chars: int = 200) -> str:
    """Return the first ~max_chars of transcribed speech for context."""
    transcript = session_dir / "transcript.jsonl"
    if not transcript.exists():
        return ""
    try:
        with transcript.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("type") == "transcript":
                    text = ev.get("text", "").strip()
                    if text:
                        if len(text) > max_chars:
                            return text[:max_chars] + "\u2026"
                        return text
    except OSError:
        pass
    return ""


def extract_action_items(summary_md: Path | None) -> list[str]:
    """Return checkbox lines from all ## Action Items sections."""
    return [item["text"] for item in extract_action_item_details(summary_md)]


def extract_action_item_details(summary_md: Path | None) -> list[dict[str, str]]:
    """Return action items with normalized text for matching and deduping."""
    if summary_md is None or not summary_md.exists():
        return []
    try:
        text = summary_md.read_text(encoding="utf-8")
    except OSError:
        return []
    return action_item_details_from_text(text)


def action_item_details_from_text(text: str) -> list[dict[str, str]]:
    """Parse ``## Action Items`` checkbox lines out of summary markdown."""
    items: list[dict[str, str]] = []
    for m in re.finditer(
        r"^## Action Items:?[ \t]*\n(.*?)(?=^##|\Z)", text, re.M | re.I | re.DOTALL
    ):
        for line in m.group(1).splitlines():
            stripped = line.strip()
            if not stripped.startswith("- ["):
                continue
            item_text = re.sub(r"^- \[[ xX]\]\s*", "", stripped).strip()
            normalized = normalize_action_item(item_text)
            items.append(
                {
                    "raw": stripped,
                    "text": item_text,
                    "normalized": normalized,
                }
            )
    return items


def _checkbox(raw: str) -> str:
    """``- [x]`` for a done task line, else ``- [ ]``."""
    task = parse_checkbox(raw)
    return "- [x]" if task and task.done else "- [ ]"


def extract_first_summary_para(summary_md: Path | None) -> str:
    """Return first non-empty paragraph from the ## Summary section (≤300 chars)."""
    if summary_md is None or not summary_md.exists():
        return ""
    try:
        text = summary_md.read_text(encoding="utf-8")
    except OSError:
        return ""

    m = re.search(
        r"^## Summary:?[ \t]*\n(.*?)(?=^##|\Z)", text, re.M | re.I | re.DOTALL
    )
    if not m:
        return ""
    for para in m.group(1).split("\n\n"):
        para = para.strip()
        if para and not para.startswith("*"):
            if len(para) > 300:
                para = para[:297] + "…"
            return para
    return ""


def extract_session_brief(summary_md: Path | None, max_sentences: int = 2) -> str:
    """Return a 1-2 sentence session brief from the summary section."""
    para = extract_first_summary_para(summary_md)
    if not para:
        return ""

    sentences = re.split(r"(?<=[.!?])\s+", para.strip())
    selected = [sentence.strip() for sentence in sentences if sentence.strip()]
    brief = " ".join(selected[:max_sentences]).strip()
    if len(brief) > 400:
        brief = brief[:397].rstrip() + "…"
    return brief


def extract_explicit_task_notes(session_dir: Path) -> list[dict[str, str]]:
    """Return explicit TASK notes from transcript.jsonl for a session."""
    transcript = session_dir / "transcript.jsonl"
    if not transcript.exists():
        return []

    items: list[dict[str, str]] = []
    try:
        with transcript.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("type") != "note":
                    continue
                if ev.get("tag", "").upper() != "TASK":
                    continue
                text = ev.get("text", "").strip()
                if not text:
                    continue
                items.append(
                    {
                        "text": text,
                        "normalized": normalize_action_item(text),
                    }
                )
    except OSError:
        return []

    return items


def normalize_action_item(text: str) -> str:
    """Normalize action item text for exact weekly matching."""
    normalized = text.casefold().strip()
    normalized = re.sub(r"^[\-\*\d\.\)\s]+", "", normalized)
    normalized = re.sub(r"[^\w\s]", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def generate_weekly_overview(sessions_by_day: dict[date, list[dict]]) -> str:
    """Generate a 1-2 paragraph weekly overview using the local summarizer."""
    from scarecrow.summarizer import (
        _compute_ctx_size,
        _create_backend,
        _estimate_tokens,
    )

    prompt = (
        "Summarize this week of Scarecrow sessions using ONLY the provided "
        "session digests. Output exactly:\n\n"
        "## Summary\n"
        "Write 1-2 concise paragraphs covering the most important themes, "
        "decisions, follow-ups, and classes or calls that mattered this week. "
        "Avoid boilerplate, headings, bullets, or commentary outside the "
        "summary section."
    )

    lines: list[str] = []
    for day in sorted(sessions_by_day):
        lines.append(day.strftime("%A, %Y-%m-%d"))
        for meta in sessions_by_day[day]:
            start_dt: datetime = meta["start_dt"]
            title = (
                meta["slug"].replace("-", " ").replace("_", " ").strip() or "recording"
            )
            lines.append(
                f"- {start_dt.strftime('%H:%M')} · {title} · "
                f"{_fmt_duration(meta['elapsed_seconds'])} · "
                f"{meta['word_count']:,} words"
            )
            brief = extract_session_brief(_summary_md(meta))
            if not brief:
                brief = extract_transcript_preview(meta["dir"])
            if brief:
                lines.append(f"  Summary: {brief}")
            tasks = extract_action_items(_summary_md(meta))
            if tasks:
                lines.append("  Tasks:")
                lines.extend(f"  - {task}" for task in tasks)
        lines.append("")

    user_content = "\n".join(lines).strip()
    if not user_content:
        return ""

    input_tokens = _estimate_tokens(prompt + user_content)
    ctx_size = _compute_ctx_size(input_tokens)

    try:
        be = _create_backend(ctx_size=ctx_size)
    except (ValueError, FileNotFoundError):
        log.warning("Weekly overview skipped: summarizer backend unavailable")
        return ""

    try:
        be.load()
        raw_text, _ = be.generate(prompt, user_content)
    except Exception:
        log.exception("Failed to generate weekly overview")
        return ""
    finally:
        be.close()

    match = re.search(r"^## Summary\n(.*?)(?=^##|\Z)", raw_text, re.M | re.DOTALL)
    if not match:
        return ""
    return match.group(1).strip()


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def _fmt_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s" if seconds > 0 else "0s"
    h, m = divmod(seconds // 60, 60)
    return f"{h}h {m}m" if h else f"{m} min"


_NOTABLE_WORD_THRESHOLD = 200


def _is_notable(meta: dict) -> bool:
    """A session is notable if it captured enough speech to be meaningful."""
    return meta["word_count"] >= _NOTABLE_WORD_THRESHOLD


def _action_item_label(meta: dict) -> str:
    """Return a bold label attributing action items to a session."""
    slug: str = meta["slug"]
    start_dt: datetime = meta["start_dt"]
    day_abbrev = start_dt.strftime("%a")
    time_str = start_dt.strftime("%H:%M")
    if slug:
        title = slug.replace("-", " ").replace("_", " ").strip()
        return f"**{title}** ({day_abbrev} {time_str})"
    return f"**{time_str} recording** ({day_abbrev})"


def format_report(
    sessions_by_day: dict[date, list[dict]],
    period_label: str,
    is_daily: bool = False,
    overview_text: str = "",
) -> str:
    heading = "Daily Report" if is_daily else "Weekly Report"
    lines = [f"# {heading}: {period_label}", ""]

    total_sessions = 0
    total_notable = 0
    total_brief = 0
    total_elapsed = 0
    total_words = 0

    all_action_items: list[tuple[str, list[dict[str, str]]]] = []

    if not is_daily and overview_text:
        lines.append(overview_text.strip())
        lines.append("")

    for day in sorted(sessions_by_day):
        day_sessions = sessions_by_day[day]
        if not day_sessions:
            continue

        for meta in day_sessions:
            total_sessions += 1
            total_elapsed += meta["elapsed_seconds"]
            total_words += meta["word_count"]

            items = extract_action_item_details(_summary_md(meta))
            if items:
                all_action_items.append((_action_item_label(meta), items))
            if _is_notable(meta):
                total_notable += 1
            else:
                total_brief += 1

    if all_action_items:
        lines.append("## Action Items")
        lines.append("")
        for label, items in all_action_items:
            lines.append(label)
            lines.extend(f"{_checkbox(item['raw'])} {item['text']}" for item in items)
            lines.append("")

    if not is_daily:
        lines.append("## Sessions")
        lines.append("")
        for day in sorted(sessions_by_day):
            day_sessions = sessions_by_day[day]
            if not day_sessions:
                continue
            lines.append(f"### {day.strftime('%A, %Y-%m-%d')}")
            lines.append("")
            for meta in day_sessions:
                start_dt: datetime = meta["start_dt"]
                elapsed: int = meta["elapsed_seconds"]
                words: int = meta["word_count"]
                slug: str = meta["slug"]
                title = (
                    slug.replace("-", " ").replace("_", " ").strip()
                    if slug
                    else "recording"
                )
                brief = extract_session_brief(_summary_md(meta))
                if not brief:
                    brief = extract_transcript_preview(meta["dir"])
                lines.append(
                    f"- **[{start_dt.strftime('%H:%M')}] {title}** · "
                    f"{_fmt_duration(elapsed)} · {words:,} words"
                )
                if brief:
                    lines.append(f"  {brief}")
                lines.append("")
    else:
        for day in sorted(sessions_by_day):
            day_sessions = sessions_by_day[day]
            if not day_sessions:
                continue

            lines.append(f"## {day.strftime('%A, %Y-%m-%d')}")
            lines.append("")
            notable: list[dict] = []
            brief_count = 0
            brief_elapsed = 0
            brief_words = 0

            for meta in day_sessions:
                if _is_notable(meta):
                    notable.append(meta)
                else:
                    brief_count += 1
                    brief_elapsed += meta["elapsed_seconds"]
                    brief_words += meta["word_count"]

            for meta in notable:
                start_dt = meta["start_dt"]
                elapsed = meta["elapsed_seconds"]
                words = meta["word_count"]
                slug = meta["slug"]
                title = slug.replace("-", " ").replace("_", " ").strip() if slug else ""
                dur_str = _fmt_duration(elapsed)
                words_str = f"{words:,}" if words else "?"
                time_str = start_dt.strftime("%H:%M")

                if title:
                    lines.append(
                        f"### [{time_str}] {title} - {dur_str} - {words_str} words"
                    )
                else:
                    lines.append(f"### [{time_str}] {dur_str} - {words_str} words")

                para = extract_first_summary_para(_summary_md(meta))
                if not para:
                    para = extract_transcript_preview(meta["dir"])
                if para:
                    lines.append(f"> {para}")
                lines.append("")

            if brief_count > 0:
                noun = "recording" if brief_count == 1 else "recordings"
                brief_w = f"{brief_words:,}" if brief_words else "0"
                lines.append(
                    f"*+ {brief_count} brief {noun}"
                    f" \u00b7 {_fmt_duration(brief_elapsed)}"
                    f" \u00b7 {brief_w} words*"
                )
                lines.append("")

    # Footer
    lines.append("---")
    words_str = f"{total_words:,}" if total_words else "0"
    if total_brief > 0:
        lines.append(
            f"*{total_sessions}"
            f" session{'s' if total_sessions != 1 else ''}"
            f" ({total_notable} notable \u00b7 {total_brief} brief)"
            f" \u00b7 {_fmt_duration(total_elapsed)}"
            f" \u00b7 {words_str} words*"
        )
    else:
        lines.append(
            f"*{total_sessions}"
            f" session{'s' if total_sessions != 1 else ''}"
            f" \u00b7 {_fmt_duration(total_elapsed)}"
            f" \u00b7 {words_str} words*"
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def save_report(content: str, output_path: Path, obsidian_dir: Path | None) -> bool:
    """Write the report to output_path and optionally sync it to Obsidian.

    Returns:
        True if the report was written successfully. False if creating the
        parent directory or writing the file failed; the failure is logged
        and printed to stderr before returning.
    """
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(content, encoding="utf-8")
    except OSError as exc:
        log.warning("Could not write report to %s: %s", output_path, exc)
        print(f"Error: could not write report to {output_path}: {exc}", file=sys.stderr)
        return False
    log.info("Report written to %s", output_path)

    if obsidian_dir is None or not obsidian_dir.is_dir():
        return True
    reports_dir = obsidian_dir / "Reports"
    reports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest = reports_dir / output_path.name
    try:
        shutil.copy2(output_path, dest)
    except OSError:
        log.warning("Failed to sync report to Obsidian", exc_info=True)
        return True
    try:
        os.chmod(dest, 0o600)
    except OSError:
        log.warning(
            "Could not restrict permissions on synced report %s", dest, exc_info=True
        )
    log.info("Report synced to Obsidian: %s", dest)
    return True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    parser = argparse.ArgumentParser(description="Generate Scarecrow session report")
    period = parser.add_mutually_exclusive_group()
    period.add_argument("--today", action="store_true", help="Today only")
    period.add_argument("--day", metavar="YYYY-MM-DD", help="A specific day")
    period.add_argument(
        "--this-week", action="store_true", help="Current week (default)"
    )
    period.add_argument("--last-week", action="store_true", help="Last completed week")
    period.add_argument("--week", metavar="YYYY-WNN", help="ISO week (e.g. 2026-W14)")
    parser.add_argument("--output", metavar="PATH", help="Override output file path")
    args = parser.parse_args()

    from scarecrow import config as cfg

    recordings_dir = cfg.config.DEFAULT_RECORDINGS_DIR
    obsidian_dir = cfg.config.OBSIDIAN_VAULT_DIR

    # Determine date range
    is_daily = False
    if args.today:
        today = date.today()
        start, end = today, today
        label = today.strftime("%A, %Y-%m-%d")
        filename = f"report_{today.isoformat()}.md"
        is_daily = True
    elif args.day:
        try:
            day = date.fromisoformat(args.day)
        except ValueError:
            print(f"Invalid date: {args.day}", file=sys.stderr)
            return 1
        start, end = day, day
        label = day.strftime("%A, %Y-%m-%d")
        filename = f"report_{day.isoformat()}.md"
        is_daily = True
    elif args.week:
        try:
            start, end = _week_range(args.week)
        except (ValueError, AttributeError):
            print(
                f"Invalid week format: {args.week} (expected YYYY-WNN)",
                file=sys.stderr,
            )
            return 1
        label = _week_label(start, end)
        iso = start.isocalendar()
        filename = f"report_{iso[0]}-W{iso[1]:02d}.md"
    elif args.last_week:
        start, end = _last_week()
        label = _week_label(start, end)
        iso = start.isocalendar()
        filename = f"report_{iso[0]}-W{iso[1]:02d}.md"
    else:
        # Default: this week
        start, end = _this_week()
        label = _week_label(start, end)
        iso = start.isocalendar()
        filename = f"report_{iso[0]}-W{iso[1]:02d}.md"

    sessions = find_sessions(recordings_dir, start, end)
    if not sessions:
        print(f"No sessions found for {label}")
        return 0

    # Group by day
    sessions_by_day: dict[date, list[dict]] = {}
    for sess_dir in sessions:
        meta = read_session_meta(sess_dir)
        if meta is None:
            continue
        day = meta["start_dt"].date()
        sessions_by_day.setdefault(day, []).append(meta)

    if not sessions_by_day:
        print(f"No readable sessions for {label}")
        return 0

    overview_text = ""
    if not is_daily:
        overview_text = generate_weekly_overview(sessions_by_day)

    content = format_report(
        sessions_by_day,
        label,
        is_daily=is_daily,
        overview_text=overview_text,
    )

    output_path = Path(args.output) if args.output else recordings_dir / filename

    if not save_report(content, output_path, obsidian_dir):
        return 1
    print(content)
    return 0


if __name__ == "__main__":
    sys.exit(main())

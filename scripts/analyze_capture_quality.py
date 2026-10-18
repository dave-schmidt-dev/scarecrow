#!/usr/bin/env python3
"""Count live capture-quality signals for one recording, never its text.

    uv run python scripts/analyze_capture_quality.py <session_dir> \\
        --log .logs/scarecrow-bridge.log.1 --log .logs/scarecrow-bridge.log

Read-only. Prints counts and timings only: no transcript text, speaker ids or
names, paths, or log message bodies.

From ``transcript.jsonl`` and ``speaker_ops.jsonl``, in arrival order:

* same-source elapsed inversions (expected 0) and cross-source inversions
  between adjacent rows, with the largest backstep;
* adjacent same-source pairs where one row has a speaker and the other none,
  and the run-length histogram of rows sharing source and speaker;
* lines per minute per source and mic lines of at most two tokens;
* entries with no detect or assign op, split into each source's last entry
  (work lost at Stop) and the rest. Ops on split sub-entry ids ``<parent>~k``
  count toward the parent; a split entry with only some sub-entries covered is
  counted as partial instead.

From the bridge logs (``--log`` repeats so rotated ``.1``/``.2`` files are read
together), only lines inside the session's start and end times count:

* slow-capture warnings with their float timings and previous drain kind;
* ``mic_vad_drain`` gate counts;
* detection work lost at session end (queued, invalidated, lost segments) and
  persisted turns without PCM. Stop logs both after the session end header,
  so they count up to ``TEARDOWN_GRACE`` past the session end;
* slow-capture warnings within 2 s of ``Slow STT inference`` or a live summary
  child drop.

``log_coverage: incomplete`` means the earliest supplied log line is later than
the session start, so the logs miss part of the session. Session and log times
are both naive local wall clock.
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import re
import statistics
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path

from scarecrow.live_speaker_changes import active_ops, canonicalizer
from scarecrow.live_speaker_labels import read_ops
from scarecrow.live_speaker_split import split_parent, sub_entry_ids
from scarecrow.log_format import parse_line, split_sampled

STALL_WINDOW = timedelta(seconds=2)
SECOND = timedelta(seconds=1)
FIELD = re.compile(r"(\w+)=(\S+)")
SLOW_CAPTURE = "Slow capture buffering before STT submit:"
SLOW_STT = "Slow STT inference"
CHILD_DROP = "Live summary child dropped"
MIC_DRAIN = "mic_vad_drain "
TIMINGS = ("capture_to_submit", "poll_to_submit", "poll_gap", "held_s")
# LOST_WORK_LOG (scarecrow/live_speaker_detection.py) and NO_PCM_LOG
# (scarecrow/batch_jobs/live_sink.py); Stop logs them while it joins detection.
DETECT_LOST_PREFIXES = (
    "Live speaker detection lost work at session end:",
    "Live speaker detection skipped turns without PCM:",
)
DETECT_LOST = re.compile(r"\b(queued|invalidated|lost_segments|no_pcm)=(\d+)")
DETECT_LOST_KEYS = ("queued", "invalidated", "lost_segments", "no_pcm")
TEARDOWN_GRACE = timedelta(seconds=5)
MAX_RUN_BUCKET = 10


@dataclass(frozen=True)
class Entry:
    """One transcript row: production entry id, source, window start, tokens."""

    entry_id: str
    source: str
    elapsed: float
    tokens: int


@dataclass(frozen=True)
class Session:
    entries: list[Entry]
    start: datetime | None
    end: datetime | None


def _stamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _float(value: object) -> float:
    try:
        number = float(str(value).rstrip("s"))
    except ValueError:
        return math.nan
    return number if math.isfinite(number) else math.nan


def read_session(session_dir: Path) -> Session:
    """Read transcript rows with the ids ``parse_source_entries`` assigns.

    The id is ``line_<raw line index>``, so headers, notes, blank and torn
    lines still advance the index; a torn line is skipped, not fatal.
    """
    raw = (session_dir / "transcript.jsonl").read_bytes()
    entries: list[Entry] = []
    start = end = last = None
    for index, line in enumerate(raw.decode("utf-8", errors="replace").splitlines()):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind, stamp = event.get("type"), _stamp(event.get("timestamp"))
        last = stamp or last
        if kind == "session_start" and start is None:
            start = stamp
        elif kind == "session_end":
            end = stamp
        text = event.get("text")
        if kind != "transcript" or event.get("annotation_id") is not None:
            continue
        if isinstance(text, str):
            source = str(event.get("source", "mic"))
            elapsed = _float(event.get("elapsed"))
            entries.append(Entry(f"line_{index}", source, elapsed, len(text.split())))
    return Session(entries, start, end or last)


def read_speakers(session_dir: Path, entries: Sequence[Entry]):
    """Return (speaker per entry or None, coverage per entry) from the journal.

    Coverage is ``covered``, ``partial`` (a split entry with some sub-entries
    lacking a detect or assign op) or ``missing``.
    """
    raw, _ = read_ops(session_dir)
    canonical = canonicalizer(raw)
    splits: dict[str, list[str]] = {}
    targeted: dict[str, str] = {}
    for op in active_ops(raw):
        kind, entry_id = op.get("op"), str(op.get("entry_id", ""))
        if kind == "split":
            splits[entry_id] = sub_entry_ids(entry_id, op["at_words"])
        elif kind == "unsplit":
            splits.pop(entry_id, None)
        elif kind in {"detect", "assign"}:
            targeted[entry_id] = canonical(str(op["speaker_id"]))
    children: dict[str, list[str]] = {}
    for target in targeted:
        parent = split_parent(target)
        if parent is not None:
            children.setdefault(parent, []).append(target)
    speakers: dict[str, str | None] = {}
    coverage: dict[str, str] = {}
    for entry in entries:
        own = targeted.get(entry.entry_id)
        subs = splits.get(entry.entry_id) or sorted(children.get(entry.entry_id, []))
        hit = [sub for sub in subs if sub in targeted]
        speakers[entry.entry_id] = own or (targeted[hit[0]] if hit else None)
        if own is not None or (hit and len(hit) == len(subs)):
            coverage[entry.entry_id] = "covered"
        else:
            coverage[entry.entry_id] = "partial" if hit else "missing"
    return speakers, coverage


def transcript_counts(session: Session, speakers, coverage) -> dict:
    entries = session.entries
    same = cross = 0
    backstep = 0.0
    previous_by_source: dict[str, float] = {}
    for index, entry in enumerate(entries):
        prior = previous_by_source.get(entry.source)
        if prior is not None and entry.elapsed < prior:
            same += 1
        previous_by_source[entry.source] = entry.elapsed
        before = entries[index - 1] if index else None
        if before and before.source != entry.source and entry.elapsed < before.elapsed:
            cross += 1
            backstep = max(backstep, before.elapsed - entry.elapsed)
    pairs = id_vs_none = 0
    runs: list[int] = []
    for before, after in pairwise(entries):
        if before.source == after.source:
            pairs += 1
            if (speakers[before.entry_id] is None) != (
                speakers[after.entry_id] is None
            ):
                id_vs_none += 1
    key = None
    for entry in entries:
        current = (entry.source, speakers[entry.entry_id])
        if runs and current == key:
            runs[-1] += 1
        else:
            runs.append(1)
        key = current
    last_ids = {entry.source: entry.entry_id for entry in entries}.values()
    missing = [e.entry_id for e in entries if coverage[e.entry_id] == "missing"]
    duration = None
    if session.start and session.end and session.end > session.start:
        duration = (session.end - session.start).total_seconds()
    per_source = Counter(entry.source for entry in entries)
    return {
        "entries": dict(sorted(per_source.items())),
        "duration_s": duration,
        "same_source_inversions": same,
        "cross_source_inversions": cross,
        "cross_source_max_backstep_s": backstep,
        "same_source_pairs": pairs,
        "id_vs_none_pairs": id_vs_none,
        "run_lengths": dict(
            sorted(Counter(min(r, MAX_RUN_BUCKET) for r in runs).items())
        ),
        "lines_per_minute": {
            source: count * 60.0 / duration
            for source, count in sorted(per_source.items())
        }
        if duration
        else {},
        "missing_last_per_source": sum(e in last_ids for e in missing),
        "missing_rest": sum(e not in last_ids for e in missing),
        "split_partial": sum(state == "partial" for state in coverage.values()),
        "short_mic_lines": sum(e.source == "mic" and e.tokens <= 2 for e in entries),
    }


def read_log_lines(paths: Sequence[Path]) -> list[tuple[datetime, str]]:
    """Timestamped messages from every log, oldest first; continuations skipped."""
    records = []
    for path in paths:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                parsed = parse_line(line)
                if parsed is not None:
                    # Session stamps are local wall time; compare like with like.
                    stamp = parsed.stamp.astimezone().replace(tzinfo=None)
                    records.append((stamp, parsed.message))
    records.sort(key=lambda record: record[0])
    return records


def _coverage(records, session: Session, supplied: bool) -> str:
    if not supplied:
        return "no_logs"
    if session.start is None:
        return "unknown"
    # Session stamps are truncated to the second, so only a line at least a
    # second later is surely after the true start.
    if not records or records[0][0] >= session.start + SECOND:
        return "incomplete"
    return "complete"


def _near(stamp: datetime, times: list[datetime]) -> bool:
    index = bisect.bisect_left(times, stamp - STALL_WINDOW)
    return index < len(times) and times[index] <= stamp + STALL_WINDOW


def log_counts(records, session: Session) -> dict:
    low = session.start or datetime.min
    high = session.end + SECOND if session.end else datetime.max
    teardown_high = high + TEARDOWN_GRACE if session.end else high
    slow, stt, drops = [], [], []
    sampled = suppressed = 0
    gates: Counter[str] = Counter()
    lost = dict.fromkeys(DETECT_LOST_KEYS, 0)
    lost_lines = 0
    for stamp, message in records:
        teardown = message.startswith(DETECT_LOST_PREFIXES)
        if not low <= stamp < (teardown_high if teardown else high):
            continue
        if teardown:
            lost_lines += 1
            for key, value in DETECT_LOST.findall(message):
                lost[key] += int(value)
        elif message.startswith(SLOW_CAPTURE):
            message, held = split_sampled(message)
            if held is not None:
                sampled += 1
                suppressed += held
            slow.append((stamp, dict(FIELD.findall(message))))
        elif message.startswith(SLOW_STT):
            stt.append(stamp)
        elif message.startswith(CHILD_DROP):
            drops.append(stamp)
        elif message.startswith(MIC_DRAIN):
            gates[dict(FIELD.findall(message)).get("gate", "unlabeled")] += 1
    timings = {}
    for name in TIMINGS:
        values = [_float(fields.get(name)) for _, fields in slow]
        finite = [value for value in values if not math.isnan(value)]
        timings[name] = (
            (len(finite), statistics.median(finite), max(finite))
            if finite
            else (0, math.nan, math.nan)
        )
    near = [(_near(stamp, stt), _near(stamp, drops)) for stamp, _ in slow]
    return {
        "slow_capture": len(slow),
        "slow_capture_sampling": {"sampled_lines": sampled, "suppressed": suppressed},
        "slow_capture_by_source": dict(
            sorted(Counter(f.get("source", "unknown") for _, f in slow).items())
        ),
        "slow_capture_timings": timings,
        "slow_capture_prev_drain_kind": dict(
            sorted(
                Counter(f.get("prev_drain_kind", "unrecorded") for _, f in slow).items()
            )
        ),
        "mic_vad_drain_gates": dict(sorted(gates.items())),
        "detect_lost": {**lost, "lines": lost_lines},
        "near_stall": {
            "either": sum(by_stt or by_drop for by_stt, by_drop in near),
            "slow_stt": sum(by_stt for by_stt, _ in near),
            "child_drop": sum(by_drop for _, by_drop in near),
        },
    }


def analyze(session_dir: Path, logs: Sequence[Path] = ()) -> dict:
    """Every count for one session; ``logs`` may hold a rotated set in any order."""
    session = read_session(session_dir)
    speakers, coverage = read_speakers(session_dir, session.entries)
    records = read_log_lines(logs)
    return {
        "log_coverage": _coverage(records, session, bool(logs)),
        **transcript_counts(session, speakers, coverage),
        **log_counts(records, session),
    }


def _pairs(mapping: dict, fmt: str = "{}") -> str:
    return " ".join(f"{key}={fmt.format(value)}" for key, value in mapping.items())


def render(counts: dict) -> str:
    """Counts and timings only; no text, speaker ids, names or paths."""
    duration = counts["duration_s"]
    lines = [
        f"log_coverage: {counts['log_coverage']}",
        f"entries: total={sum(counts['entries'].values())} {_pairs(counts['entries'])}",
        "duration_s: " + ("unknown" if duration is None else f"{duration:.0f}"),
        f"same_source_inversions: {counts['same_source_inversions']}",
        f"cross_source_inversions: {counts['cross_source_inversions']} "
        f"max_backstep_s={counts['cross_source_max_backstep_s']:.3f}",
        f"same_source_pairs: total={counts['same_source_pairs']} "
        f"id_vs_none={counts['id_vs_none_pairs']}",
        "run_lengths: "
        + " ".join(
            f"{'10+' if length == MAX_RUN_BUCKET else length}={count}"
            for length, count in counts["run_lengths"].items()
        ),
        "lines_per_minute: " + (_pairs(counts["lines_per_minute"], "{:.2f}") or "n/a"),
        f"no_detect_or_assign: last_per_source={counts['missing_last_per_source']} "
        f"rest={counts['missing_rest']}",
        f"split_partial_coverage: {counts['split_partial']}",
        f"short_mic_lines: {counts['short_mic_lines']}",
        f"slow_capture_warnings: total={counts['slow_capture']} "
        + _pairs(counts["slow_capture_by_source"]),
    ]
    sampling = counts["slow_capture_sampling"]
    if sampling["sampled_lines"]:
        # A non-debug log keeps one Slow line per minute: timings cover only those.
        lines.append(
            "slow_capture_sampled: "
            + _pairs(sampling)
            + " (counts and timings cover logged lines only;"
            " a debug log keeps every line)"
        )
    for name, (n, median, peak) in counts["slow_capture_timings"].items():
        lines.append(f"slow_capture_{name}: n={n} median={median:.3f} max={peak:.3f}")
    lines += [
        "slow_capture_prev_drain_kind: "
        + (_pairs(counts["slow_capture_prev_drain_kind"]) or "none"),
        "mic_vad_drain_gates: " + (_pairs(counts["mic_vad_drain_gates"]) or "none"),
        "detect_lost_at_stop: " + _pairs(counts["detect_lost"]),
        "slow_capture_near_stall: "
        + _pairs(counts["near_stall"])
        + f" window_s={STALL_WINDOW.total_seconds():.0f}",
    ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Count capture-quality signals for one recording (no text)."
    )
    parser.add_argument("session_dir", type=Path)
    parser.add_argument(
        "--log",
        action="append",
        default=[],
        type=Path,
        help="bridge log; repeat for rotated .1/.2 files",
    )
    args = parser.parse_args(argv)
    if not (args.session_dir / "transcript.jsonl").is_file():
        print("error: the session directory has no transcript.jsonl", file=sys.stderr)
        return 2
    missing = [path for path in args.log if not path.is_file()]
    if missing:
        print(f"error: {len(missing)} --log file(s) not found", file=sys.stderr)
        return 2
    print(render(analyze(args.session_dir, args.log)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

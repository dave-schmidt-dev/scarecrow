#!/usr/bin/env python3
"""Triage a device-switch test session for the two open switch-window bugs.

Answers the questions TASKS.md leaves open, from one recorded session:

1. **Mic-side hallucination during a switch** (2026-08-02 row). Short filler
   fragments ("mm", "mhm", "yup") appearing on the mic channel around a device
   transition. Reported by the owner, never triaged, root cause unknown.

2. **Duplicate speech on both channels when returning to Mac speakers**
   (2026-07-18 D1 row, parked). NOTE: that row's stated mechanism is dead —
   it describes the transcript-level ``EchoFilter``, removed 2026-07-19 when
   signal-level AEC shipped, and its parked patch predates the 2026-08-07
   capture unification. Only the *symptom* is still open, and whether it
   survives now depends on the AEC's rebuild window during a transition. This
   script measures the symptom without assuming the old mechanism.

Reads ``transcript.jsonl`` alone — ``device_switch_gap`` events already bracket
each transition (``phase=start``/``phase=end`` sharing a ``gap_id``), so no
``.logs/scarecrow.log`` correlation is needed (legacy runs used
``~/.cache/scarecrow/debug.log``).

Deliberately reports measurements, not verdicts: it prints every mic/sys pair's
overlap score near a switch and lets the reader judge. A baked-in threshold
here would just re-encode the 8-word/Jaccard-0.6 cutoffs that the parked row
already found insufficient.

Usage:
    python scripts/analyze_device_switch.py ~/recordings/2026-08-14_10-00-00
    python scripts/analyze_device_switch.py --latest
    python scripts/analyze_device_switch.py <session> --window 20
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

DEFAULT_RECORDINGS_DIR = Path(
    os.environ.get("SCARECROW_DEFAULT_RECORDINGS_DIR", Path.home() / "recordings")
)

#: Seconds either side of a switch window to consider "near" the transition.
DEFAULT_WINDOW_SECONDS = 15.0

#: Fragments the near-silence hallucination class produces (2026-08-01 /
#: 2026-07-24 rows). Presence is a hint to look, never a verdict.
_FILLER = {
    "mm",
    "mhm",
    "mmhmm",
    "hmm",
    "yup",
    "yeah",
    "uh",
    "um",
    "ok",
    "okay",
    "right",
    "so",
    "thank you",
    "you know",
}


@dataclass
class Entry:
    elapsed: int
    timestamp: datetime
    source: str
    text: str


@dataclass
class Switch:
    gap_id: str
    start: datetime
    end: datetime | None
    outcome: str | None


def _parse_ts(raw: str) -> datetime | None:
    try:
        return datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None


def load_session(transcript: Path) -> tuple[list[Entry], list[Switch]]:
    entries: list[Entry] = []
    starts: dict[str, dict] = {}
    switches: dict[str, Switch] = {}

    for line in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue

        ts = _parse_ts(ev.get("timestamp", ""))
        if ts is None:
            continue

        if ev.get("type") == "transcript":
            entries.append(
                Entry(
                    elapsed=int(ev.get("elapsed", 0)),
                    timestamp=ts,
                    source=str(ev.get("source", "?")),
                    text=str(ev.get("text", "")).strip(),
                )
            )
        elif ev.get("type") == "device_switch_gap":
            gap_id = str(ev.get("gap_id", ""))
            if ev.get("phase") == "start":
                starts[gap_id] = {"ts": ts}
                switches[gap_id] = Switch(gap_id, ts, None, None)
            elif ev.get("phase") == "end" and gap_id in switches:
                switches[gap_id].end = ts
                switches[gap_id].outcome = ev.get("outcome")

    return entries, sorted(switches.values(), key=lambda s: s.start)


def _words(text: str) -> list[str]:
    return [w for w in "".join(c.lower() if c.isalnum() else " " for c in text).split()]


def longest_common_run(a: list[str], b: list[str]) -> int:
    """Longest contiguous shared word run — the ordered metric the removed
    EchoFilter used, kept because reverb-degraded bleed reorders little but
    substitutes words."""
    if not a or not b:
        return 0
    best = 0
    prev = [0] * (len(b) + 1)
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                best = max(best, cur[j])
        prev = cur
    return best


def jaccard(a: list[str], b: list[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _is_filler(text: str) -> bool:
    words = _words(text)
    return bool(words) and len(words) <= 3 and " ".join(words) in _FILLER


def analyze(session_dir: Path, window: float) -> int:
    transcript = session_dir / "transcript.jsonl"
    if not transcript.exists():
        print(f"No transcript.jsonl in {session_dir}", file=sys.stderr)
        return 1

    entries, switches = load_session(transcript)
    mic = [e for e in entries if e.source == "mic"]
    sys_entries = [e for e in entries if e.source == "sys"]

    print(f"Session: {session_dir.name}")
    print(f"  transcript entries: {len(mic)} mic / {len(sys_entries)} sys")
    print(f"  device switches:    {len(switches)}")

    if not switches:
        print(
            "\n  No device_switch_gap events — this session did not exercise a "
            "switch, so it cannot answer either question."
        )
        return 0

    for n, switch in enumerate(switches, start=1):
        end = switch.end or switch.start
        lo = switch.start.timestamp() - window
        hi = end.timestamp() + window
        gap = (end - switch.start).total_seconds()
        print(
            f"\n{'=' * 70}\nSwitch {n}/{len(switches)} at "
            f"{switch.start:%H:%M:%S} (gap {gap:.1f}s, outcome={switch.outcome})"
        )

        near_mic = [e for e in mic if lo <= e.timestamp.timestamp() <= hi]
        near_sys = [e for e in sys_entries if lo <= e.timestamp.timestamp() <= hi]
        if not near_mic:
            print(f"  No mic entries within ±{window:.0f}s — nothing to flag.")
            continue

        print(f"\n  Mic entries within ±{window:.0f}s ({len(near_mic)}):")
        for entry in near_mic:
            marks = []
            if _is_filler(entry.text):
                marks.append("FILLER")

            best_run, best_jac, best_sys = 0, 0.0, None
            mic_words = _words(entry.text)
            for cand in near_sys:
                run = longest_common_run(mic_words, _words(cand.text))
                if run > best_run:
                    best_run, best_sys = run, cand
                best_jac = max(best_jac, jaccard(mic_words, _words(cand.text)))
            if best_run >= 3:
                marks.append(f"OVERLAP run={best_run} jaccard={best_jac:.2f}")

            flag = ("  [" + ", ".join(marks) + "]") if marks else ""
            print(f"    {entry.timestamp:%H:%M:%S} +{entry.elapsed}s  {entry.text!r}")
            if flag:
                print(f"       {flag.strip()}")
                if best_sys is not None and best_run >= 3:
                    print(
                        f"       vs sys {best_sys.timestamp:%H:%M:%S}: "
                        f"{best_sys.text!r}"
                    )

    print(
        f"\n{'=' * 70}\n"
        "Reading these: FILLER near a switch is question 1 (mic-side\n"
        "hallucination). A high OVERLAP run against a near-simultaneous sys\n"
        "line is question 2 (duplicate speech on both channels). Neither mark\n"
        "is a verdict — a run of 3-4 on common words is ordinary coincidence;\n"
        "a run spanning most of a sentence is not."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session", nargs="?", help="session directory")
    parser.add_argument(
        "--latest", action="store_true", help="use the newest session directory"
    )
    parser.add_argument(
        "--window",
        type=float,
        default=DEFAULT_WINDOW_SECONDS,
        help=f"seconds either side of a switch (default {DEFAULT_WINDOW_SECONDS:.0f})",
    )
    args = parser.parse_args()

    if args.latest:
        candidates = sorted(p for p in DEFAULT_RECORDINGS_DIR.iterdir() if p.is_dir())
        if not candidates:
            print(f"No sessions in {DEFAULT_RECORDINGS_DIR}", file=sys.stderr)
            return 1
        session_dir = candidates[-1]
    elif args.session:
        session_dir = Path(args.session).expanduser()
    else:
        parser.error("give a session directory or --latest")

    return analyze(session_dir, args.window)


if __name__ == "__main__":
    sys.exit(main())

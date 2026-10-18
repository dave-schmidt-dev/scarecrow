#!/usr/bin/env python3
"""Measure AEC warm-up time — how long an AEC instance takes to prove alive.

This measures the shared ``scarecrow.aec_recovery.WARMUP_GRACE`` used by
``HeadlessCaptureExecutor``. That constant is 10.0s and is an *inherited* value
never chosen from data: the 2026-08-01 incident saw a cold start take ~10-11s to
deliver its first callback and get declared dead just short of proving itself,
but n=1 was not enough to retune a threshold on.

Pairs each ``watchdog tag=aec event=start`` with the next
``event=alive_flip from=False to=True``, using the monotonic ``t=`` field:

    2026-08-07 08:22:22,113 … event=start reason=cold_start t=445154.581 elapsed=0
    2026-08-07 08:22:31,119 … event=alive_flip from=False to=True t=445163.587
                                                     -> warm-up 9.006s

SURVIVORSHIP CORRECTION (2026-08-14) — read this before trusting any figure
produced from a log predating that date. ``alive_flip`` was emitted only on a
``False -> True`` edge, and ``_aec_last_alive_state`` starts at ``None``, so a
capture that was already alive+callback at its FIRST watchdog tick logged
nothing at all. In an archived log that is byte-for-byte indistinguishable from
a capture that never came alive. The consequence is not a rounding error: the
``alive_flip`` population is exactly the set of starts that were observed DEAD
at least once, i.e. the slow tail, and a median taken over it is a median of
the slow tail — not of cold starts. The fastest starts were being counted as
the worst ones.

The historical TUI emitter added the ``None -> True`` edge too, so logs after
2026-08-14 are self-describing. For archived logs this script falls back to a
second, independent anchor: the DEBUG line

    STT mic source -> aec (aec: alive=True callback=True | ...)

historically emitted from ``_on_vad_poll``, on a 150 ms ``set_interval`` with the
resolving call OUTSIDE the ``state is RECORDING`` guard — so it is unconditional
and speech-independent, and its resolution is better than the 1 Hz watchdog's.
It carries the same compound predicate the watchdog uses
(``is_alive and has_received_callback``).

A ``start`` with neither anchor before the next ``start`` or end of the log
has no observed proof of life. That includes replaced instances and trailing
starts; it does not establish that every instance was declared dead. These
unproved starts are reported separately and never dropped from the denominator.

HISTORICAL RESOLUTION CAVEAT: ``alive_flip`` was
emitted by the 1 Hz watchdog tick, not by the callback itself, so a duration
from that anchor is the true first-callback latency rounded UP to the next tick
— an over-estimate of up to 1.0s. Durations from the STT anchor are quantized
to 150 ms instead. Each observation records which anchor produced it; do not
pool them without looking. Native ``MonitoringMixin._stamp_aec_started`` and
``AECRecoveryMixin._log_aec_outcome`` retain the same start/alive schema;
the shared ``capture._resolve_stt_mic`` retains the STT schema. The parser is
logger-independent, so both native and archived TUI lines use these anchors.
Native observations run at the configured poll cadence (150 ms by default)
while recording and eligible for monitoring, not the historical 1 Hz tick.
The report retains its historical 1.0s resolution allowance; it is not a
measurement of native callback latency or proof of a hardware threshold.

Usage:
    python scripts/analyze_aec_warmup.py              # .logs/scarecrow.log*
    python scripts/analyze_aec_warmup.py path/to/scarecrow.log …
    python scripts/analyze_aec_warmup.py --reason cold_start
"""

from __future__ import annotations

import argparse
import glob
import re
import statistics
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from scarecrow.log_format import parse_stamp

DEFAULT_LOG_GLOB = str(
    Path(__file__).resolve().parent.parent / ".logs" / "scarecrow.log*"
)
LEGACY_LOG_GLOB = str(Path.home() / ".cache" / "scarecrow" / "debug.log*")

_START_RE = re.compile(
    r"^(?P<stamp>\d{4}-\d{2}-\d{2}[ T]\S+) .*watchdog tag=aec event=start "
    r"reason=(?P<reason>\S+) t=(?P<t>[\d.]+)"
)
#: ``from=None`` is the first-observation edge added 2026-08-14; ``from=False``
#: is a genuine revival. Both are "this instance is now proven alive". A
#: ``from=True to=False`` line is a DEATH and must never match here.
_ALIVE_RE = re.compile(
    r"^(?P<stamp>\d{4}-\d{2}-\d{2}[ T]\S+) .*watchdog tag=aec event=alive_flip "
    r"from=(?P<from>False|None) to=True t=(?P<t>[\d.]+)"
)
#: Fallback anchor for logs written before the emitter fix. Speech-independent
#: (see module docstring). No monotonic ``t=``, so it is paired on the log's own
#: wall-clock stamp, which carries millisecond precision.
_STT_AEC_RE = re.compile(
    r"^(?P<stamp>\d{4}-\d{2}-\d{2}[ T]\S+) "
    r".*STT mic source -> aec \(aec: alive=True callback=True"
)

#: Shared aec_recovery.WARMUP_GRACE at the time of writing. Only used to
#: label observations as inside/outside the current grace — the script reads
#: nothing from the app, so it stays runnable against archived logs.
CURRENT_GRACE = 10.0
#: Historical watchdog tick; retained report allowance, not native poll cadence.
TICK_SECONDS = 1.0


@dataclass
class Warmup:
    stamp: str
    reason: str
    source: str
    duration: float | None  # None => never proved alive
    #: Which signal established liveness: "watchdog" (alive_flip, 1.0s
    #: quantization) or "stt" (the 150 ms VAD-poll source flip). None when the
    #: start never proved alive at all.
    anchor: str | None = None


def _parse_stamp(raw: str) -> datetime | None:
    """Parse a legacy asctime (``2026-08-14 16:51:53,899``) or a current UTC stamp."""
    return parse_stamp(raw)


def parse_log(path: Path) -> list[Warmup]:
    """Pair each start with the FIRST liveness evidence that follows it.

    Whichever anchor lands first wins — the watchdog's ``alive_flip`` and the
    STT source flip are two observations of the same predicate at different
    resolutions, so the earlier one is the tighter bound on when the instance
    actually became usable. Taking the earlier one also means a log containing
    both (anything written after the 2026-08-14 emitter fix) does not
    double-count, and one containing only the STT line (an archived log where
    the instance was alive at its first tick) is still measured instead of
    being written off as a failure.
    """
    results: list[Warmup] = []
    pending: Warmup | None = None
    pending_t = 0.0
    pending_dt: datetime | None = None

    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        print(f"  ! could not read {path}: {exc}", file=sys.stderr)
        return results

    for line in lines:
        start = _START_RE.match(line)
        if start:
            if pending is not None:
                # Replaced before it ever proved alive.
                results.append(pending)
            pending = Warmup(
                stamp=start.group("stamp"),
                reason=start.group("reason"),
                source=path.name,
                duration=None,
            )
            pending_t = float(start.group("t"))
            pending_dt = _parse_stamp(start.group("stamp"))
            continue

        if pending is None:
            continue

        alive = _ALIVE_RE.match(line)
        if alive:
            pending.duration = float(alive.group("t")) - pending_t
            pending.anchor = "watchdog"
            results.append(pending)
            pending = None
            continue

        stt = _STT_AEC_RE.match(line)
        if stt and pending_dt is not None:
            flipped = _parse_stamp(stt.group("stamp"))
            if flipped is None:
                continue
            delta = (flipped - pending_dt).total_seconds()
            # A source flip logged BEFORE its start line belongs to the
            # previous instance (the routing tick that observed the old
            # capture), not this one. Negative deltas are dropped rather than
            # clamped to 0.0 — a zero would read as an instant warm-up.
            if delta < 0:
                continue
            pending.duration = delta
            pending.anchor = "stt"
            results.append(pending)
            pending = None

    if pending is not None:
        results.append(pending)
    return results


def _summarize(label: str, observations: list[Warmup]) -> None:
    proved = [o for o in observations if o.duration is not None]
    unproved = [o for o in observations if o.duration is None]
    print(f"\n{label} — {len(observations)} start(s)")
    if not observations:
        return

    for obs in observations:
        if obs.duration is None:
            print(f"  {obs.stamp}  NEVER PROVED ALIVE   ({obs.source})")
        else:
            flag = "  <-- EXCEEDS GRACE" if obs.duration >= CURRENT_GRACE else ""
            print(
                f"  {obs.stamp}  {obs.duration:6.3f}s  [{obs.anchor:8s}] "
                f"({obs.source}){flag}"
            )

    if proved:
        durations = sorted(o.duration for o in proved)  # type: ignore[misc]
        over = [d for d in durations if d >= CURRENT_GRACE]
        by_watchdog = [o for o in proved if o.anchor == "watchdog"]
        print(
            f"\n  n={len(durations)}  min={durations[0]:.3f}s  "
            f"median={statistics.median(durations):.3f}s  max={durations[-1]:.3f}s"
        )
        print(
            f"  over the current {CURRENT_GRACE:.1f}s grace: "
            f"{len(over)}/{len(durations)}"
        )
        if by_watchdog and len(by_watchdog) != len(proved):
            # Spelled out because the watchdog-anchored subset is the one a
            # pre-2026-08-14 reading of this data would have shown ALONE, and
            # its median is systematically higher (see the survivorship note
            # in the module docstring). Printing both stops the old figure
            # from being quoted as if it described all cold starts.
            wd = sorted(o.duration for o in by_watchdog)  # type: ignore[misc]
            print(
                f"  of which watchdog-anchored only: n={len(wd)} "
                f"median={statistics.median(wd):.3f}s "
                f"(the pre-fix visible population — a slow-tail median)"
            )
        # The number that actually answers "what should the grace be": the
        # slowest observed warm-up, plus the tick it may have been rounded
        # down from, plus margin. Stated, not applied.
        print(
            f"  a grace covering every observation here needs to exceed "
            f"{durations[-1]:.3f}s (+{TICK_SECONDS:.1f}s tick resolution)"
        )
    if unproved:
        print(
            f"  {len(unproved)} start(s) never proved alive — no liveness anchor "
            f"observed (these are not warm-up samples)"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "logs", nargs="*", help=f"debug.log paths (default: {DEFAULT_LOG_GLOB})"
    )
    parser.add_argument(
        "--reason",
        help="only report starts with this reason (e.g. cold_start, tier1_restart)",
    )
    args = parser.parse_args()

    default_paths = sorted(glob.glob(DEFAULT_LOG_GLOB)) or sorted(
        glob.glob(LEGACY_LOG_GLOB)
    )
    paths = [Path(p) for p in (args.logs or default_paths)]
    paths = [p for p in paths if p.is_file()]
    if not paths:
        print("No debug.log files found.", file=sys.stderr)
        return 1

    print(f"Reading {len(paths)} log file(s): {', '.join(p.name for p in paths)}")

    observations: list[Warmup] = []
    for path in paths:
        observations.extend(parse_log(path))

    if args.reason:
        observations = [o for o in observations if o.reason == args.reason]

    if not observations:
        print("No AEC start events found.")
        return 0

    by_reason: dict[str, list[Warmup]] = {}
    for obs in observations:
        by_reason.setdefault(obs.reason, []).append(obs)

    # cold_start first — it is the one the grace question turns on, because it
    # is the only reason where instance age and session elapsed coincide.
    for reason in sorted(by_reason, key=lambda r: (r != "cold_start", r)):
        _summarize(f"reason={reason}", by_reason[reason])

    print(
        f"\nNote: durations are quantized to the {TICK_SECONDS:.1f}s watchdog "
        f"tick that emits alive_flip, so each is an over-estimate of true "
        f"first-callback latency by up to {TICK_SECONDS:.1f}s."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

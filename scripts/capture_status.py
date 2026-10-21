#!/usr/bin/env python3
"""Print live capture state and health while a recording runs (read-only).

Usage:
    uv run python scripts/capture_status.py            # summary + last 5 lines
    uv run python scripts/capture_status.py --lines 20
    uv run python scripts/capture_status.py --json     # raw sidecar

Reads ``.logs/capture_health.json``, which the capture monitor replaces every
few seconds (``scarecrow/capture_executor/capture_health.py``), and the tail of
the live session's ``transcript.jsonl``. Files are opened read-only; nothing is
locked, written or sent to the app, so it is safe during a recording.

Exit status: 0 when a recording's sidecar is fresh, 2 when no recording is
running (idle, stale or missing sidecar), 1 when the sidecar is unreadable.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import deque
from datetime import UTC, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from scarecrow.capture_executor.capture_health import (  # noqa: E402
    default_health_path,
)
from scarecrow.session.active_marker import session_is_live  # noqa: E402

STALE_SECONDS = 15.0
EXIT_NOT_RECORDING = 2


def read_health(path: Path) -> dict | None:
    """The parsed sidecar, or None when it does not exist."""
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        return None


def age_seconds(health: dict, now: datetime | None = None) -> float | None:
    """Seconds since the sidecar was written, or None if undated."""
    try:
        stamp = datetime.fromisoformat(str(health["updated_at"]))
    except (KeyError, ValueError):
        return None
    return ((now or datetime.now(UTC)) - stamp).total_seconds()


def transcript_tail(session_dir: Path, count: int) -> list[str]:
    """Last *count* transcript lines as ``[source] text``, read-only."""
    path = session_dir / "transcript.jsonl"
    lines: deque[str] = deque(maxlen=max(0, count))
    try:
        with path.open("r", encoding="utf-8") as handle:
            for raw in handle:
                try:
                    event = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") == "transcript":
                    text = str(event.get("text", "")).strip()
                    lines.append(f"[{event.get('source', '?')}] {text}")
    except OSError:
        return []
    return list(lines)


def _level(source: dict) -> str:
    if source.get("muted"):
        return "muted"
    peak = source.get("window_peak_dbfs")
    return "no data" if peak is None else f"{peak:.0f} dBFS peak"


def summarize(health: dict, age: float | None, tail: list[str]) -> str:
    """Human-readable status block."""
    mic = health.get("mic") or {}
    sys_ = health.get("sys") or {}
    parts = [
        f"State: {health.get('state')} (updated {age:.0f} s ago)"
        if age is not None
        else f"State: {health.get('state')}",
        f"Session: {health.get('session_dir')}  elapsed {health.get('elapsed')} s",
        f"Mic: {mic.get('uid')}  {_level(mic)}  gain x{mic.get('gain')}"
        + (
            f"  CALL MODE (boost x{mic.get('call_mode_gain'):.0f})"
            if mic.get("call_mode")
            else ""
        )
        + f"  last callback {mic.get('seconds_since_callback')} s ago",
        f"System: {_level(sys_)}  "
        f"last callback {sys_.get('seconds_since_callback')} s ago",
        f"Alerts: {', '.join(health.get('alerts') or []) or 'none'}",
    ]
    if tail:
        parts.append("Last lines:")
        parts.extend(f"  {line}" for line in tail)
    return "\n".join(parts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--lines", type=int, default=5)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--path", type=Path, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    path = args.path or default_health_path()
    try:
        health = read_health(path)
    except (OSError, ValueError) as exc:
        print(f"Capture status unreadable: {exc}", file=sys.stderr)
        return 1
    if health is None:
        print("No capture status yet (no recording since the app started).")
        return EXIT_NOT_RECORDING
    if args.json:
        print(json.dumps(health, indent=2))
    age = age_seconds(health)
    state = health.get("state")
    session_dir = health.get("session_dir")
    live = bool(session_dir) and session_is_live(Path(session_dir))
    if not args.json:
        tail = transcript_tail(Path(session_dir), args.lines) if session_dir else []
        print(summarize(health, age, tail))
    if state == "idle":
        print("Not recording.")
        return EXIT_NOT_RECORDING
    if age is None or age > STALE_SECONDS or not live:
        print("Status is stale or the recording owner is gone; not recording.")
        return EXIT_NOT_RECORDING
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

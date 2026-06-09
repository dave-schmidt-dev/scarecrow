"""Spike: render an existing session as a two-column time-bucketed view.

Reads a finished session's ``transcript.jsonl`` and lays it out in a Textual
``DataTable`` with three columns: ``Time``, ``Mic``, ``Sys``.  Rows correspond
to fixed wall-clock buckets (default 5 seconds) so the two columns are
**time-aligned**: row N on the mic side covers the same elapsed window as row
N on the sys side.  Use ``+`` / ``-`` to bump the bucket size and re-render.

This is a **layout evaluation tool**, not a production code path.  It does not
touch the real TUI.  Goal: decide whether the per-time-bucket two-column
layout is worth a full rewrite of ``app.py``'s ``_record_transcript`` before
committing to one.

Usage (in order of preference)::

    .venv/bin/python scripts/spike.py            # most recent session
    .venv/bin/python scripts/spike.py mike       # most recent matching "mike"
    .venv/bin/python scripts/spike.py <path>     # explicit dir or transcript.jsonl
    .venv/bin/python scripts/spike.py --bucket 8 # any of the above, custom bucket

Keys::

    + / =    Bigger buckets (slower scroll, more text per row)
    -        Smaller buckets (faster scroll, less text per row)
    q / esc  Quit
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import ClassVar

from rich.align import Align
from rich.console import Group
from rich.padding import Padding
from rich.table import Table as RichTable
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.events import Resize
from textual.widgets import Footer, Header, Static

_IGNORED_KINDS = frozenset(
    {
        "session_start",
        "session_end",
        "session_metrics",
        "recording_start",
        "warning",
        "segment_boundary",
        "session_renamed",
        "session_meta",
    }
)


def load_events(transcript_path: Path) -> list[dict]:
    events: list[dict] = []
    with transcript_path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return events


def fmt_time(seconds: int) -> str:
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _banner_for(ev: dict) -> str | None:
    kind = ev.get("type", "")
    if kind == "note":
        tag = (ev.get("tag") or "NOTE").upper()
        if tag == "SPEAKERS":
            return None
        text = (ev.get("text") or "").strip()
        return f"[{tag}] {text}" if text else None
    if kind == "divider":
        # Auto-emitted timing markers; not surfaced in this view.
        return None
    if kind == "pause":
        return "recording paused"
    if kind == "resume":
        return "recording resumed"
    if kind in ("mute", "unmute"):
        src = "Mic" if ev.get("source", "mic") == "mic" else "Sys"
        action = "muted" if kind == "mute" else "unmuted"
        return f"{src} {action}"
    return None


def bucket_events(events: list[dict], bucket_seconds: int) -> list[dict]:
    """Return one dict per bucket index in elapsed-time order.

    Each dict has ``{time, mic, sys, banners}``.  ``banners`` is a list of
    non-transcript event descriptions that landed in this bucket; they render
    as their own rows so the eye can clearly distinguish system events from
    speech.
    """
    if bucket_seconds < 1:
        bucket_seconds = 1

    buckets: dict[int, dict] = {}
    max_bucket = -1

    for ev in events:
        kind = ev.get("type", "")
        if kind in _IGNORED_KINDS:
            continue
        elapsed = int(ev.get("elapsed", 0) or 0)
        idx = elapsed // bucket_seconds
        max_bucket = max(max_bucket, idx)
        b = buckets.setdefault(idx, {"mic": [], "sys": [], "banners": []})

        if kind == "transcript":
            text = (ev.get("text") or "").strip()
            if not text:
                continue
            speaker = ev.get("speaker")
            source = ev.get("source") or "mic"
            line = f"[{speaker}] {text}" if speaker else text
            (b["sys"] if source == "sys" else b["mic"]).append(line)
        else:
            banner = _banner_for(ev)
            if banner:
                b["banners"].append(banner)

    out: list[dict] = []
    for idx in range(max_bucket + 1):
        b = buckets.get(idx, {"mic": [], "sys": [], "banners": []})
        out.append(
            {
                "time": fmt_time(idx * bucket_seconds),
                "mic": " ".join(b["mic"]),
                "sys": " ".join(b["sys"]),
                "banners": b["banners"],
            }
        )
    return out


class SpikeApp(App):
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("plus,equal", "increase_bucket", "Bigger buckets"),
        Binding("minus", "decrease_bucket", "Smaller buckets"),
        Binding("q,escape", "quit", "Quit"),
    ]

    CSS = """
    VerticalScroll {
        height: 1fr;
    }
    Static#grid {
        width: 100%;
        height: auto;
    }
    """

    def __init__(
        self, events: list[dict], bucket_seconds: int, session_name: str
    ) -> None:
        super().__init__()
        self._events = events
        self._bucket_seconds = bucket_seconds
        self._session_name = session_name

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        yield VerticalScroll(Static(id="grid"))
        yield Footer()

    def on_mount(self) -> None:
        self._render_table()

    def on_resize(self, event: Resize) -> None:
        del event
        self._render_table()

    def _new_table_chunk(self, *, show_header: bool) -> RichTable:
        t = RichTable(
            show_header=show_header,
            show_lines=False,
            expand=True,
            padding=(0, 1),
            header_style="bold",
        )
        t.add_column("Time", width=8, no_wrap=True, style="dim")
        t.add_column("Mic", ratio=1, overflow="fold")
        t.add_column("Sys", ratio=1, overflow="fold")
        return t

    def _render_table(self) -> None:
        self.title = f"Spike · {self._session_name}"
        rows = bucket_events(self._events, self._bucket_seconds)
        non_empty_buckets = 0

        chunks: list = []
        current = self._new_table_chunk(show_header=True)

        def flush() -> None:
            nonlocal current
            if current.row_count == 0:
                return
            chunks.append(current)
            current = self._new_table_chunk(show_header=False)

        for row in rows:
            time_cell = row["time"]
            for banner in row["banners"]:
                flush()
                chunks.append(
                    Padding(
                        Align.center(Text(f"{time_cell}  ·  {banner}", style="dim")),
                        (1, 0),
                    )
                )
            mic_text = row["mic"]
            sys_text = row["sys"]
            if not mic_text and not sys_text and not row["banners"]:
                current.add_row(time_cell, Text("·", style="dim"), "")
                continue
            if mic_text or sys_text:
                non_empty_buckets += 1
            current.add_row(
                time_cell,
                mic_text or "",
                Text(sys_text, style="italic") if sys_text else "",
            )

        if current.row_count > 0:
            chunks.append(current)

        self.query_one("#grid", Static).update(Group(*chunks))
        self.sub_title = (
            f"bucket {self._bucket_seconds}s  ·  "
            f"{len(rows)} rows ({non_empty_buckets} active)  ·  "
            f"+ / - to adjust  ·  q to quit"
        )

    def action_increase_bucket(self) -> None:
        self._bucket_seconds = min(60, self._bucket_seconds + 1)
        self._render_table()

    def action_decrease_bucket(self) -> None:
        self._bucket_seconds = max(1, self._bucket_seconds - 1)
        self._render_table()


_DEFAULT_RECORDINGS_DIR = Path.home() / "recordings"


def _resolve_session(session_arg: str | None) -> Path:
    """Resolve the session argument to a transcript.jsonl path.

    Resolution order:
      1. ``session_arg`` is an existing path → use it (dir or .jsonl).
      2. ``session_arg`` is a substring → pick the most recently modified
         session directory under ~/recordings whose name contains it.
      3. ``session_arg`` is None → pick the most recent session directory
         under ~/recordings.
    """
    if session_arg:
        as_path = Path(session_arg).expanduser()
        if as_path.exists():
            return as_path / "transcript.jsonl" if as_path.is_dir() else as_path

    candidates = sorted(
        (p for p in _DEFAULT_RECORDINGS_DIR.glob("*") if p.is_dir()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if session_arg:
        needle = session_arg.lower()
        candidates = [p for p in candidates if needle in p.name.lower()]
        if not candidates:
            raise SystemExit(
                f"No session under {_DEFAULT_RECORDINGS_DIR} matches '{session_arg}'"
            )
    if not candidates:
        raise SystemExit(
            f"No sessions found under {_DEFAULT_RECORDINGS_DIR}. Pass an explicit path."
        )
    return candidates[0] / "transcript.jsonl"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "session",
        nargs="?",
        default=None,
        help=(
            "Session dir, transcript.jsonl path, or substring match against "
            "~/recordings/* (default: most recent session)"
        ),
    )
    parser.add_argument(
        "--bucket",
        type=int,
        default=5,
        help="Seconds per row (default: 5)",
    )
    args = parser.parse_args()

    transcript_path = _resolve_session(args.session)
    if not transcript_path.exists():
        raise SystemExit(f"transcript.jsonl not found at {transcript_path}")

    session_name = transcript_path.parent.name
    events = load_events(transcript_path)
    if not events:
        raise SystemExit(f"No events parsed from {transcript_path}")

    SpikeApp(events, args.bucket, session_name).run()


if __name__ == "__main__":
    main()

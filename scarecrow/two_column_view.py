"""Two-column time-bucketed transcript view for the live TUI.

Pure rendering logic — knows nothing about Textual. Holds timeline state,
accepts streamed transcript and banner events, exposes a Rich renderable
that the app.py Static widget consumes.

The bucket store is keyed by bucket index (not append order) so out-of-order
elapsed times — which DO occur in practice because mic and sys batches drain on
different schedules (cf. ``VAD_MAX_BUFFER_SECONDS=30`` for mic vs.
``SYS_VAD_MAX_BUFFER_SECONDS=10`` for sys in config.py) — still merge into the
correct row instead of creating duplicate buckets for the same time window.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from rich.align import Align
from rich.console import Group, RenderableType
from rich.markup import escape
from rich.padding import Padding
from rich.table import Table as RichTable
from rich.text import Text


@dataclass
class _Bucket:
    idx: int
    mic: list[str] = field(default_factory=list)
    sys: list[str] = field(default_factory=list)
    divider_before: bool = False


@dataclass
class _Banner:
    bucket_idx: int  # which time bucket this banner sits beneath
    seq: int  # insertion-order tiebreaker for banners with the same bucket_idx
    text: str


class TwoColumnView:
    """Live transcript view: time-bucketed two-column rendering.

    Public API:
        add_transcript(text, *, source, elapsed, speaker=None, show_divider=False)
        add_banner(text, *, elapsed)
        reset()
        prune_oldest(keep_buckets: int)
        render() -> RenderableType
        bucket_seconds: int  (read-only property)
        bucket_count: int    (read-only property; for pruning logic)
    """

    def __init__(self, bucket_seconds: int = 5) -> None:
        self._bucket_seconds = max(1, bucket_seconds)
        self._buckets: dict[int, _Bucket] = {}
        self._banners: list[_Banner] = []
        self._banner_seq: int = 0
        self._session_start_epoch: float | None = None

    @property
    def bucket_seconds(self) -> int:
        return self._bucket_seconds

    @property
    def bucket_count(self) -> int:
        return len(self._buckets)

    def _get_or_create_bucket(self, idx: int) -> _Bucket:
        bucket = self._buckets.get(idx)
        if bucket is None:
            bucket = _Bucket(idx=idx)
            self._buckets[idx] = bucket
        return bucket

    def add_transcript(
        self,
        text: str,
        *,
        source: str,
        elapsed: int | float,
        speaker: str | None = None,
        show_divider: bool = False,
    ) -> None:
        """Add a transcript segment to the timeline.

        Escapes Rich markup in ``text`` before storing so that bracket sequences
        in transcript content (e.g. ``[laughter]``) are not interpreted as
        styling tags in the live display.  Coerces ``elapsed`` to ``int``
        defensively — callers may pass floats.  Empty or whitespace-only text is
        silently dropped. ``show_divider`` is the app's canonical batch-window
        decision and starts a visual section before this bucket.
        """
        text = text.strip()
        if not text:
            return
        # Escape Rich markup BEFORE storing — protects the live display from
        # transcript content that contains `[`/`]` which Rich would otherwise
        # interpret as styling tags.
        text = escape(text)
        idx = int(elapsed) // self._bucket_seconds
        bucket = self._get_or_create_bucket(idx)
        # The app owns the session divider cadence and reset points. Keep this
        # pure rendering state in lockstep with that explicit decision rather
        # than maintaining another elapsed-time clock in the view.
        bucket.divider_before = bucket.divider_before or show_divider
        line = f"[{escape(speaker)}] {text}" if speaker else text
        (bucket.sys if source == "sys" else bucket.mic).append(line)

    def add_banner(self, text: str, *, elapsed: int | float) -> None:
        """Add a banner event (pause, mute, segment rotation, etc.) to the timeline.

        Banners are NOT escaped — callers control the text.  The banner is
        placed after the bucket that contains ``elapsed``, so it sits visually
        between bucket N and bucket N+1 in the rendered output.
        """
        idx = int(elapsed) // self._bucket_seconds
        self._banner_seq += 1
        self._banners.append(_Banner(bucket_idx=idx, seq=self._banner_seq, text=text))

    def reset(self, session_start_epoch: float | None = None) -> None:
        """Clear the entire timeline (call at the start of each new session).

        If ``session_start_epoch`` (Unix epoch seconds) is provided, the Time
        column renders a wall-clock ``HH:MM`` label alongside the elapsed
        label so notes in the overlay (which show wall-clock time) can be
        cross-referenced against transcript rows in the grid.
        """
        self._buckets.clear()
        self._banners.clear()
        self._banner_seq = 0
        self._session_start_epoch = session_start_epoch

    def prune_oldest(self, keep_buckets: int) -> None:
        """Drop the oldest buckets (and their adjacent banners) until
        ``bucket_count <= keep_buckets``.

        Mirrors the existing ``_prune_richlog`` cap on the legacy widget.
        """
        target = max(0, keep_buckets)
        while len(self._buckets) > target:
            oldest_idx = min(self._buckets)
            del self._buckets[oldest_idx]
            self._banners = [b for b in self._banners if b.bucket_idx > oldest_idx]

    def render(self) -> RenderableType:
        """Build and return a Rich renderable for the current timeline state.

        Items are sorted by ``(bucket_idx, kind, seq)`` where kind=0 for
        buckets and kind=1 for banners, so buckets always render before
        same-idx banners (banner sits between bucket N and bucket N+1).
        Consecutive buckets without intervening banners land in one ``Table``
        chunk; a banner flushes the current table and inserts a centred dim
        ``Padding`` before the next table begins (without a header row).
        """
        items: list[tuple[int, int, int, _Bucket | _Banner]] = []
        for bucket in self._buckets.values():
            items.append((bucket.idx, 0, 0, bucket))
        for banner in self._banners:
            items.append((banner.bucket_idx, 1, banner.seq, banner))
        items.sort(key=lambda x: (x[0], x[1], x[2]))

        chunks: list = []
        current_table: RichTable | None = None
        first_table = True

        show_wall = self._session_start_epoch is not None

        def new_table() -> RichTable:
            nonlocal first_table
            t = RichTable(
                show_header=first_table,
                show_lines=False,
                expand=True,
                padding=(0, 1),
                header_style="bold",
            )
            t.add_column("Time", width=8, no_wrap=True)
            t.add_column("Mic", ratio=1, overflow="fold")
            t.add_column("Sys", ratio=1, overflow="fold")
            first_table = False
            return t

        def _time_label(bucket_idx: int) -> Text | str:
            """Render the time cell.

            Two-line stacked layout when ``session_start_epoch`` is set:
            elapsed on the first line (``dim``), wall-clock on the second
            (``grey42`` — noticeably lighter than ``dim`` so the eye reads
            elapsed as primary). Falls back to single-line elapsed when no
            session epoch is set (so existing test render output is stable).
            """
            bucket_start = bucket_idx * self._bucket_seconds
            elapsed_label = _fmt_time(bucket_start)
            if not show_wall:
                return Text(elapsed_label, style="dim")
            wall_label = _fmt_wallclock(
                (self._session_start_epoch or 0.0) + bucket_start
            )
            cell = Text()
            cell.append(elapsed_label, style="dim")
            cell.append("\n")
            cell.append(wall_label, style="grey42")
            return cell

        for item_index, (_idx, _kind, _seq, item) in enumerate(items):
            if isinstance(item, _Banner):
                if current_table is not None and current_table.row_count > 0:
                    chunks.append(current_table)
                    current_table = None
                # Banners use elapsed only (not the stacked wall-clock label) so
                # the centered line stays single-line. f-string interpolation of
                # the stacked Text would collapse to its .plain attribute with
                # an embedded ``\n``, splitting the banner across two lines.
                bucket_start = item.bucket_idx * self._bucket_seconds
                chunks.append(
                    Padding(
                        Align.center(
                            Text(
                                f"{_fmt_time(bucket_start)}  ·  {item.text}",
                                style="dim",
                            )
                        ),
                        (1, 0),
                    )
                )
            else:
                if current_table is None:
                    current_table = new_table()
                mic_text = " ".join(item.mic)
                sys_text = " ".join(item.sys)
                next_item = (
                    items[item_index + 1][3] if item_index + 1 < len(items) else None
                )
                current_table.add_row(
                    _time_label(item.idx),
                    mic_text or "",
                    Text(sys_text, style="italic") if sys_text else "",
                    # The next batch's row begins a fresh time window. Rich
                    # draws the rule after this row, preserving both lanes'
                    # independent wrapping and the single scrolling surface.
                    end_section=(
                        isinstance(next_item, _Bucket) and next_item.divider_before
                    ),
                )

        if current_table is not None and current_table.row_count > 0:
            chunks.append(current_table)

        return Group(*chunks)


def _fmt_wallclock(epoch_seconds: float) -> str:
    """Format a Unix epoch timestamp as ``HH:MM`` (24h, local time)."""
    from datetime import datetime

    return datetime.fromtimestamp(epoch_seconds).strftime("%H:%M")


def _fmt_time(seconds: int) -> str:
    """Format elapsed seconds as ``M:SS`` (under 1 hour) or ``H:MM:SS``.

    Negative inputs (which should never occur in production) are clamped to 0
    to avoid Python's floored-division producing visually wrong strings like
    ``-1:59:55``.
    """
    seconds = max(0, seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"

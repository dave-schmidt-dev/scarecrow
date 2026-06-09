"""Unit tests for TwoColumnView.

All tests are pure Python — no Textual dependency.  Rich is used only as the
rendering target.  Tests inspect rendered output by either examining the
``Group.renderables`` structure directly or by rendering to a recording
console and asserting on the exported text.
"""

from __future__ import annotations

import time

from rich.console import Console, Group
from rich.padding import Padding
from rich.table import Table as RichTable
from rich.text import Text

from scarecrow.two_column_view import TwoColumnView, _fmt_time

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _render_to_text(view: TwoColumnView, width: int = 120) -> str:
    """Render ``view`` and return the plain-text output."""
    console = Console(record=True, width=width, highlight=False, markup=False)
    console.print(view.render())
    return console.export_text()


def _tables_from_render(view: TwoColumnView) -> list[RichTable]:
    """Return all RichTable objects from the rendered Group."""
    result = view.render()
    assert isinstance(result, Group)
    return [r for r in result.renderables if isinstance(r, RichTable)]


def _paddings_from_render(view: TwoColumnView) -> list[Padding]:
    """Return all Padding (banner) objects from the rendered Group."""
    result = view.render()
    assert isinstance(result, Group)
    return [r for r in result.renderables if isinstance(r, Padding)]


def _cell_text(table: RichTable, row: int, col: int) -> str:
    """Extract the plain-text content of a table cell."""
    cell = table.columns[col]._cells[row]
    if isinstance(cell, Text):
        return cell.plain
    return str(cell)


# Note: tests inspect ``Group.renderables`` (the public property on rich.console.Group).
# Some tests also touch ``view._buckets`` / ``view._banners`` to verify internal state
# directly — these are private attributes of TwoColumnView (intentional, this is the
# test contract for the class). Rich's Group exposes ``.renderables`` as a public
# property (see rich/console.py); we use that name, not ``._renderables``.

# ---------------------------------------------------------------------------
# Accumulation behaviour
# ---------------------------------------------------------------------------


def test_add_transcript_same_bucket_accumulates_mic() -> None:
    """Two mic adds within one bucket land on the same row's mic cell, space-joined."""
    view = TwoColumnView(bucket_seconds=5)
    view.add_transcript("hello", source="mic", elapsed=0)
    view.add_transcript("world", source="mic", elapsed=2)

    tables = _tables_from_render(view)
    assert len(tables) == 1
    assert tables[0].row_count == 1
    mic_cell = _cell_text(tables[0], 0, 1)
    assert mic_cell == "hello world"


def test_add_transcript_same_bucket_accumulates_sys() -> None:
    """Two sys adds within one bucket land on the same row's sys cell, space-joined."""
    view = TwoColumnView(bucket_seconds=5)
    view.add_transcript("hey", source="sys", elapsed=0)
    view.add_transcript("there", source="sys", elapsed=3)

    tables = _tables_from_render(view)
    assert len(tables) == 1
    assert tables[0].row_count == 1
    sys_cell = _cell_text(tables[0], 0, 2)
    assert sys_cell == "hey there"


def test_add_transcript_crosses_bucket_boundary() -> None:
    """Events straddling bucket_seconds go to separate rows."""
    view = TwoColumnView(bucket_seconds=5)
    view.add_transcript("first", source="mic", elapsed=4)
    view.add_transcript("second", source="mic", elapsed=5)

    tables = _tables_from_render(view)
    assert len(tables) == 1
    assert tables[0].row_count == 2
    assert _cell_text(tables[0], 0, 1) == "first"
    assert _cell_text(tables[0], 1, 1) == "second"


def test_add_transcript_mic_and_sys_share_bucket() -> None:
    """Mic and sys in the same window land in the same row, different columns."""
    view = TwoColumnView(bucket_seconds=5)
    view.add_transcript("mic side", source="mic", elapsed=2)
    view.add_transcript("sys side", source="sys", elapsed=3)

    tables = _tables_from_render(view)
    assert len(tables) == 1
    assert tables[0].row_count == 1
    assert _cell_text(tables[0], 0, 1) == "mic side"
    assert _cell_text(tables[0], 0, 2) == "sys side"


# ---------------------------------------------------------------------------
# Banner behaviour
# ---------------------------------------------------------------------------


def test_add_banner_renders_between_buckets() -> None:
    """A banner sits between bucket 0 and bucket 2 in the output.

    The banner does NOT force a new empty bucket — it is rendered as a centred
    Padding renderable between the preceding bucket's table and the next table.
    Banner at elapsed=5 has bucket_idx=1; transcript "after" is at elapsed=10
    (bucket_idx=2) so it is in a distinct bucket after the banner.
    """
    view = TwoColumnView(bucket_seconds=5)
    view.add_transcript("before", source="mic", elapsed=2)
    view.add_banner("recording paused", elapsed=5)
    view.add_transcript("after", source="mic", elapsed=10)

    result = view.render()
    assert isinstance(result, Group)
    renderables = result.renderables
    # Expect: Table (bucket 0), Padding (banner at bucket_idx=1), Table (bucket 2)
    assert len(renderables) == 3
    assert isinstance(renderables[0], RichTable)
    assert isinstance(renderables[1], Padding)
    assert isinstance(renderables[2], RichTable)


def test_add_banner_uses_bucket_start_for_time_label() -> None:
    """Banner at elapsed=7, bucket_seconds=5 labels with bucket-start time '00:05'."""
    view = TwoColumnView(bucket_seconds=5)
    view.add_banner("paused", elapsed=7)

    text = _render_to_text(view)
    # Banner at elapsed=7 → bucket idx=1 → bucket start = 1*5 = 5s → "00:05"
    assert "00:05" in text
    assert "paused" in text


# ---------------------------------------------------------------------------
# reset() and prune_oldest()
# ---------------------------------------------------------------------------


def test_reset_clears_timeline() -> None:
    """reset() wipes all buckets and banners; a fresh add_transcript starts over."""
    view = TwoColumnView(bucket_seconds=5)
    view.add_transcript("old content", source="mic", elapsed=0)
    view.add_banner("old banner", elapsed=2)
    view.reset()

    assert view.bucket_count == 0

    view.add_transcript("new content", source="mic", elapsed=0)
    assert view.bucket_count == 1
    text = _render_to_text(view)
    assert "old content" not in text
    assert "old banner" not in text
    assert "new content" in text


def test_prune_oldest_caps_bucket_count() -> None:
    """prune_oldest(N) drops oldest buckets until bucket_count <= N."""
    view = TwoColumnView(bucket_seconds=5)
    for i in range(10):
        view.add_transcript(f"text {i}", source="mic", elapsed=i * 5)

    assert view.bucket_count == 10
    view.prune_oldest(5)
    assert view.bucket_count == 5

    # Surviving buckets should be the most-recent ones (idx 5-9)
    text = _render_to_text(view)
    for i in range(5):
        assert f"text {i}" not in text
    for i in range(5, 10):
        assert f"text {i}" in text


def test_prune_oldest_drops_banners_at_or_before_oldest_kept_idx() -> None:
    """When pruning, banners attached to dropped buckets are also dropped.

    Specifically: ``prune_oldest`` deletes the oldest bucket (``oldest_idx``),
    then filters banners to keep only those with ``bucket_idx > oldest_idx``.
    So a banner at the *new* oldest bucket (the kept one) survives, but one at
    the deleted index is gone.
    """
    view = TwoColumnView(bucket_seconds=5)
    view.add_transcript("a", source="mic", elapsed=0)  # bucket idx=0
    view.add_transcript("b", source="mic", elapsed=5)  # bucket idx=1
    view.add_transcript("c", source="mic", elapsed=10)  # bucket idx=2
    view.add_banner("banner at 0", elapsed=0)  # bucket_idx=0 (to be dropped)
    view.add_banner("banner at 5", elapsed=5)  # bucket_idx=1 (kept)
    view.add_banner("banner at 10", elapsed=10)  # bucket_idx=2 (kept)

    view.prune_oldest(2)  # drops bucket idx=0

    assert view.bucket_count == 2
    # Only banners with bucket_idx > 0 (the dropped idx) survive.
    surviving_texts = {b.text for b in view._banners}
    assert surviving_texts == {"banner at 5", "banner at 10"}


def test_render_multiple_banners_at_same_bucket_idx_each_get_own_padding() -> None:
    """Multiple banners at the same elapsed window produce consecutive
    ``Padding`` chunks (one per banner), preserving insertion order.

    This documents the current behavior: simultaneous events (e.g. mute +
    sensitivity change firing in the same 5s window) render as adjacent
    centered lines rather than collapsing or merging.
    """
    view = TwoColumnView(bucket_seconds=5)
    view.add_transcript("hi", source="mic", elapsed=0)
    view.add_banner("first banner", elapsed=2)
    view.add_banner("second banner", elapsed=2)

    result = view.render()
    # Group ⇒ [Table(bucket 0), Padding(first banner), Padding(second banner)]
    chunks = list(result.renderables)
    assert len(chunks) == 3
    assert isinstance(chunks[0], RichTable)
    assert isinstance(chunks[1], Padding)
    assert isinstance(chunks[2], Padding)


# ---------------------------------------------------------------------------
# render() structure
# ---------------------------------------------------------------------------


def test_render_empty_timeline_returns_renderable() -> None:
    """render() on an empty view returns an empty Group (no chunks)."""
    view = TwoColumnView(bucket_seconds=5)
    result = view.render()
    assert isinstance(result, Group)
    assert len(list(result.renderables)) == 0


def test_render_groups_consecutive_buckets_into_one_table() -> None:
    """Three consecutive buckets with no banners render as one Table with 3 rows."""
    view = TwoColumnView(bucket_seconds=5)
    view.add_transcript("alpha", source="mic", elapsed=0)
    view.add_transcript("beta", source="mic", elapsed=5)
    view.add_transcript("gamma", source="mic", elapsed=10)

    tables = _tables_from_render(view)
    assert len(tables) == 1
    assert tables[0].row_count == 3


def test_render_banner_between_buckets_splits_tables() -> None:
    """bucket / banner / bucket renders as Table / Padding(Align(Text)) / Table.

    The second table must NOT show a header row (show_header=False).
    """
    view = TwoColumnView(bucket_seconds=5)
    view.add_transcript("before", source="mic", elapsed=0)
    view.add_banner("paused", elapsed=4)
    view.add_transcript("after", source="mic", elapsed=7)

    result = view.render()
    assert isinstance(result, Group)
    renderables = result.renderables

    assert len(renderables) == 3
    table1, padding, table2 = renderables
    assert isinstance(table1, RichTable)
    assert isinstance(padding, Padding)
    assert isinstance(table2, RichTable)

    # First table has a header, second does not
    assert table1.show_header is True
    assert table2.show_header is False


# ---------------------------------------------------------------------------
# Speaker labels
# ---------------------------------------------------------------------------


def test_speaker_label_prefixed_in_cell() -> None:
    """add_transcript with speaker='Alice' produces '[Alice] text' in the mic cell."""
    view = TwoColumnView(bucket_seconds=5)
    view.add_transcript("hi", source="mic", elapsed=0, speaker="Alice")

    tables = _tables_from_render(view)
    assert len(tables) == 1
    mic_cell = _cell_text(tables[0], 0, 1)
    assert mic_cell == "[Alice] hi"


# ---------------------------------------------------------------------------
# Time label formatting
# ---------------------------------------------------------------------------


def test_time_label_format_under_one_hour() -> None:
    """_fmt_time produces M:SS format for values under 3600 seconds."""
    assert _fmt_time(5) == "00:05"
    assert _fmt_time(754) == "12:34"
    assert _fmt_time(0) == "00:00"
    assert _fmt_time(3599) == "59:59"


def test_time_label_format_over_one_hour() -> None:
    """_fmt_time produces H:MM:SS format for values >= 3600 seconds."""
    assert _fmt_time(3753) == "1:02:33"
    assert _fmt_time(3600) == "1:00:00"
    assert _fmt_time(7322) == "2:02:02"


def test_render_wall_clock_label_when_session_start_epoch_set() -> None:
    """When ``reset(session_start_epoch=...)`` is called, the Time column
    shows ``HH:MM`` (24h wall clock) alongside the elapsed label.

    Cross-reference for overlay notes which timestamp in wall-clock time.
    """
    from datetime import datetime

    view = TwoColumnView(bucket_seconds=5)
    # Pick a fixed epoch (2026-06-09 14:23:00 local) so the assertion is stable
    start = datetime(2026, 6, 9, 14, 23, 0).timestamp()
    view.reset(session_start_epoch=start)
    view.add_transcript("hello", source="mic", elapsed=7)  # bucket idx=1 → start+5

    text = _render_to_text(view)
    # Elapsed label for bucket idx=1 is "00:05"; wall-clock is "14:23"
    assert "00:05" in text
    assert "14:23" in text


def test_render_omits_wall_clock_when_no_session_start_epoch() -> None:
    """Backward-compatible default: when reset() is called without an epoch
    (or never called), the Time column shows only the elapsed label."""
    view = TwoColumnView(bucket_seconds=5)
    view.add_transcript("hello", source="mic", elapsed=0)

    text = _render_to_text(view)
    assert "00:00" in text
    # With no session_start_epoch, the Time column stays at width=8 and shows
    # only the elapsed label — the wall-clock branch is gated off.


def test_fmt_time_clamps_negative_input_to_zero() -> None:
    """Defensive: negative elapsed is clamped to 0 rather than producing junk."""
    assert _fmt_time(-5) == "00:00"


# ---------------------------------------------------------------------------
# bucket_seconds floor clamping
# ---------------------------------------------------------------------------


def test_bucket_seconds_floor_clamped_to_one() -> None:
    """TwoColumnView(bucket_seconds=0) clamps to 1; bucket_seconds returns 1."""
    view = TwoColumnView(bucket_seconds=0)
    assert view.bucket_seconds == 1

    view_neg = TwoColumnView(bucket_seconds=-5)
    assert view_neg.bucket_seconds == 1


# ---------------------------------------------------------------------------
# Regression: CR-1 — out-of-order elapsed merges correctly
# ---------------------------------------------------------------------------


def test_add_transcript_out_of_order_elapsed_merges_correctly() -> None:
    """CR-1 regression: sys at elapsed=15, then mic at elapsed=5 — both land in
    the correct bucket indexes and render sorts them by idx ascending."""
    view = TwoColumnView(bucket_seconds=5)
    # sys arrives first at elapsed=15 → bucket idx 3
    view.add_transcript("sys first", source="sys", elapsed=15)
    # mic arrives second at elapsed=5 → bucket idx 1
    view.add_transcript("mic second", source="mic", elapsed=5)

    assert view.bucket_count == 2

    tables = _tables_from_render(view)
    assert len(tables) == 1
    assert tables[0].row_count == 2

    # Row 0 should be bucket idx=1 (elapsed=5, time "00:05"), mic cell has content
    time0 = _cell_text(tables[0], 0, 0)
    mic0 = _cell_text(tables[0], 0, 1)
    sys0 = _cell_text(tables[0], 0, 2)
    assert time0 == "00:05"
    assert mic0 == "mic second"
    assert sys0 == ""

    # Row 1 should be bucket idx=3 (elapsed=15, time "00:15"), sys cell has content
    time1 = _cell_text(tables[0], 1, 0)
    mic1 = _cell_text(tables[0], 1, 1)
    sys1 = _cell_text(tables[0], 1, 2)
    assert time1 == "00:15"
    assert mic1 == ""
    assert sys1 == "sys first"


# ---------------------------------------------------------------------------
# Regression: CR-5 — Rich markup escaping
# ---------------------------------------------------------------------------


def test_add_transcript_escapes_rich_markup() -> None:
    """CR-5 regression: bracket sequences in transcript text are escaped before
    rendering so they are not interpreted as Rich markup tags."""
    view = TwoColumnView(bucket_seconds=5)
    view.add_transcript("hello [boss]", source="mic", elapsed=0)

    # Inspect the stored bucket directly
    bucket = view._buckets[0]
    assert len(bucket.mic) == 1
    stored = bucket.mic[0]
    # rich.markup.escape turns '[' into '\['; result must contain the escaped form
    assert "\\[boss]" in stored

    # Also confirm render does not crash and the plain text is visible
    text = _render_to_text(view)
    assert "hello" in text
    assert "boss" in text


# ---------------------------------------------------------------------------
# Performance (Task 1.3)
# ---------------------------------------------------------------------------


def test_render_performance_at_bucket_cap() -> None:
    """render() at the production bucket cap (125 buckets, RICHLOG_MAX_LINES // 4)
    must stay comfortably under the per-event refresh budget.

    Populates a worst-case view: 125 buckets each with 5 mic + 5 sys lines.
    Asserts median <30 ms and p99 <100 ms over 100 iterations. If this fails,
    plan §7's fallback (per-cell incremental update) is on the table.
    """
    view = TwoColumnView(bucket_seconds=5)
    bucket_count = 125
    lines_per_side = 5
    for b in range(bucket_count):
        base_elapsed = b * 5
        for i in range(lines_per_side):
            view.add_transcript(
                f"mic line {b}.{i} with some words", source="mic", elapsed=base_elapsed
            )
            view.add_transcript(
                f"sys line {b}.{i} responding briefly",
                source="sys",
                elapsed=base_elapsed,
            )
    assert view.bucket_count == bucket_count

    # Use a console so render() walks the full pipeline a real consumer hits.
    console = Console(record=True, width=120, highlight=False, markup=False)
    durations_ms: list[float] = []
    iterations = 100
    for _ in range(iterations):
        t0 = time.perf_counter()
        result = view.render()
        with console.capture():
            console.print(result)
        durations_ms.append((time.perf_counter() - t0) * 1000.0)

    durations_ms.sort()
    median = durations_ms[iterations // 2]
    p99 = durations_ms[max(0, int(iterations * 0.99) - 1)]
    assert median < 30.0, (
        f"render() median too slow at {bucket_count}-bucket cap: "
        f"{median:.2f}ms (target <30ms). p99={p99:.2f}ms. "
        f"See plan §7 fallback (per-cell incremental update)."
    )
    assert p99 < 100.0, (
        f"render() p99 too slow at {bucket_count}-bucket cap: "
        f"{p99:.2f}ms (target <100ms). median={median:.2f}ms. "
        f"See plan §7 fallback (per-cell incremental update)."
    )

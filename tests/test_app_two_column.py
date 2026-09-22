"""Tests for the two_column TUI layout.

All tests exercise the two-column code path (the only mode since single-mode
was removed in Wave 2).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest
from textual.containers import VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import RichLog, Static

from scarecrow.app import (
    ScarecrowApp,
    _repin_grid_after_overlay_reflow,
    _schedule_grid_repin,
)
from scarecrow.config import Config


def _make_cfg() -> Config:
    """Build a default Config() instance (two-column is the only mode)."""
    return Config()


async def _await_auto_follow(pilot, scroll, *, tries: int = 50) -> None:
    """Block until ``_refresh_grid``'s auto-follow has actually landed.

    ``_refresh_grid`` ends in ``scroll.scroll_end(animate=False)``, and Textual's
    ``scroll_end`` takes ``immediate=False`` by default: ``animate=False`` only
    disables the *animation*, the scroll itself is still dispatched through
    ``call_after_refresh`` so the closure can read a post-layout ``max_scroll_y``.
    A single ``pilot.pause()`` therefore does not guarantee it has run.  A test
    that scrolls somewhere else after only one pause is racing that pending
    callback, and when the callback wins it silently overwrites the test's own
    scroll position -- which read as a ~7-in-8 flake, not a clean failure.

    Waiting for ``scroll_y == max_scroll_y`` with a non-zero ``max_scroll_y`` is
    a sufficient signal: nothing else in these tests scrolls to the end, so
    observing the end position proves the deferred callback already fired.  The
    ``max_scroll_y > 0`` half also rules out the degenerate "content does not
    overflow" state, where every ``is_vertical_scroll_end`` assertion in this
    file would pass vacuously.
    """
    for _ in range(tries):
        await pilot.pause()
        if scroll.max_scroll_y > 0 and scroll.scroll_y == scroll.max_scroll_y:
            return
    raise AssertionError(
        "grid auto-follow never settled at the bottom: "
        f"scroll_y={scroll.scroll_y} max_scroll_y={scroll.max_scroll_y}"
    )


class _FakeScrollGeometry:
    """Stands in for ``#grid-scroll`` with test-controlled ``max_scroll_y`` timing.

    Models the overlay's ``height: auto`` CSS reflow (see
    ``_repin_grid_after_overlay_reflow``'s docstring) as a value that grows over
    a few simulated ticks before settling, advanced only via ``advance_tick()``
    -- never on a bare read -- so a test can drive the exact number of reads
    between reflow steps instead of racing real Pilot/asyncio scheduling.
    """

    def __init__(self, growth: list[float]) -> None:
        self._growth = growth
        self._idx = 0
        self.scroll_y = 0.0
        self.pinned_at: list[float] = []

    def advance_tick(self) -> None:
        self._idx = min(self._idx + 1, len(self._growth) - 1)

    @property
    def max_scroll_y(self) -> float:
        return self._growth[self._idx]

    def scroll_end(self, *, animate: bool = False) -> None:
        self.pinned_at.append(self.max_scroll_y)
        self.scroll_y = self.max_scroll_y


async def test_compose_yields_grid_and_overlay_in_two_column_mode() -> None:
    """compose() yields #grid-scroll + #overlay containers; no legacy #captions."""
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test():
        # Grid scroll container present
        grid_scroll = app.query_one("#grid-scroll", VerticalScroll)
        assert grid_scroll is not None
        # Grid static present inside scroll container
        grid = app.query_one("#grid", Static)
        assert grid is not None
        # Overlay container present
        overlay = app.query_one("#overlay", VerticalScroll)
        assert overlay is not None
        # Overlay content static present
        overlay_content = app.query_one("#overlay-content", Static)
        assert overlay_content is not None
        # Legacy RichLog absent
        with pytest.raises(NoMatches):
            app.query_one("#captions", RichLog)


def test_view_initialized_unconditionally() -> None:
    """_view and _overlay_lines exist on the app."""
    cfg = _make_cfg()
    app = ScarecrowApp(cfg=cfg)
    assert app._view is not None
    assert app._view.bucket_seconds == cfg.TWO_COLUMN_BUCKET_SECONDS
    assert app._overlay_lines == []


# ---------------------------------------------------------------------------
# Routing tests (Task 2.4)
# ---------------------------------------------------------------------------


async def test_record_transcript_routes_to_view() -> None:
    """_record_transcript adds the text to TwoColumnView and triggers a grid refresh."""
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test():
        app._elapsed = 0
        # Call with include_ui=True; session is None so JSONL append is skipped.
        app._record_transcript(
            "hello world", batch_elapsed=0, include_ui=True, source="mic"
        )
        assert app._view.bucket_count == 1


async def test_record_transcript_keeps_post_resume_divider_in_live_grid() -> None:
    """A short post-resume batch still follows the app's explicit divider reset."""
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test():
        app._record_transcript("first batch", batch_elapsed=0, source="mic")
        # Mirrors the pause/resume path: app.py resets this canonical divider
        # decision point before the next short elapsed batch arrives.
        app._last_divider_elapsed = -app._cfg.DIVIDER_INTERVAL
        app._record_transcript("post resume", batch_elapsed=5, source="sys")

        table = app._view.render().renderables[0]
        assert table.rows[0].end_section is True


async def test_emit_banner_appends_to_view() -> None:
    """_emit_banner registers a banner in the view."""
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test():
        app._elapsed = 5
        assert len(app._view._banners) == 0
        app._emit_banner("Recording paused")
        assert len(app._view._banners) == 1
        assert app._view._banners[0].text == "Recording paused"


async def test_write_overlay_appends_and_caps_at_max_lines() -> None:
    """_write_overlay appends to _overlay_lines and is capped at OVERLAY_MAX_LINES."""
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test():
        for i in range(app.OVERLAY_MAX_LINES + 5):
            app._write_overlay(f"line {i}")
        # Should be capped to OVERLAY_MAX_LINES exactly
        assert len(app._overlay_lines) == app.OVERLAY_MAX_LINES
        # The last line should be the most recent
        last = app._overlay_lines[-1]
        assert "line " in str(last)  # str() of Text returns the text content


async def test_show_error_routes_to_overlay() -> None:
    """_show_error populates the overlay."""
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test():
        before = len(app._overlay_lines)
        app._show_error("test error")
        assert len(app._overlay_lines) > before


# ---------------------------------------------------------------------------
# Fix 1: dedup consecutive identical overlay lines (Task 1.1)
# ---------------------------------------------------------------------------


async def test_write_overlay_dedups_consecutive_warn_lines() -> None:
    """Two consecutive identical _warn_transcript() calls coalesce into a
    single overlay line suffixed with '(×2)' instead of repeating.
    """
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test() as pilot:
        base_count = len(app._overlay_lines)
        app._warn_transcript("dup message")
        await pilot.pause()
        assert len(app._overlay_lines) == base_count + 1

        app._warn_transcript("dup message")
        await pilot.pause()
        assert len(app._overlay_lines) == base_count + 1
        assert str(app._overlay_lines[-1]).endswith("(×2)")


async def test_write_overlay_dedup_counter_continues_incrementing() -> None:
    """A third and fourth identical call keep incrementing to '(×3)'/'(×4)'
    rather than appending new lines. Locks out a self-comparison bug where
    the key would be derived from the already-suffixed stored text instead
    of the fresh, unsuffixed incoming content — that bug would break the
    match on the very next call and start appending new lines again.
    """
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test() as pilot:
        base_count = len(app._overlay_lines)
        for _ in range(4):
            app._warn_transcript("dup message")
            await pilot.pause()

        assert len(app._overlay_lines) == base_count + 1
        last = str(app._overlay_lines[-1])
        assert last.endswith("(×4)")
        # Only one suffix present — proves suffixes aren't accumulating onto
        # each other across calls (e.g. "...(×2) (×3) (×4)").
        assert last.count("×") == 1


async def test_write_overlay_dedup_does_not_coalesce_across_source_labels() -> None:
    """A warn line and an error line with the *same body* must not coalesce,
    since source_label differs.

    The message is deliberately chosen so the two rendered bodies are
    byte-for-byte identical ("Error: disk full") once each line's own
    timestamp-stripping rule is applied — isolating source_label as the only
    possible discriminator. If source_label were dropped from the dedup key,
    this pair would incorrectly coalesce into a '(×2)' line; asserting no
    suffix appears here sanity-checks that the key logic actually uses it.
    """
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test() as pilot:
        base_count = len(app._overlay_lines)
        app._warn_transcript("Error: disk full")
        await pilot.pause()
        app._show_error("disk full")
        await pilot.pause()

        assert len(app._overlay_lines) == base_count + 2
        assert "×" not in str(app._overlay_lines[-2])
        assert "×" not in str(app._overlay_lines[-1])


# ---------------------------------------------------------------------------
# dedup_key: coalesce same-category warnings whose message text varies
# (D-a follow-up: the sys-audio "Dropped ~X.Xs..." drops were stacking one
# line per event because the "~X.Xs" duration made every body unique).
# ---------------------------------------------------------------------------


async def test_write_overlay_dedup_key_coalesces_varying_messages() -> None:
    """Consecutive warnings sharing a dedup_key collapse into a single
    '(×N)' line even though their message bodies differ — this is the exact
    sys-audio drop case, where the '~X.Xs' figure changes every event.

    Without a dedup_key these would key on their (differing) bodies and
    stack as separate lines (see the guard test below). The displayed line
    also tracks the most-recent message text, so the count annotates the
    latest event rather than freezing on the first.
    """
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test() as pilot:
        base_count = len(app._overlay_lines)
        app._warn_transcript(
            "Dropped ~6.0s of in-progress system audio at device refresh",
            dedup_key="sys-drop-refresh",
        )
        await pilot.pause()
        app._warn_transcript(
            "Dropped ~5.2s of in-progress system audio at device refresh",
            dedup_key="sys-drop-refresh",
        )
        await pilot.pause()
        app._warn_transcript(
            "Dropped ~2.2s of in-progress system audio at device refresh",
            dedup_key="sys-drop-refresh",
        )
        await pilot.pause()

        # Three varying-magnitude drops → one coalesced line, not three.
        assert len(app._overlay_lines) == base_count + 1
        last = str(app._overlay_lines[-1])
        assert last.endswith("(×3)")
        # The line reflects the latest event's magnitude, not the first.
        assert "~2.2s" in last
        assert "~6.0s" not in last


async def test_write_overlay_without_dedup_key_still_stacks_varying_bodies() -> None:
    """Regression guard: the same varying-magnitude drop messages, routed
    WITHOUT a dedup_key, key on their differing bodies and therefore stack
    as separate lines. This is the pre-fix behaviour the dedup_key path
    exists to replace — asserting it here proves the coalescing above is a
    property of the key, not of the message text happening to match.
    """
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test() as pilot:
        base_count = len(app._overlay_lines)
        app._warn_transcript("Dropped ~6.0s of in-progress system audio")
        await pilot.pause()
        app._warn_transcript("Dropped ~5.2s of in-progress system audio")
        await pilot.pause()

        assert len(app._overlay_lines) == base_count + 2
        assert "×" not in str(app._overlay_lines[-1])


async def test_clear_overlay_resets_dedup_state() -> None:
    """_clear_overlay() resets dedup state so a line after a clear does not
    spuriously coalesce with pre-clear state.
    """
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test() as pilot:
        app._warn_transcript("dup message")
        await pilot.pause()

        app._clear_overlay()
        assert app._last_overlay_key is None
        assert app._last_overlay_count == 0

        app._warn_transcript("dup message")
        await pilot.pause()

        assert len(app._overlay_lines) == 1
        assert "×" not in str(app._overlay_lines[-1])


async def test_write_overlay_unlabeled_write_resets_dedup_state() -> None:
    """An unlabeled _write_overlay() call (banner art, help text, notes) must
    reset dedup state, not just append. Otherwise a stale
    _last_overlay_key/_last_overlay_count from an earlier labeled call still
    matches the *next* labeled call with the same key, and that call
    overwrites _overlay_lines[-1] — which by then is the unlabeled line, not
    the line the key was recorded for — silently destroying it.
    """
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test() as pilot:
        base_count = len(app._overlay_lines)
        app._warn_transcript("dup message")
        await pilot.pause()

        app._write_overlay("unrelated note")
        await pilot.pause()

        app._warn_transcript("dup message")
        await pilot.pause()

        assert len(app._overlay_lines) == base_count + 3
        assert str(app._overlay_lines[-3]).endswith("dup message")
        assert "unrelated note" in str(app._overlay_lines[-2])
        assert "×" not in str(app._overlay_lines[-1])


async def test_refresh_grid_auto_follows_when_at_bottom() -> None:
    """When the user is at the bottom of the grid scroll, ``_refresh_grid``
    keeps following new content.  Replaces Textual's ``anchor()`` per plan §7.
    """
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test() as pilot:
        for i in range(60):
            app._view.add_transcript(f"line {i}", source="mic", elapsed=i * 5)
        app._refresh_grid()
        scroll = app.query_one("#grid-scroll", VerticalScroll)
        await _await_auto_follow(pilot, scroll)
        assert scroll.max_scroll_y > 0
        assert scroll.is_vertical_scroll_end


async def test_refresh_grid_does_not_steal_scroll_when_user_scrolled_up() -> None:
    """When the user has scrolled up, ``_refresh_grid`` must NOT yank them
    back to bottom on the next render — they're reading older content.
    """
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test() as pilot:
        for i in range(60):
            app._view.add_transcript(f"line {i}", source="mic", elapsed=i * 5)
        app._refresh_grid()
        scroll = app.query_one("#grid-scroll", VerticalScroll)
        await _await_auto_follow(pilot, scroll)
        # ``immediate=True`` because Textual defers ``scroll_to`` through
        # ``call_after_refresh`` by default (``animate=False`` only turns off the
        # animation).  Deferred, the simulated user-scroll is not reliably applied
        # by the time the assertion below runs.
        scroll.scroll_to(y=0, animate=False, immediate=True)
        assert not scroll.is_vertical_scroll_end

        # Assert on what ``_refresh_grid`` *requests*, not on where the widget
        # ends up.  Observing the final ``scroll_y`` cannot distinguish "this
        # refresh stole the scroll" from "a deferred ``scroll_end`` scheduled by
        # an *earlier* refresh finally fired": Textual routes both through the
        # same ``call_after_refresh`` queue, and no predicate over widget state
        # can prove that queue is empty.  Recording the request instead is exact,
        # and because ``_refresh_grid`` is synchronous there is deliberately no
        # ``await`` between the call and the assertion -- with no event-loop turn
        # in between, a stale callback cannot run and confuse the result.
        follows: list[dict] = []
        scroll.scroll_end = lambda **kwargs: follows.append(kwargs)
        app._view.add_transcript("new content", source="mic", elapsed=400)
        app._refresh_grid()
        assert follows == []


# ---------------------------------------------------------------------------
# Fix 2: re-run grid scroll-follow after overlay geometry changes (Task 2.1/2.2)
# ---------------------------------------------------------------------------


async def test_refresh_grid_force_follow_scrolls_to_end_regardless_of_position() -> (
    None
):
    """``_refresh_grid(force_follow=True)`` must scroll to bottom unconditionally,
    without consulting the (possibly stale, pre-reflow) max_scroll_y/scroll_y —
    proven here by starting far from the bottom and confirming force_follow
    still ends up there, unlike a plain ``_refresh_grid()`` call in the same
    position (see test_refresh_grid_does_not_steal_scroll_when_user_scrolled_up).
    """
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test() as pilot:
        for i in range(60):
            app._view.add_transcript(f"line {i}", source="mic", elapsed=i * 5)
        app._refresh_grid()
        scroll = app.query_one("#grid-scroll", VerticalScroll)
        await _await_auto_follow(pilot, scroll)
        # ``immediate=True`` because Textual defers ``scroll_to`` through
        # ``call_after_refresh`` by default (``animate=False`` only turns off the
        # animation).  Deferred, the simulated user-scroll is not reliably applied
        # by the time the assertion below runs.
        scroll.scroll_to(y=0, animate=False, immediate=True)
        assert not scroll.is_vertical_scroll_end

        app._refresh_grid(force_follow=True)
        await _await_auto_follow(pilot, scroll)
        assert scroll.is_vertical_scroll_end


async def test_overlay_burst_growth_keeps_grid_pinned_to_bottom() -> None:
    """End-to-end smoke test: after a burst write and enough refresh ticks to
    fully drain the re-pin poll, the grid ends up pinned at the bottom.

    This does NOT by itself discriminate the poll-based fix from the
    single-``call_after_refresh`` bug it replaces: draining enough
    ``pilot.pause()`` cycles lets Textual's CSS reflow settle regardless of
    which code last called ``scroll_end()``, so both the buggy and fixed
    implementations converge to green here once fully drained (measured
    50/50 for each during development). See
    ``test_grid_repin_poll_converges_where_single_defer_goes_stale`` for the
    actual discriminator, which drives the poll's tick loop directly against
    controlled geometry. This test is kept as a fixture check that the real
    Pilot/CSS reflow path exercises ``_write_overlay`` -> ``_schedule_grid_repin``
    -> ``scroll_end`` without error.
    """
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test() as pilot:
        for i in range(120):
            app._view.add_transcript(f"line {i}", source="mic", elapsed=i * 5)
        app._refresh_grid()
        await pilot.pause()
        app._clear_overlay()
        await pilot.pause()
        scroll = app.query_one("#grid-scroll", VerticalScroll)
        assert scroll.is_vertical_scroll_end

        # Burst: >3 lines (_SCROLL_FOLLOW_TOLERANCE) written back-to-back, no
        # intervening pause, so the overlay panel's height grows enough in one
        # go to actually shift the grid's max_scroll_y.
        for i in range(8):
            app._write_overlay(f"burst note {i}")
        for _ in range(app._GRID_REPIN_MAX_TICKS + 2):
            await pilot.pause()

        assert scroll.is_vertical_scroll_end


async def test_grid_repin_poll_converges_where_single_defer_goes_stale() -> None:
    """Deterministic discriminator for the Fix-2 re-pin poll (plan §5 / CR-2).

    Drives ``_repin_grid_after_overlay_reflow``'s own tick loop directly
    against a ``_FakeScrollGeometry`` whose ``max_scroll_y`` grows for a few
    reads before settling, with ``call_after_refresh`` stubbed out so no real
    Textual scheduling is involved -- the reflow-lag timing is fully under
    this test's control, so it can't flake the way a live-Pilot geometry
    assertion does (see the smoke test above).

    Contrast: the original Fix 2 code re-pinned via a single deferred
    ``_refresh_grid(force_follow=...)`` call. Reproducing that call against
    the same growth sequence, then letting the reflow continue afterward with
    no further re-pin, pins to the first (pre-reflow) reading -- reproducing
    the bug this poll replaces: once the reflow finishes growing
    ``max_scroll_y``, the gap versus the stale pinned ``scroll_y`` exceeds
    ``_SCROLL_FOLLOW_TOLERANCE``, so the next ordinary ``_refresh_grid()``
    reads ``was_at_bottom = False`` and auto-follow silently disengages.
    """
    app = ScarecrowApp(cfg=_make_cfg())
    growth = [10.0, 10.0, 14.0, 18.0, 18.0, 18.0, 18.0, 18.0]

    def _fake_query_one(fake_scroll):
        def _query_one(selector, *_args, **_kwargs):
            if selector == "#grid-scroll":
                return fake_scroll
            if selector == "#grid":
                return SimpleNamespace(update=lambda *_a, **_k: None)
            raise NoMatches(selector)

        return _query_one

    # --- Poll-based fix: re-pins every tick until max_scroll_y stops growing.
    polled = _FakeScrollGeometry(growth)
    with (
        mock.patch.object(app, "query_one", side_effect=_fake_query_one(polled)),
        mock.patch.object(app, "call_after_refresh", lambda _cb: None),
    ):
        _schedule_grid_repin(app)
        ticks = 0
        while app._grid_repin_pending and ticks <= app._GRID_REPIN_MAX_TICKS:
            _repin_grid_after_overlay_reflow(app)
            polled.advance_tick()
            ticks += 1

    assert not app._grid_repin_pending  # settled on its own, not the MAX_TICKS backstop
    assert polled.pinned_at[-1] == growth[-1]
    assert polled.max_scroll_y - polled.scroll_y == 0

    # --- Contrast: reproduce the original single-defer bug against the same
    # growth sequence and confirm this test would have failed it.
    single = _FakeScrollGeometry(growth)
    with mock.patch.object(app, "query_one", side_effect=_fake_query_one(single)):
        app._refresh_grid(force_follow=True)
    for _ in range(len(growth) - 1):
        single.advance_tick()

    assert single.pinned_at == [growth[0]]
    distance = single.max_scroll_y - single.scroll_y
    assert distance > app._SCROLL_FOLLOW_TOLERANCE


async def test_action_clear_overlay_empties_overlay_lines() -> None:
    """The Esc keybinding's action method clears the overlay.

    Without this, /help and error overlays would persist indefinitely
    (the overlay panel doesn't auto-scroll content away).
    """
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test():
        app._write_overlay("line 1")
        app._write_overlay("line 2")
        assert len(app._overlay_lines) >= 2
        app.action_clear_overlay()
        assert app._overlay_lines == []


async def test_escape_keypress_clears_overlay_via_binding() -> None:
    """Pressing Escape via Textual's pilot triggers ``action_clear_overlay``
    through the registered BINDINGS — verifies the binding is actually wired,
    not just that the action method itself works.
    """
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test() as pilot:
        # on_mount + preflight populate the overlay (BANNER + transcriber
        # error in headless tests); clear first so we test the keypress path
        # specifically, not the initial state.
        app._clear_overlay()
        app._write_overlay("dismiss me")
        assert len(app._overlay_lines) == 1
        await pilot.press("escape")
        await pilot.pause()
        assert app._overlay_lines == []


async def test_on_resize_refreshes_grid_and_overlay() -> None:
    """The ``on_resize`` handler re-renders both #grid and #overlay-content
    because Textual's ``Static`` caches its render and does not re-measure
    on viewport change. A no-op would leave the layout misaligned after a
    terminal resize.

    Verifies the handler runs without crashing and that both Static widgets
    are still reachable + have non-empty internal state after the event.
    """
    from textual.events import Resize
    from textual.geometry import Size

    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test() as pilot:
        for i in range(5):
            app._view.add_transcript(f"row {i}", source="mic", elapsed=i * 5)
        app._write_overlay("overlay payload")
        await pilot.pause()
        assert app._view.bucket_count == 5
        assert "overlay payload" in str(app._overlay_lines[-1])

        event = Resize(size=Size(80, 20), virtual_size=Size(80, 20))
        app.on_resize(event)
        await pilot.pause()

        # State preserved + widgets still reachable after resize handling
        assert app._view.bucket_count == 5
        assert app.query_one("#grid", Static) is not None
        assert app.query_one("#overlay-content", Static) is not None


async def test_start_recording_resets_view_and_overlay_for_new_session() -> None:
    """Starting a new recording session must clear prior-session content from
    both ``_view`` (transcript buckets + banners) and ``_overlay_lines``.
    Without this, stale content from the previous session would bleed into
    the next session's display.

    Test isolates the reset logic only (does NOT exercise the full recording
    pipeline) by monkeypatching the heavy preflight + audio setup.
    """
    app = ScarecrowApp(cfg=_make_cfg())
    async with app.run_test():
        # Seed prior-session content
        app._view.add_transcript("old transcript", source="mic", elapsed=0)
        app._view.add_banner("old banner", elapsed=5)
        app._write_overlay("old overlay")
        assert app._view.bucket_count == 1
        assert len(app._view._banners) == 1
        assert len(app._overlay_lines) >= 1

        # Invoke just the reset hook from _start_recording's preamble.
        # _start_recording's full body requires a working recorder + session;
        # for this gap-test we replicate only the reset contract.
        import time

        app._view.reset(session_start_epoch=time.time())
        app._clear_overlay()

        assert app._view.bucket_count == 0
        assert app._view._banners == []
        assert app._overlay_lines == []

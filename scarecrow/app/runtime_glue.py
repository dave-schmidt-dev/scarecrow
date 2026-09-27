"""
Module-level RuntimeCoordinator event-sink/UI-dispatch adapters and the grid-repin-
after-overlay-reflow retry loop.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

from textual.containers import VerticalScroll
from textual.css.query import NoMatches

from scarecrow.native_runtime import (
    RuntimeEvent,
)

from . import state


def _runtime_event_sink(event: RuntimeEvent) -> None:
    """Log shared-owner warnings without touching Textual off-loop."""
    if event.name.value in {"warning", "error"}:
        state.log.warning("runtime %s: %s", event.name.value, event.payload)


def _runtime_ui_dispatch(app, callback: Callable[[], object]) -> object:
    """Run a lifecycle-admitted TUI effect on Textual's event loop."""
    loop = getattr(app, "_loop", None)
    owner_thread = getattr(app, "_thread_id", None)
    if loop is None or owner_thread == threading.get_ident():
        return callback()
    return app.call_from_thread(callback)


def _schedule_grid_repin(app) -> None:
    """Re-pin the transcript grid after overlay layout settles."""
    if app._grid_repin_pending:
        return
    app._grid_repin_pending = True
    app._grid_repin_ticks = 0
    app._grid_repin_last_max = -1.0
    app.call_after_refresh(lambda: _repin_grid_after_overlay_reflow(app))


def _repin_grid_after_overlay_reflow(app) -> None:
    app._grid_repin_ticks += 1
    try:
        scroll = app.query_one("#grid-scroll", VerticalScroll)
    except NoMatches:
        app._grid_repin_pending = False
        return
    current_max = scroll.max_scroll_y
    app._refresh_grid(force_follow=True)
    settled = (
        app._grid_repin_ticks >= app._GRID_REPIN_MIN_TICKS
        and current_max <= app._grid_repin_last_max
    )
    if settled or app._grid_repin_ticks >= app._GRID_REPIN_MAX_TICKS:
        app._grid_repin_pending = False
        return
    app._grid_repin_last_max = current_max
    app.call_after_refresh(lambda: _repin_grid_after_overlay_reflow(app))

"""Visual regression snapshots for the Scarecrow TUI.

Captures full-screen SVG snapshots of the App in the two-column layout
with realistic content injected. Snapshots are stored under
``tests/__snapshots__/`` and diffed on every test run — any visual change
(grid columns, overlay sizing, banner placement, footer keybindings, CSS
colors) fails the test until the baseline is regenerated with
``--snapshot-update``.

This is the "I can see the TUI" path: rather than asking a human to launch
and eyeball, the snapshot file is the artifact under review. Open the
generated HTML report (``snapshot_report.html`` after a failure) to see
the before/after side-by-side.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from scarecrow.app import ScarecrowApp
from scarecrow.config import Config


@pytest.fixture(autouse=True)
def _stable_terminal_colors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep Textual SVG snapshots independent of the caller's terminal env."""
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("TERM", "xterm-256color")


@pytest.fixture(autouse=True)
def _deterministic_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the startup preflight to a machine-independent result.

    ``ScarecrowApp._preflight_check`` sets the header status from whichever
    startup check fails first: "No audio input devices found." vs. "Batch
    transcriber not initialized." In a headless snapshot run that outcome
    depends on whether the *host* happens to expose an audio input device — so
    the same code rendered a different header on a laptop with a mic than on a
    device-less CI box, and the snapshot drifted between machines (Task 23).

    Force ``sounddevice.query_devices`` to report an output-only device so
    preflight always resolves to "No audio input devices found." and returns
    before ``_start_recording``. The header status is then deterministic and
    the capture stays focused on the two-column layout it exists to verify.
    """
    import sounddevice

    monkeypatch.setattr(
        sounddevice,
        "query_devices",
        lambda *args, **kwargs: [
            {"name": "Mock Output", "max_input_channels": 0, "max_output_channels": 2}
        ],
    )


def _make_cfg() -> Config:
    return Config()


def _seed_two_column_view(app: ScarecrowApp) -> None:
    """Inject realistic content so the snapshot has something to render."""
    start = datetime(2026, 6, 9, 11, 17, 0).timestamp()
    app._view.reset(session_start_epoch=start)
    app._view.add_transcript(
        "Yeah so the echo filter is too aggressive on common words",
        source="mic",
        elapsed=0,
    )
    app._view.add_transcript("welcome back to the podcast", source="sys", elapsed=0)
    app._view.add_transcript(
        "right when the podcast plays I lose mic content",
        source="mic",
        elapsed=5,
    )
    app._view.add_transcript(
        "today we're talking about parakeet's VAD chunking",
        source="sys",
        elapsed=5,
    )
    app._view.add_banner("Recording paused", elapsed=8)
    app._view.add_transcript("ok back now after the pause", source="mic", elapsed=12)
    app._view.add_transcript("and continuing the segment", source="sys", elapsed=15)


def test_two_column_grid_with_transcripts_and_banner(
    snap_compare,
) -> None:
    """Two-column layout: mic + sys columns, time labels with elapsed +
    wall-clock, banner between buckets."""

    async def setup(pilot) -> None:
        app = pilot.app
        _seed_two_column_view(app)
        app._refresh_grid()
        await pilot.pause()

    assert snap_compare(
        ScarecrowApp(cfg=_make_cfg()),
        terminal_size=(120, 40),
        run_before=setup,
    )


def test_two_column_overlay_with_help_text(
    snap_compare,
) -> None:
    """Two-column layout with /help shown in the overlay panel."""

    async def setup(pilot) -> None:
        app = pilot.app
        _seed_two_column_view(app)
        app._refresh_grid()
        app._show_help()
        await pilot.pause()

    assert snap_compare(
        ScarecrowApp(cfg=_make_cfg()),
        terminal_size=(120, 40),
        run_before=setup,
    )

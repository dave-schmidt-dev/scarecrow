"""
Task B.1/B.2 structured watchdog logging for _recover_aec_if_dead: restart-call schema,
from/to transition flips, and monotonic timestamps.
"""

from __future__ import annotations

import logging
import time
from unittest.mock import patch

from scarecrow import (
    capture_aec,
)
from scarecrow.app import ScarecrowApp
from tests._app_aec_routing_support import _mock_aec, _prime_dead_aec_app
from tests.helpers import (
    _app,
    _install_sync_teardown,
)

# ---------------------------------------------------------------------------
# _recover_aec_if_dead — Task B.1/B.2 structured transition/restart-call
# logging (2026-07-23 BT-switch diagnostics). Schema: every new line reads
# "watchdog tag=aec event=<alive_flip|restart_call> ... t=<float>",
# where ``t`` is ``time.monotonic()`` formatted to ms precision (``%.3f``)
# and ``alive_flip`` lines additionally carry ``from=<bool|None> to=<bool>``
# (``from`` is None only on an instance's first-observation edge). See
# the AEC watchdog tests below, which keep the transition schema sortable.
# ---------------------------------------------------------------------------


def _watchdog_field(message: str, field: str) -> str:
    """Extract ``field``'s value from a space-delimited ``key=value`` log line."""
    for token in message.split():
        if token.startswith(f"{field}="):
            return token[len(field) + 1 :]
    raise AssertionError(f"field {field!r} not found in {message!r}")


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_restart_call_log_schema(
    mock_aec_cls, caplog
) -> None:
    """Task B.2: the restart-call log line fires the instant restart_stream()
    is called and carries the documented schema (tag=aec,
    event=restart_call, a parseable monotonic timestamp)."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        _install_sync_teardown(app)

        before = time.monotonic()
        with caplog.at_level(logging.DEBUG, logger="scarecrow.capture_aec"):
            capture_aec.recover_aec_if_dead(app)
        after = time.monotonic()

        dead_aec.restart_stream.assert_called_once()
        restart_lines = [
            r.getMessage()
            for r in caplog.records
            if "event=restart_call" in r.getMessage()
        ]
        assert len(restart_lines) == 1, restart_lines
        msg = restart_lines[0]
        assert _watchdog_field(msg, "tag") == "aec"
        t = float(_watchdog_field(msg, "t"))
        # %.3f rounds to the nearest ms, so the parsed value can land a hair
        # below an unrounded `before` sampled just before the call -- widen
        # by 1ms to absorb that rounding, not a real ordering violation.
        assert before - 0.001 <= t <= after + 0.001


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_first_observation_alive_logs_a_from_none_flip(
    mock_aec_cls, caplog
) -> None:
    """2026-08-14 survivorship fix. ``_aec_last_alive_state`` starts at None, so
    an AEC already alive+callback at its FIRST watchdog tick used to set the
    state to True having logged nothing — leaving the log unable to distinguish
    the fastest possible start from one that never came alive at all. Any
    warm-up distribution built from these lines then described only the starts
    that were seen dead first, i.e. the slow tail.

    The flip must fire exactly once: it is a first-observation edge, not a
    per-tick heartbeat.
    """
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        _prime_dead_aec_app(app)
        _install_sync_teardown(app)
        # Alive from the very first observation — no prior recorded state.
        app._runtime_capture.update_resources(
            aec=_mock_aec(is_alive=True, has_received_callback=True)
        )
        assert app._aec_policy.last_alive_state is None

        with caplog.at_level(logging.DEBUG, logger="scarecrow.capture_aec"):
            capture_aec.recover_aec_if_dead(app)

            flip_lines = [
                r.getMessage()
                for r in caplog.records
                if "event=alive_flip" in r.getMessage()
            ]
            assert len(flip_lines) == 1, flip_lines
            assert _watchdog_field(flip_lines[0], "from") == "None"
            assert _watchdog_field(flip_lines[0], "to") == "True"

            for _ in range(3):
                capture_aec.recover_aec_if_dead(app)
            still_one = [
                r.getMessage()
                for r in caplog.records
                if "event=alive_flip" in r.getMessage()
            ]
            assert len(still_one) == 1, still_one


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_alive_flip_log_transition_only(
    mock_aec_cls, caplog
) -> None:
    """Task B.2: the alive_flip line fires exactly once per True<->False
    transition of the "proven alive" reading, never on repeated
    steady-state ticks where nothing changes."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)  # is_alive=False to start
        _install_sync_teardown(app)

        with caplog.at_level(logging.DEBUG, logger="scarecrow.capture_aec"):
            # The shared policy makes every first observation diagnostic,
            # including an already-dead capture, so hardware logs distinguish
            # it from a watchdog that never ran at all.
            capture_aec.recover_aec_if_dead(app)
            flip_lines = [
                r.getMessage()
                for r in caplog.records
                if "event=alive_flip" in r.getMessage()
            ]
            assert len(flip_lines) == 1, flip_lines
            assert _watchdog_field(flip_lines[0], "from") == "None"
            assert _watchdog_field(flip_lines[0], "to") == "False"

            # Revives: False->True is the second real edge.
            dead_aec.is_alive = True
            capture_aec.recover_aec_if_dead(app)
            flip_lines = [
                r.getMessage()
                for r in caplog.records
                if "event=alive_flip" in r.getMessage()
            ]
            assert len(flip_lines) == 2, flip_lines
            assert _watchdog_field(flip_lines[-1], "from") == "False"
            assert _watchdog_field(flip_lines[-1], "to") == "True"

            # Repeated steady-state ticks, still alive, no state change:
            # must NOT add any more alive_flip or restart_call lines.
            for _ in range(4):
                capture_aec.recover_aec_if_dead(app)

            flip_lines_after = [
                r.getMessage()
                for r in caplog.records
                if "event=alive_flip" in r.getMessage()
            ]
            restart_lines_after = [
                r.getMessage()
                for r in caplog.records
                if "event=restart_call" in r.getMessage()
            ]
            assert len(flip_lines_after) == 2  # unchanged from above
            assert len(restart_lines_after) == 1  # only the very first attempt


@patch("scarecrow.capture_factories.fresh_aec_factory")
async def test_recover_aec_if_dead_watchdog_log_timestamps_monotonic(
    mock_aec_cls, caplog
) -> None:
    """Task B.2: timestamps on a sequence of watchdog events are
    monotonically non-decreasing, so a human reading debug.log can order
    them on one timeline."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        dead_aec = _prime_dead_aec_app(app)
        _install_sync_teardown(app)

        with caplog.at_level(logging.DEBUG, logger="scarecrow.capture_aec"):
            capture_aec.recover_aec_if_dead(app)  # event: restart_call
            dead_aec.is_alive = True
            capture_aec.recover_aec_if_dead(app)  # event: alive_flip False->True
            dead_aec.is_alive = False
            app._aec_policy.last_recovery_time = 0.0
            app._aec_started_at = time.monotonic() - 20.0
            capture_aec.recover_aec_if_dead(app)  # alive_flip True->False, restart_call

        watchdog_lines = [
            r.getMessage()
            for r in caplog.records
            if r.getMessage().startswith("watchdog tag=aec")
        ]
        assert len(watchdog_lines) >= 3, watchdog_lines
        timestamps = [float(_watchdog_field(m, "t")) for m in watchdog_lines]
        assert timestamps == sorted(timestamps)

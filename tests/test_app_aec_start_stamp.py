"""``_aec_started_at`` instrumentation: every warm-up-clock reset is logged.

``_aec_started_at`` anchors every AEC warm-up grace check
(``_recover_aec_if_dead``: ``now - self._aec_started_at < threshold``), but
it was previously assigned at five sites and logged at none — so
``debug.log`` recorded when a capture first PROVED alive
(``event=alive_flip from=False to=True``, and since 2026-08-14 also
``from=None to=True`` for a capture already alive at its first watchdog
tick — see ``test_app_aec_routing.py``) with nothing to subtract it from.
AEC warm-up duration was not measurable from a log; it could only be
approximated from the session banner, and only for a cold start. That gap
is what blocked the ``TASKS.md`` cold-start-grace measurement, which needs
real warm-up times across several starts before any grace value can be
chosen.

Two guards here, deliberately different in kind:

- A **static AST scan** (mirroring ``test_app_rotation_guard.py``'s
  convention) asserting the clock is assigned ONLY in ``__init__`` and
  ``_stamp_aec_started``. This is what stops a sixth start path being added
  later that silently skips the log line and re-opens the measurement gap.
- **Behavioral tests** that the helper emits the Task B.1 watchdog schema
  and that ``at=`` is honored, so the emitted timeline is actually parseable
  and the tier-1 path keeps stamping its own tick's clock.
"""

from __future__ import annotations

import ast
import logging
import re
from pathlib import Path

from scarecrow import capture_aec
from scarecrow.app import ScarecrowApp
from tests.helpers import _app

APP_PY = Path(__file__).resolve().parent.parent / "scarecrow" / "app.py"
CAPTURE_AEC_PY = APP_PY.with_name("capture_aec.py")

# The recovery reasons that reset the warm-up clock. Cross-checked against the
# source below so adding a start path without naming it here fails loudly
# rather than emitting an un-analyzable reason string.
EXPECTED_REASONS = {"recovery", "tier1_restart"}

# Methods allowed to assign _aec_started_at directly. __init__ sets the
# 0.0 default (no capture exists yet, so there is nothing to log).
ALLOWED_ASSIGNERS = {"__init__", "_stamp_aec_started"}


def _load_scarecrow_app_class(tree: ast.Module) -> ast.ClassDef:
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "ScarecrowApp":
            return node
    raise AssertionError("ScarecrowApp class not found in scarecrow/app.py")


def _methods_assigning_started_at(class_node: ast.ClassDef) -> set[str]:
    """Return every method name containing a ``self._aec_started_at = ...``.

    Walks each method body (so nested closures like the off-loop ``_done``
    callbacks in ``_switch_input_device``/``_sync_audio_devices_if_stale``
    are attributed to their enclosing method, which is what the guard is
    about — those closures are exactly where two of the five sites live).
    """
    found: set[str] = set()
    for item in class_node.body:
        if not isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for node in ast.walk(item):
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if (
                    isinstance(target, ast.Attribute)
                    and target.attr == "_aec_started_at"
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"
                ):
                    found.add(item.name)
    return found


def test_aec_started_at_assigned_only_via_stamp_helper() -> None:
    """Static guard: no start path may reset the clock without logging it.

    Fails if a new AEC start/restart site assigns ``_aec_started_at``
    directly instead of calling ``_stamp_aec_started(...)`` — which would
    leave that path's warm-up invisible in ``debug.log`` and silently
    re-open the measurement gap this instrumentation exists to close.
    """
    tree = ast.parse(APP_PY.read_text(encoding="utf-8"), filename=str(APP_PY))
    class_node = _load_scarecrow_app_class(tree)
    assigners = _methods_assigning_started_at(class_node)

    unexpected = sorted(assigners - ALLOWED_ASSIGNERS)
    assert not unexpected, (
        f"Method(s) {unexpected} assign self._aec_started_at directly. Call "
        "self._stamp_aec_started(<reason>) instead so the reset lands in "
        "debug.log as `watchdog tag=aec event=start` — otherwise that path's "
        "warm-up duration is not measurable from a log, which is the exact "
        "gap this helper was added to close."
    )


def test_stamp_reason_strings_match_expected_set() -> None:
    """Guards against scope drift in this test itself.

    If a start path is added, removed, or renamed, this fails first with a
    clear diff rather than the analysis-side reason set quietly going stale.
    """
    source = CAPTURE_AEC_PY.read_text(encoding="utf-8")
    found = set(re.findall(r'_stamp_aec_started\(\s*"([a-z0-9_]+)"', source))

    assert found == EXPECTED_REASONS, (
        f"AEC start-reason set drifted. Found: {sorted(found)}; "
        f"expected: {sorted(EXPECTED_REASONS)}. Update EXPECTED_REASONS "
        "deliberately, and update any debug.log analysis that keys on these."
    )


def test_stamp_sets_clock_and_logs_watchdog_schema(caplog, monkeypatch) -> None:
    """The helper stamps the clock and emits the Task B.1 watchdog schema.

    The schema matters: these lines are interleaved with ``alive_flip`` /
    ``restart_call`` / ``settle_defer`` on one timeline when reconstructing
    a session, so ``tag=aec`` and a ms-precision ``t=`` must both be present
    for the start event to line up with the first-callback event it will be
    subtracted from.
    """
    app: ScarecrowApp = _app()
    app._elapsed = 42
    monkeypatch.setattr("scarecrow.capture_aec.time.monotonic", lambda: 1234.5678)

    with caplog.at_level(logging.DEBUG, logger="scarecrow.capture_aec"):
        capture_aec.stamp_aec_started(app, "cold_start")

    assert app._aec_started_at == 1234.5678

    matching = [r for r in caplog.records if "event=start" in r.getMessage()]
    assert len(matching) == 1, (
        f"Expected exactly one event=start line, got {len(matching)}: "
        f"{[r.getMessage() for r in matching]}"
    )
    message = matching[0].getMessage()
    assert "watchdog tag=aec event=start" in message
    assert "reason=cold_start" in message
    assert "t=1234.568" in message  # %.3f, ms precision
    assert "elapsed=42" in message


def test_stamp_honors_explicit_at_for_tier1_restart(caplog, monkeypatch) -> None:
    """``at=`` pins the stamp to the caller's already-computed tick clock.

    The tier-1 restart path computed ``now`` once per tick and stamped that
    exact value; routing it through the helper must not silently re-read the
    clock, or the stamp drifts off the tick whose ``restart_call`` line it
    is meant to pair with.
    """
    app: ScarecrowApp = _app()
    monkeypatch.setattr(
        "scarecrow.capture_aec.time.monotonic",
        lambda: pytest_fail_if_called(),
    )

    with caplog.at_level(logging.DEBUG, logger="scarecrow.capture_aec"):
        capture_aec.stamp_aec_started(app, "tier1_restart", at=999.25)

    assert app._aec_started_at == 999.25
    message = next(
        r.getMessage() for r in caplog.records if "event=start" in r.getMessage()
    )
    assert "reason=tier1_restart" in message
    assert "t=999.250" in message


def pytest_fail_if_called() -> float:
    raise AssertionError(
        "_stamp_aec_started re-read time.monotonic() despite an explicit "
        "at= argument — the tier-1 stamp would drift off its own tick."
    )

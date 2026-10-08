"""Every actual native AEC warm-up reset emits the watchdog start schema."""

from __future__ import annotations

import ast
import logging
import re

from tests.native_pipeline_harness import native_pipeline
from tests.python_source import class_methods, module_text

EXPECTED_REASONS = {
    "cold_start",
    "resume",
    "unmute",
    "input_switch",
    "switch_rollback",
    "tier1_restart",
    "recovery",
    "topology_refresh",
}
ALLOWED_ASSIGNERS = {"__init__", "_stamp_aec_started"}


def _methods_assigning_started_at(methods):
    found = set()
    for item in methods:
        for node in ast.walk(item):
            if isinstance(node, ast.Assign):
                targets = node.targets
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                targets = [node.target]
            else:
                continue
            if any(
                isinstance(target, ast.Attribute)
                and target.attr == "_aec_liveness_started_at"
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
                for target in targets
            ):
                found.add(item.name)
    return found


def test_aec_started_at_assigned_only_via_stamp_helper():
    methods = class_methods("scarecrow/capture_executor", "HeadlessCaptureExecutor")
    assert {"_start_controlled_source", "_resume_system_boundary"} <= {
        method.name for method in methods
    }, "Clock guard must include native owner method aliases as well as bases"
    unexpected = sorted(_methods_assigning_started_at(methods) - ALLOWED_ASSIGNERS)
    assert not unexpected, (
        f"Native methods {unexpected} reset the AEC warm-up clock silently; "
        "call _stamp_aec_started so watchdog event=start remains measurable"
    )


def test_stamp_reason_strings_match_expected_set():
    source = module_text("scarecrow/capture_executor")
    found = set(re.findall(r'_stamp_aec_started\(\s*"([a-z0-9_]+)"', source))
    assert found == EXPECTED_REASONS


async def test_stamp_sets_clock_and_logs_watchdog_schema(caplog, monkeypatch):
    async with native_pipeline() as owner:
        owner._elapsed = 42
        monkeypatch.setattr(owner, "_monotonic", lambda: 1234.5678)
        with caplog.at_level(logging.DEBUG):
            owner._stamp_aec_started("cold_start")
        assert owner._aec_liveness_started_at == 1234.5678
        matching = [
            r.getMessage() for r in caplog.records if "event=start" in r.getMessage()
        ]
        assert len(matching) == 1
        message = matching[0]
        assert "watchdog tag=aec event=start" in message
        assert "reason=cold_start" in message and "t=1234.568" in message
        assert "elapsed=42" in message


async def test_stamp_honors_explicit_at_for_tier1_restart(caplog, monkeypatch):
    async with native_pipeline() as owner:
        monkeypatch.setattr(owner, "_monotonic", pytest_fail_if_called)
        with caplog.at_level(logging.DEBUG):
            owner._stamp_aec_started("tier1_restart", at=999.25)
        assert owner._aec_liveness_started_at == 999.25
        message = next(
            r.getMessage() for r in caplog.records if "event=start" in r.getMessage()
        )
        assert "reason=tier1_restart" in message and "t=999.250" in message
        # Teardown consumes the clock; the no-reread assertion is scoped to stamping.
        monkeypatch.undo()


def pytest_fail_if_called():
    raise AssertionError("AEC stamp re-read its clock despite explicit at=")

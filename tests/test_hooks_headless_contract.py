"""Commit hooks, push hooks, and default gates stay headless (INV-12).

Screen-seizing verification (XCUITest, real-HID UI automation, screen capture)
and any receipt that proves such a run happened belong to a major milestone
only: a release, an owner-qualification install, or a walkthrough. The milestone
suite itself (`native_mvp_gate.py mac-ui`) is allowed to exist; these tests pin
that no hook or default-gate call site reaches it.
"""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Every file a commit or push hook executes, directly or through the default gate.
HOOK_AND_DEFAULT_GATE_FILES = (
    ".pre-commit-config.yaml",
    "scripts/setup.py",
    "scripts/run_native_publication_gate.sh",
    "scripts/run_test_suite.sh",
)
SCREEN_SEIZING_TOOLS = (
    "check_mac_tui_parity_receipt",
    "XCUIApplication",
    "screencapture",
    "cliclick",
    "osascript",
)
GATE_INVOCATION = re.compile(r"native_mvp_gate\.py\"?\s+([A-Za-z-]+)")


def _executable_lines(relative: str) -> list[str]:
    text = (ROOT / relative).read_text(encoding="utf-8")
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


def test_hooks_and_default_gates_never_invoke_a_screen_seizing_run() -> None:
    for relative in HOOK_AND_DEFAULT_GATE_FILES:
        for line in _executable_lines(relative):
            for tool in SCREEN_SEIZING_TOOLS:
                assert tool not in line, f"{relative} wires in {tool!r}: {line.strip()}"
            for mode in GATE_INVOCATION.findall(line):
                assert mode != "mac-ui", f"{relative} runs the milestone UI gate"
            if "native_mac_ui_gate" in line:
                # Only allowed as a changed-path trigger in a `case` pattern.
                assert line.rstrip().endswith(")") and "|" in line, (
                    f"{relative} invokes the milestone UI gate: {line.strip()}"
                )


def test_only_the_explicit_mac_ui_mode_reaches_the_xcui_journeys() -> None:
    tree = ast.parse((ROOT / "scripts/native_mvp_gate.py").read_text(encoding="utf-8"))
    guards = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        calls = {
            child.func.id
            for stmt in node.body
            for child in ast.walk(stmt)
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name)
        }
        if "run_mac_ui_tests" in calls:
            guards.append(ast.unparse(node.test))
    assert guards == ["args.mode == 'mac-ui'"]


def test_readme_puts_screen_seizing_runs_on_the_milestone_path_only() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    start = readme.index("### Milestone verification")
    section = readme[start : readme.index("\n### ", start + 1)]
    assert "scripts/native_mvp_gate.py mac-ui" in section
    for milestone in ("release", "owner-qualification install", "walkthrough"):
        assert milestone in section
    hooks = readme[readme.index("### Git hooks") :]
    hooks = hooks[: hooks.index("\n## ")]
    assert "never require a screen-seizing run" in hooks

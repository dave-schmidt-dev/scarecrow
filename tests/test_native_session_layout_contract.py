"""Source-text contract between the Swift session layout and Python's owner.

The Swift ``ScarecrowSessionLayout`` type mirrors ``scarecrow.session_layout``.
These tests read Swift source as text (no Swift execution): the ``StateFile``
raw values must equal the Python name table, and no other Mac app source may
hardcode a state-file name or join a parameterized path onto a session- or
recording-scoped URL by hand. A line ending in ``// layout-ok: <reason>`` is
an audited exemption for either rule.
"""

from __future__ import annotations

import re
from pathlib import Path

from scarecrow.session_layout import ALL_STATE_FILES
from tests._native_mvp_contract_support import (
    ROOT,
    SESSION_LAYOUT_SWIFT,
    layout_ok_reason,
    mac_swift_sources,
    swift_code_portion,
    swift_string_literals,
)

STATE_FILE_CASE = re.compile(r'case\s+\w+\s*=\s*"([^"]*)"')
APPENDING_PATH_COMPONENT_CALL = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*appendingPathComponent\s*\("
)
PLAIN_LITERAL_ARGUMENT = re.compile(r'^\s*"((?:[^"\\]|\\.)*)"\s*(?:[,)]|$)')


def swift_state_file_names() -> set[str]:
    """Return the raw values of the Swift StateFile enum's cases."""
    text = SESSION_LAYOUT_SWIFT.read_text(encoding="utf-8")
    start = text.index("enum StateFile: String, CaseIterable")
    end = text.index("\n    }", start)
    body = text[start:end]
    names = STATE_FILE_CASE.findall(body)
    declared = len(re.findall(r"^\s*case\s", body, flags=re.MULTILINE))
    assert len(names) == declared, "every StateFile case needs an explicit raw value"
    return set(names)


def audited_lines(path: Path) -> list[tuple[int, str]]:
    """Return the path's (line number, code) pairs, layout-ok lines removed."""
    lines = path.read_text(encoding="utf-8").splitlines()
    return [
        (number, swift_code_portion(line))
        for number, line in enumerate(lines, start=1)
        if layout_ok_reason(line) is None
    ]


def test_swift_state_file_names_equal_the_python_name_table() -> None:
    python_names = {state_file.name for state_file in ALL_STATE_FILES}
    assert swift_state_file_names() == python_names


def test_no_state_name_string_literals_outside_the_layout_module() -> None:
    state_names = {state_file.name for state_file in ALL_STATE_FILES}
    violations: list[str] = []
    for path in mac_swift_sources():
        if path == SESSION_LAYOUT_SWIFT:
            continue
        for number, code in audited_lines(path):
            literals = swift_string_literals(code)
            if any(name in literal for literal in literals for name in state_names):
                violations.append(f"{path.relative_to(ROOT)}:{number}")
    assert not violations, (
        "State-file names must come from ScarecrowSessionLayout, "
        "not string literals: " + ", ".join(violations)
    )


def test_session_scoped_joins_use_plain_literals_or_the_layout_module() -> None:
    violations: list[str] = []
    for path in mac_swift_sources():
        if path == SESSION_LAYOUT_SWIFT:
            continue
        for number, code in audited_lines(path):
            for match in APPENDING_PATH_COMPONENT_CALL.finditer(code):
                receiver = match.group(1).lower()
                if "session" not in receiver and "recording" not in receiver:
                    continue
                argument = PLAIN_LITERAL_ARGUMENT.match(code[match.end() :])
                if argument is None or "\\(" in argument.group(1):
                    violations.append(f"{path.relative_to(ROOT)}:{number}")
    assert not violations, (
        "A session- or recording-scoped join must go through "
        "ScarecrowSessionLayout or use a plain string literal: " + ", ".join(violations)
    )

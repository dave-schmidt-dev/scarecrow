"""Tests for the session-layout scanner rules."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "check_session_layout", _ROOT / "scripts" / "check_session_layout.py"
)
check_session_layout = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = check_session_layout
_SPEC.loader.exec_module(check_session_layout)


def _scan(tmp_path: Path, sources: dict[str, str]) -> list[str]:
    """Write sources into a fresh case directory and scan only that tree."""
    case = tmp_path / f"case{len(list(tmp_path.iterdir()))}"
    case.mkdir()
    for name, text in sources.items():
        (case / name).write_text(text, encoding="utf-8")
    return check_session_layout.violations([case])


def test_rule_a_reports_state_sibling_and_fstring_literals(tmp_path):
    findings = _scan(
        tmp_path,
        {
            "literals.py": "\n".join(
                [
                    "def build(directory):",
                    '    first = directory / "speakers.json"',
                    '    second = ".native-pipeline.json.partial"',
                    '    third = f"diarization_{channel}.json"',
                    "    fourth = f'.recording_document.v{version}.previous.json'",
                    '    clean = "speakers"',
                    "    return first, second, third, fourth, clean",
                ]
            )
            + "\n",
        },
    )
    rule_a = [line for line in findings if "rule a" in line]
    assert len(rule_a) == 4
    assert any("state name" in line and "speakers.json" in line for line in rule_a)
    assert any(
        "state sibling" in line and ".native-pipeline.json.partial" in line
        for line in rule_a
    )
    assert any("state family" in line and "diarization_" in line for line in rule_a)
    assert any(
        "state family" in line and ".recording_document.v" in line for line in rule_a
    )


def test_rule_b_reports_imported_alias_and_dir_fd_call(tmp_path):
    findings = _scan(
        tmp_path,
        {
            "alias_user.py": "\n".join(
                [
                    "import os",
                    "",
                    "from scarecrow.session_layout import NATIVE_PIPELINE as PIPE",
                    "",
                    "CHECKPOINT = PIPE.name",
                    "",
                    "",
                    "def read(directory):",
                    "    os.open(CHECKPOINT, os.O_RDONLY, dir_fd=directory)",
                    "    os.open(PIPE.name, os.O_RDONLY, dir_fd=directory)",
                ]
            )
            + "\n",
        },
    )
    assert len(findings) == 2
    rule_b = [line for line in findings if "rule b" in line]
    assert len(rule_b) == 2
    assert any("CHECKPOINT" in line for line in rule_b)
    assert any("NATIVE_PIPELINE" in line for line in rule_b)
    # The import and the module-level alias definition stay exempt.
    assert not any(":5:" in line for line in findings)


def test_rule_c_reports_parent_compared_with_session(tmp_path):
    findings = _scan(
        tmp_path,
        {
            "compare.py": "\n".join(
                [
                    "def check(path, session_dir, root):",
                    "    inside = path.parent == session_dir",
                    "    outside = path.parent == root",
                    "    return inside, outside",
                ]
            )
            + "\n",
        },
    )
    assert len(findings) == 1
    assert "rule c" in findings[0]
    assert "session_dir" in findings[0]


def test_rule_d_reports_missed_per_recording_names(tmp_path):
    findings = _scan(
        tmp_path,
        {
            "joins.py": "\n".join(
                [
                    "def load(session, segment):",
                    '    audio = session / f"audio_seg{segment}.wav"',
                    '    transcript = session / "transcript.jsonl"',
                    '    missed = session / "stray_state.json"',
                    "    return audio, transcript, missed",
                    "",
                    "",
                    "class Loader:",
                    "    def __init__(self):",
                    "        self._session_dir = None",
                    "",
                    "    def load(self):",
                    '        return self._session_dir / "mystery.json"',
                ]
            )
            + "\n",
        },
    )
    assert len(findings) == 2
    rule_d = [line for line in findings if "rule d" in line]
    assert len(rule_d) == 2
    assert any("stray_state.json" in line for line in rule_d)
    assert any("mystery.json" in line for line in rule_d)


def test_docstrings_are_skipped(tmp_path):
    findings = _scan(
        tmp_path,
        {
            "documented.py": "\n".join(
                [
                    '"""speakers.json and diarization_ belong to the layout."""',
                    "",
                    "",
                    "def noop(directory):",
                    '    """mentions speakers.json in its docstring."""',
                    "    return directory",
                ]
            )
            + "\n",
        },
    )
    assert findings == []


def test_layout_ok_exempts_fitting_reasons_only(tmp_path):
    findings = _scan(
        tmp_path,
        {
            "annotated.py": "\n".join(
                [
                    "import os",
                    "",
                    "from scarecrow.session_layout import NATIVE_PIPELINE",
                    "",
                    "",
                    "def read(directory):",
                    "    os.open(NATIVE_PIPELINE.name, os.O_RDONLY, dir_fd=directory)"
                    "  # layout-ok: fd: state-dir descriptor",
                    "",
                    "",
                    "def keys(session):",
                    '    payload = {"speakers.json": 1}  # layout-ok: key: wire key',
                    '    missed = session / "weird.json"  # layout-ok: key: wire key',
                    "    return payload, missed",
                ]
            )
            + "\n",
        },
    )
    # The fd: and fitting key: lines are exempt; key: cannot exempt a
    # rule-(d) join on its own line.
    assert len(findings) == 1
    assert "rule d" in findings[0]
    assert "weird.json" in findings[0]


def test_invalid_layout_ok_reason_is_a_violation(tmp_path):
    findings = _scan(
        tmp_path,
        {
            "reasons.py": "\n".join(
                [
                    "def f(directory):",
                    '    return "speakers.json"  # layout-ok: because I say so',
                ]
            )
            + "\n",
        },
    )
    assert len(findings) == 2
    assert any("invalid layout-ok reason" in line for line in findings)
    assert any("rule a" in line and "speakers.json" in line for line in findings)


def test_fd_reason_requires_dir_fd_on_the_line(tmp_path):
    findings = _scan(
        tmp_path,
        {
            "unfit.py": "\n".join(
                [
                    "def f(directory):",
                    '    return "speakers.json"  # layout-ok: fd: no descriptor',
                ]
            )
            + "\n",
        },
    )
    assert len(findings) == 1
    assert "rule a" in findings[0]


def test_name_reason_requires_name_or_parts(tmp_path):
    findings = _scan(
        tmp_path,
        {
            "name_fit.py": "\n".join(
                [
                    "def f(path):",
                    '    return path.name == "speakers.json"'
                    "  # layout-ok: name: true in both layouts",
                ]
            )
            + "\n",
            "name_unfit.py": "\n".join(
                [
                    "def g(directory):",
                    '    return "speakers.json"  # layout-ok: name: no access here',
                ]
            )
            + "\n",
        },
    )
    assert not any("name_fit.py" in line for line in findings)
    unfitting = [line for line in findings if "name_unfit.py" in line]
    assert len(unfitting) == 1
    assert "rule a" in unfitting[0]


def test_audited_sites_group_by_reason_prefix(tmp_path):
    case = tmp_path / "audited"
    case.mkdir()
    (case / "annotated.py").write_text(
        "\n".join(
            [
                "def f(directory):",
                '    return "speakers.json"  # layout-ok: key: wire key',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    listed = check_session_layout.audited_sites([case])
    assert listed[0] == "key:"
    assert any("annotated.py:2" in line for line in listed)


def test_marker_text_inside_strings_and_recordings_root_joins_are_ignored(tmp_path):
    findings = _scan(
        tmp_path,
        {
            "notes.py": "\n".join(
                [
                    '"""Explains the ``# layout-ok: <reason>`` marker in prose."""',
                    "",
                    "",
                    "def library(recordings_root):",
                    '    return recordings_root / "voice_references.json"',
                ]
            )
            + "\n",
        },
    )
    assert findings == []


def test_root_reason_exempts_only_dynamic_recording_root_joins(tmp_path):
    findings = _scan(
        tmp_path,
        {
            "audio.py": "\n".join(
                [
                    "def capture(session_dir, stem):",
                    '    return session_dir / f"{stem}.flac"  # layout-ok: root: audio',
                    "",
                    "",
                    "def state():",
                    '    return "speakers.json"  # layout-ok: root: not a join',
                ]
            )
            + "\n",
        },
    )
    assert len(findings) == 1
    assert "audio.py:6" in findings[0]

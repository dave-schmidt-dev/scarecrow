"""Whole-tree guard: the committed tree passes the session-layout audit."""

from __future__ import annotations

import importlib.util
import io
import sys
import tokenize
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "check_session_layout_guard", _ROOT / "scripts" / "check_session_layout.py"
)
check_session_layout = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = check_session_layout
_SPEC.loader.exec_module(check_session_layout)


def _layout_ok_comments(path: Path) -> list[tuple[int, str]]:
    """Return (line, text) pairs for real comments mentioning layout-ok."""
    found: list[tuple[int, str]] = []
    text = path.read_text(encoding="utf-8")
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT and "layout-ok" in token.string:
                found.append((token.start[0], token.string))
    except (tokenize.TokenError, IndentationError):
        return found
    return found


def _unreasoned_sites() -> list[str]:
    """Return file:line strings for layout-ok comments without a reason."""
    offenders = []
    prefixes = check_session_layout.VALID_REASON_PREFIXES
    for directory in (_ROOT / "scarecrow", _ROOT / "scripts"):
        for path in sorted(directory.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            for line, comment in _layout_ok_comments(path):
                match = check_session_layout._LAYOUT_OK_RE.search(comment)
                reason = match.group(1) if match else ""
                kind = next((p for p in prefixes if reason.startswith(p)), None)
                if kind is None or not reason[len(kind) :].strip():
                    offenders.append(f"{path}:{line}")
    return offenders


def test_tree_has_no_layout_violations():
    """The scarecrow and scripts trees contain no layout violations."""
    found = check_session_layout.violations([_ROOT / "scarecrow", _ROOT / "scripts"])
    assert not found, "\n".join(found)


def test_every_layout_ok_comment_has_a_reason():
    """Every layout-ok comment names a valid kind and a non-empty reason."""
    offenders = _unreasoned_sites()
    assert not offenders, "\n".join(offenders)

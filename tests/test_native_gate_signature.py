"""The native gate fails on a Mac host that would fail the installer's strict check."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from native_gate_signature import verify_mac_host_signature  # noqa: E402


def _runner(returncode: int, stderr: str = ""):
    calls: list[list[str]] = []

    def run(command, **_kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, returncode, "", stderr)

    return run, calls


def test_valid_host_passes_the_strict_deep_check(tmp_path: Path) -> None:
    app = tmp_path / "ScarecrowMac.app"
    app.mkdir()
    run, calls = _runner(0)
    verify_mac_host_signature(app, runner=run)
    assert calls == [["codesign", "--verify", "--deep", "--strict", str(app)]]


def test_invalid_nested_code_fails_the_gate(tmp_path: Path) -> None:
    app = tmp_path / "ScarecrowMac.app"
    app.mkdir()
    run, _ = _runner(1, f"{app}: nested code is modified or invalid\nfile modified: x")
    expected = re.escape("SIGNATURE_INVALID: ScarecrowMac.app: file modified")
    with pytest.raises(SystemExit, match=expected):
        verify_mac_host_signature(app, runner=run)


def test_missing_host_fails_the_gate(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="SIGNATURE_MISSING"):
        verify_mac_host_signature(tmp_path / "ScarecrowMac.app", runner=_runner(0)[0])


def test_gate_checks_the_mac_host_after_its_tests() -> None:
    gate = (ROOT / "scripts/native_mvp_gate.py").read_text(encoding="utf-8")
    call = 'verify_mac_host_signature(Path(output) / "Debug" / "ScarecrowMac.app")'
    assert call in gate

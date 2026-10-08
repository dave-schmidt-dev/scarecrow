"""Causal maintenance CLI retirement; synthetic scripts, no capture/models."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
_BLOCKED = """
import importlib.abc, json, runpy, sys
forbidden = (
    'scarecrow.config', 'scarecrow.audio_tap', 'scarecrow.app',
    'scarecrow.recorder', 'scarecrow.sys_audio', 'scarecrow.transcriber',
    'scarecrow.session', 'sounddevice', 'soundfile', 'speech_stack',
)
class RefuseSetup(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == name or fullname.startswith(name + '.')
               for name in forbidden):
            raise AssertionError('retired entry imported setup: ' + fullname)
sys.meta_path.insert(0, RefuseSetup())
sys.argv = ['scarecrow', *json.loads(sys.argv[1])]
before = list(sys.argv)
exit_code = 0
try:
    runpy.run_module('scarecrow', run_name='__main__')
except SystemExit as error:
    exit_code = error.code
assert sys.argv == before
assert not any(name in sys.modules for name in forbidden)
raise SystemExit(exit_code)
"""


@pytest.mark.parametrize(
    "args",
    [[], ["--debug"], ["--no-sys-audio"], ["--mic-only"], ["--sys-only"], ["unknown"]],
)
def test_default_cli_retires_before_any_config_capture_model_or_session_import(
    tmp_path: Path, args: list[str]
):
    result = subprocess.run(
        [sys.executable, "-c", _BLOCKED, json.dumps(args)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 2, result.stderr
    assert result.stdout == ""
    assert "terminal recorder has retired" in result.stderr
    assert "native macOS app" in result.stderr
    assert "reprocess and speakers" in result.stderr
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("help_flag", ["--help", "-h"])
def test_help_is_maintenance_only_and_imports_no_capture_setup(tmp_path, help_flag):
    result = subprocess.run(
        [sys.executable, "-c", _BLOCKED, json.dumps([help_flag])],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "Maintenance CLI" in result.stdout
    assert "reprocess" in result.stdout and "speakers" in result.stdout
    assert "recording options:" not in result.stdout
    assert "--no-sys-audio" not in result.stdout
    assert list(tmp_path.iterdir()) == []


def test_real_reprocess_dispatch_retains_argument_failure_without_recording(
    monkeypatch, capsys
):
    from scarecrow import __main__

    monkeypatch.setattr(sys, "argv", ["scarecrow", "reprocess", "--model"])
    with pytest.raises(SystemExit) as caught:
        __main__.main()
    assert caught.value.code == 1
    assert "--model requires a value" in capsys.readouterr().err


def test_real_speakers_dispatch_retains_help_and_exit_code(monkeypatch, capsys):
    from scarecrow import __main__

    monkeypatch.setattr(sys, "argv", ["scarecrow", "speakers", "--help"])
    with pytest.raises(SystemExit) as caught:
        __main__.main()
    assert caught.value.code == 0
    output = capsys.readouterr().out
    assert "precompute" in output and "rebuild" in output
    assert "terminal recorder has retired" not in output


def _synthetic_launcher(root: Path, *, exit_code: int):
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "launch.sh").write_text(
        (ROOT / "scripts" / "launch.sh").read_text()
    )
    (root / "scripts" / "launch.sh").chmod(0o755)
    python = root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(
        f"#!{sys.executable}\n"
        "import json,os,sys\n"
        "print(json.dumps({'argv':sys.argv[1:],'cwd':os.getcwd()}))\n"
        f"raise SystemExit({exit_code})\n"
    )
    python.chmod(0o755)


def test_actual_launcher_preserves_repository_cwd_arguments_and_failure(tmp_path):
    root = tmp_path / "checkout with spaces"
    _synthetic_launcher(root, exit_code=37)
    result = subprocess.run(
        [
            "/bin/zsh",
            str(root / "scripts" / "launch.sh"),
            "reprocess",
            "dir with spaces",
            "--no-diarize",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 37, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["cwd"] == str(root)
    assert receipt["argv"] == [
        "-m",
        "scarecrow",
        "reprocess",
        "dir with spaces",
        "--no-diarize",
    ]


def test_actual_iterm_command_invokes_maintenance_help(tmp_path):
    root = tmp_path / "path" / "to" / "scarecrow"
    _synthetic_launcher(root, exit_code=0)
    profile = json.loads(
        (ROOT / "examples" / "scarecrow-iterm-profile.json").read_text()
    )["Profiles"][0]
    result = subprocess.run(
        ["/bin/zsh", "-c", profile["Command"]],
        cwd=tmp_path,
        env={**os.environ, "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=12,
    )
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["cwd"] == str(root)
    assert receipt["argv"] == ["-m", "scarecrow", "--help"]


def test_actual_launcher_propagates_retired_cli_failure(tmp_path):
    """The real launcher and Python dispatch refuse recording without setup."""
    root = tmp_path / "checkout with spaces"
    (root / "scripts").mkdir(parents=True)
    launcher = root / "scripts" / "launch.sh"
    launcher.write_text((ROOT / "scripts" / "launch.sh").read_text())
    python = root / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    result = subprocess.run(
        ["/bin/zsh", str(launcher), "--debug"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 2, result.stderr
    assert result.stdout == ""
    assert "terminal recorder has retired" in result.stderr
    assert "native macOS app" in result.stderr
    assert sorted(path.relative_to(root).as_posix() for path in root.rglob("*")) == [
        ".venv",
        ".venv/bin",
        ".venv/bin/python",
        "scripts",
        "scripts/launch.sh",
    ]

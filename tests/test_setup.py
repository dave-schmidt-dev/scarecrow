"""Tests for the interactive setup helper."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts import setup as setup_script

# ---------------------------------------------------------------------------
# Core dependency smoke tests — these catch deps that accidentally become
# optional or get dropped from pyproject.toml.
# ---------------------------------------------------------------------------

CORE_IMPORT_MODULES = [
    "sounddevice",
    "soundfile",
    "numpy",
    "llama_cpp",
    "pyannote.audio",
]

# Importing MLX-backed modules can abort the interpreter at import time if the
# host has no usable Metal device. For setup coverage we only need to assert
# that these packages are installed and discoverable from the environment.
CORE_DISCOVERABLE_MODULES = [
    "parakeet_mlx",
    "mlx_vlm",
]


class TestCoreDependenciesImportable:
    """Every core dependency must be importable in the test environment."""

    def test_core_modules_importable(self) -> None:
        failures: list[str] = []
        for mod in CORE_IMPORT_MODULES:
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (f"import importlib;importlib.import_module({mod!r})"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode != 0:
                stderr = result.stderr.strip()
                failures.append(f"{mod}: rc={result.returncode} stderr={stderr}")
        for mod in CORE_DISCOVERABLE_MODULES:
            if importlib.util.find_spec(mod) is None:
                failures.append(f"{mod}: module spec not found")
        assert not failures, "Core deps not importable:\n" + "\n".join(failures)


def test_setup_alias_prints_project_dir(capsys) -> None:
    """setup_alias should print a shell alias pointing to the project directory."""
    setup_script.setup_alias()
    output = capsys.readouterr().out
    assert "alias sc=" in output
    assert "scripts/launch.sh" in output
    assert "native macOS app for recording" in output


def test_explain_architecture_mentions_parakeet(capsys) -> None:
    """explain_architecture should describe the parakeet backend."""
    setup_script.explain_architecture()
    output = capsys.readouterr().out
    assert "speech daemon" in output.lower()
    assert "VAD" in output


def test_check_python_version_passes(capsys) -> None:
    """check_python_version should pass on Python 3.12+."""
    assert setup_script.check_python_version() is True
    output = capsys.readouterr().out
    assert "OK" in output


def _setup_root(tmp_path):
    root = tmp_path / "repo"
    precommit = root / ".venv/bin/pre-commit"
    precommit.parent.mkdir(parents=True)
    precommit.write_text("fixture\n")
    return root


def _fake_hook_runner(calls=None):
    """Answer hook-path lookups per requested hook and succeed otherwise."""

    def run(command, **kwargs):
        if calls is not None:
            calls.append((command, kwargs))
        if command[0] == "git":
            return SimpleNamespace(returncode=0, stdout=f".git/{command[-1]}\n")
        return SimpleNamespace(returncode=0)

    return run


def test_install_hooks_uses_custom_non_stashing_pre_push(
    tmp_path, monkeypatch, capsys
) -> None:
    root = _setup_root(tmp_path)
    calls = []

    monkeypatch.setattr(setup_script, "PROJECT_ROOT", root)
    monkeypatch.setattr(setup_script.subprocess, "run", _fake_hook_runner(calls))

    assert setup_script.install_hooks() is True

    lookup_kwargs = {
        "cwd": root,
        "check": False,
        "capture_output": True,
        "text": True,
        "timeout": setup_script.HOOK_COMMAND_TIMEOUT_SECONDS,
    }
    assert calls[0] == (
        ["git", "rev-parse", "--git-path", "hooks/pre-commit"],
        lookup_kwargs,
    )
    assert calls[1] == (
        [
            str(root / ".venv/bin/pre-commit"),
            "install",
            "--hook-type",
            "pre-commit",
        ],
        {
            "cwd": root,
            "check": False,
            "timeout": setup_script.HOOK_COMMAND_TIMEOUT_SECONDS,
        },
    )
    assert calls[2] == (
        ["git", "rev-parse", "--git-path", "hooks/pre-push"],
        lookup_kwargs,
    )
    hook = root / ".git/hooks/pre-push"
    content = hook.read_text()
    assert content == setup_script.CUSTOM_PRE_PUSH_HOOK
    assert content.count("bash scripts/run_native_publication_gate.sh") == 1
    assert "git status --porcelain --untracked-files=no" in content
    assert "pre_commit" not in content
    assert hook.stat().st_mode & 0o111
    assert "non-stashing pre-push hooks installed" in capsys.readouterr().out


def test_install_hooks_is_idempotent(tmp_path, monkeypatch) -> None:
    root = _setup_root(tmp_path)
    monkeypatch.setattr(setup_script, "PROJECT_ROOT", root)
    monkeypatch.setattr(setup_script.subprocess, "run", _fake_hook_runner())

    assert setup_script.install_hooks() is True
    hook = root / ".git/hooks/pre-push"
    first = hook.read_bytes()
    assert setup_script.install_hooks() is True
    assert hook.read_bytes() == first


def test_install_hooks_preserves_unrecognized_owner_hook(
    tmp_path, monkeypatch, capsys
) -> None:
    root = _setup_root(tmp_path)
    hook = root / ".git/hooks/pre-push"
    hook.parent.mkdir(parents=True)
    owner_content = "#!/bin/sh\necho owner-managed\n"
    hook.write_text(owner_content)
    monkeypatch.setattr(setup_script, "PROJECT_ROOT", root)
    monkeypatch.setattr(setup_script.subprocess, "run", _fake_hook_runner())

    assert setup_script.install_hooks() is False
    assert hook.read_text() == owner_content
    output = capsys.readouterr().out
    assert "Preserved unrecognized pre-push hook" in output
    assert "back it up" in output


def test_install_hooks_fails_when_precommit_is_absent(
    tmp_path, monkeypatch, capsys
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setattr(setup_script, "PROJECT_ROOT", root)

    assert setup_script.install_hooks() is False
    assert "pre-commit not found" in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["nonzero", "timeout"])
def test_install_hooks_reports_precommit_failures(
    tmp_path, monkeypatch, capsys, failure
) -> None:
    root = _setup_root(tmp_path)
    monkeypatch.setattr(setup_script, "PROJECT_ROOT", root)

    def fake_run(command, **kwargs):
        if command[0] == "git":
            return SimpleNamespace(returncode=0, stdout=f".git/{command[-1]}\n")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return SimpleNamespace(returncode=7)

    monkeypatch.setattr(setup_script.subprocess, "run", fake_run)

    assert setup_script.install_hooks() is False
    output = capsys.readouterr().out
    expected = "could not complete" if failure == "timeout" else "install failed"
    assert expected in output


@pytest.mark.parametrize("failure", ["nonzero", "timeout"])
@pytest.mark.parametrize("hook", ["pre-commit", "pre-push"])
def test_install_hooks_reports_git_hook_path_failures(
    tmp_path, monkeypatch, capsys, failure, hook
) -> None:
    root = _setup_root(tmp_path)
    monkeypatch.setattr(setup_script, "PROJECT_ROOT", root)

    def fake_run(command, **kwargs):
        if command[0] != "git":
            return SimpleNamespace(returncode=0)
        if command[-1] != f"hooks/{hook}":
            return SimpleNamespace(returncode=0, stdout=f".git/{command[-1]}\n")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return SimpleNamespace(returncode=2, stdout="", stderr="not a Git worktree")

    monkeypatch.setattr(setup_script.subprocess, "run", fake_run)

    assert setup_script.install_hooks() is False
    output = capsys.readouterr().out
    assert f"Could not resolve the Git {hook} hook path" in output
    if failure == "nonzero":
        assert "not a Git worktree" in output


def test_install_hooks_preserves_hand_written_pre_commit_hook(
    tmp_path, monkeypatch, capsys
) -> None:
    root = _setup_root(tmp_path)
    hook = root / ".git/hooks/pre-commit"
    hook.parent.mkdir(parents=True)
    owner_content = "#!/usr/bin/env bash\n# Hand-written non-stashing hook.\n"
    hook.write_text(owner_content)
    calls = []
    monkeypatch.setattr(setup_script, "PROJECT_ROOT", root)
    monkeypatch.setattr(setup_script.subprocess, "run", _fake_hook_runner(calls))

    assert setup_script.install_hooks() is True
    assert hook.read_text() == owner_content
    # `pre-commit install` is never reached, so the hook is not migrated to
    # .legacy behind the generated tree-reverting runner. Setup still installs
    # the push launcher rather than failing, because deleting this hook and
    # rerunning is exactly the remedy that would restore that runner.
    assert [command for command, _ in calls] == [
        ["git", "rev-parse", "--git-path", "hooks/pre-commit"],
        ["git", "rev-parse", "--git-path", "hooks/pre-push"],
    ]
    assert not (root / ".git/hooks/pre-commit.legacy").exists()
    output = capsys.readouterr().out
    assert "Kept the existing pre-commit hook" in output
    assert "Not replaced" in output
    assert "back it up" not in output


def test_install_hooks_replaces_a_generated_pre_commit_hook(
    tmp_path, monkeypatch
) -> None:
    root = _setup_root(tmp_path)
    hook = root / ".git/hooks/pre-commit"
    hook.parent.mkdir(parents=True)
    hook.write_text(
        "#!/usr/bin/env bash\n"
        f"{setup_script.PRE_COMMIT_GENERATED_MARKER}\n"
        "exec pre-commit hook-impl\n"
    )
    monkeypatch.setattr(setup_script, "PROJECT_ROOT", root)
    monkeypatch.setattr(setup_script.subprocess, "run", _fake_hook_runner())

    assert setup_script.install_hooks() is True


def test_install_hooks_preserves_a_hook_that_disclaims_the_marker(
    tmp_path, monkeypatch, capsys
) -> None:
    """A hook saying it is NOT generated must not match the generated marker."""
    root = _setup_root(tmp_path)
    hook = root / ".git/hooks/pre-commit"
    hook.parent.mkdir(parents=True)
    owner_content = (
        "#!/usr/bin/env bash\n"
        "# Hand-written. NOT generated by pre-commit -- do not run\n"
        "# `pre-commit install`, which overwrites this file.\n"
    )
    hook.write_text(owner_content)
    monkeypatch.setattr(setup_script, "PROJECT_ROOT", root)
    monkeypatch.setattr(setup_script.subprocess, "run", _fake_hook_runner())

    assert setup_script.install_hooks() is True
    assert hook.read_text() == owner_content
    assert "Kept the existing pre-commit hook" in capsys.readouterr().out


def test_install_hooks_ignores_the_marker_outside_the_header(
    tmp_path, monkeypatch
) -> None:
    """The marker only counts in the header pre-commit actually writes it to."""
    root = _setup_root(tmp_path)
    hook = root / ".git/hooks/pre-commit"
    hook.parent.mkdir(parents=True)
    body = "\n".join(
        ["#!/usr/bin/env bash"]
        + ["# padding"] * setup_script.PRE_COMMIT_MARKER_SEARCH_LINES
        + [setup_script.PRE_COMMIT_GENERATED_MARKER, ""]
    )
    hook.write_text(body)
    monkeypatch.setattr(setup_script, "PROJECT_ROOT", root)
    monkeypatch.setattr(setup_script.subprocess, "run", _fake_hook_runner())

    assert setup_script.install_hooks() is True
    assert hook.read_text() == body


def test_installed_pre_push_executes_once_and_preserves_stdin_and_status(
    tmp_path, monkeypatch
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(
        ["git", "config", "core.hooksPath", ".custom-hooks"], cwd=root, check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "fixture@example.test"],
        cwd=root,
        check=True,
    )
    subprocess.run(["git", "config", "user.name", "Fixture"], cwd=root, check=True)
    tracked = root / "tracked.txt"
    tracked.write_text("clean\n")
    subprocess.run(["git", "add", "tracked.txt"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=root, check=True)
    tracked.write_text("dirty\n")

    precommit = root / ".venv/bin/pre-commit"
    precommit.parent.mkdir(parents=True)
    precommit.write_text("#!/usr/bin/env bash\nexit 0\n")
    precommit.chmod(0o755)
    scripts = root / "scripts"
    scripts.mkdir()
    recorded = tmp_path / "stdin.bin"
    count = tmp_path / "count.txt"
    gate = scripts / "run_native_publication_gate.sh"
    gate.write_text(
        '#!/usr/bin/env bash\ncat >"$RECORDED_STDIN"\n'
        'echo call >>"$CALL_COUNT"\nexit "$GATE_EXIT"\n'
    )
    gate.chmod(0o755)
    monkeypatch.setattr(setup_script, "PROJECT_ROOT", root)

    assert setup_script.install_hooks() is True
    hook = root / ".custom-hooks/pre-push"
    assert hook.is_file()
    payload = b"refs/heads/main abc refs/heads/main def\nsecond ref line\n"
    result = subprocess.run(
        [str(hook)],
        cwd=root,
        input=payload,
        env={
            **os.environ,
            "RECORDED_STDIN": str(recorded),
            "CALL_COUNT": str(count),
            "GATE_EXIT": "23",
        },
        capture_output=True,
        check=False,
    )
    assert result.returncode == 23
    assert recorded.read_bytes() == payload
    assert count.read_text().splitlines() == ["call"]
    assert b"tracked file(s) are modified in this shared checkout" in result.stdout

    tracked.write_text("clean\n")
    recorded.unlink()
    count.unlink()
    clean_result = subprocess.run(
        [str(hook)],
        cwd=root,
        input=payload,
        env={
            **os.environ,
            "RECORDED_STDIN": str(recorded),
            "CALL_COUNT": str(count),
            "GATE_EXIT": "23",
        },
        capture_output=True,
        check=False,
    )
    assert clean_result.returncode == 23
    assert recorded.read_bytes() == payload
    assert count.read_text().splitlines() == ["call"]
    assert b"tracked file(s) are modified" not in clean_result.stdout


def test_public_package_version_and_optional_prototype_dependencies() -> None:
    """The maintenance package is 3.1; Textual is a prototype-only invocation."""
    import tomllib
    from pathlib import Path

    import scarecrow

    root = Path(__file__).resolve().parents[1]
    metadata = tomllib.loads((root / "pyproject.toml").read_text())
    assert metadata["project"]["version"] == scarecrow.__version__ == "3.1.0"
    dependencies = metadata["project"]["dependencies"]
    development = metadata["dependency-groups"]["dev"]
    assert not any("textual" in item.lower() for item in dependencies + development)
    prototype = (root / "scripts/live_caption_prototype.py").read_text()
    assert "uv run --with textual python scripts/live_caption_prototype.py" in prototype
    native_project = (
        root / "native/ScarecrowMVP.xcodeproj/project.pbxproj"
    ).read_text()
    assert native_project.count("MARKETING_VERSION = 0.5.4;") == 2
    assert native_project.count("MARKETING_VERSION = 0.1.0;") == 2


def test_production_imports_do_not_require_textual() -> None:
    """Import actual maintenance/native owners while refusing retired UI modules."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import importlib.abc
import sys
class RefuseTextual(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'textual', 'pytest_textual_snapshot'}:
            raise AssertionError('production imported retired UI: ' + fullname)
sys.meta_path.insert(0, RefuseTextual())
import scarecrow.__main__
import scarecrow.native_runtime
import scarecrow.native_bridge.supervisor
assert not any(name.split('.')[0] == 'textual' for name in sys.modules)
print('production imports without Textual')
""",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "production imports without Textual"

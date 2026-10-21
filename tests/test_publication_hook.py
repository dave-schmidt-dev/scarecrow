"""Tests for the pre-push native publication gate (``run_native_publication_gate.sh``).

The gate replays pushed refs, runs the Python suite once, and selects the native
lanes from the changed paths. These tests drive a throwaway repository with
stubbed lane scripts and assert the lanes the gate chooses.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest


def _publication_fixture(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / ".venv/bin").mkdir(parents=True)
    (root / "scripts/run_native_publication_gate.sh").write_text(
        Path("scripts/run_native_publication_gate.sh").read_text(encoding="utf-8")
    )
    log = root / "calls.log"
    (root / "scripts/check_sensitive_content_pre_push.sh").write_text(
        '#!/usr/bin/env bash\ncat >"$CALL_LOG.stdin"\necho sensitive >>"$CALL_LOG"\n'
    )
    (root / "scripts/run_test_suite.sh").write_text(
        '#!/usr/bin/env bash\necho python >>"$CALL_LOG"\nexit "${PY_RC:-0}"\n'
    )
    (root / ".venv/bin/python").write_text(
        '#!/usr/bin/env bash\necho "native:${@: -1}" >>"$CALL_LOG"\n'
        '[[ "${FAIL_MODE:-}" != "${@: -1}" ]]\n'
    )
    (root / "ui-lock").write_text(
        '#!/usr/bin/env bash\necho lock >>"$CALL_LOG"\n'
        '[[ "$3" == -- ]] && shift 3\nexec "$@"\n'
    )
    for path in (
        root / "scripts/check_sensitive_content_pre_push.sh",
        root / "scripts/run_test_suite.sh",
        root / ".venv/bin/python",
        root / "ui-lock",
    ):
        path.chmod(0o755)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        ["git", "-C", str(root), "config", "user.email", "fixture@example.test"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "user.name", "Fixture"], check=True
    )
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    return root, log


def _commit_fixture_path(root: Path, relative: str) -> tuple[str, str]:
    before = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("changed\n")
    subprocess.run(["git", "-C", str(root), "add", relative], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "change"], check=True)
    after = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    return before, after


def _run_publication_fixture(
    root: Path, log: Path, refs: str, **extra_env: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "scripts/run_native_publication_gate.sh"],
        cwd=root,
        input=refs,
        text=True,
        env={
            **os.environ,
            "CALL_LOG": str(log),
            "APPLE_UI_TEST_LOCK": str(root / "ui-lock"),
            **extra_env,
        },
        capture_output=True,
        check=False,
    )


def test_publication_hook_replays_refs_and_selects_mac_only(tmp_path: Path) -> None:
    root, log = _publication_fixture(tmp_path)
    before, after = _commit_fixture_path(root, "native/ScarecrowMac/View.swift")
    refs = f"refs/heads/main {after} refs/heads/main {before}\n"
    result = _run_publication_fixture(root, log, refs)
    assert result.returncode == 0
    assert (Path(str(log) + ".stdin")).read_text() == refs
    assert log.read_text().splitlines() == [
        "sensitive",
        "python",
        "lock",
        "native:cleanup",
        "native:mac",
    ]


def test_publication_hook_first_push_propagates_injected_swift_gate_failure(
    tmp_path: Path,
) -> None:
    root, log = _publication_fixture(tmp_path)
    after = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    refs = f"refs/heads/main {after} refs/heads/main {'0' * 40}\n"
    result = _run_publication_fixture(root, log, refs, FAIL_MODE="ios")
    assert result.returncode == 1
    # A failing lane never stops the gate: later lanes still run.
    assert log.read_text().splitlines() == [
        "sensitive",
        "python",
        "lock",
        "native:cleanup",
        "native:shared",
        "native:ios",
        "native:mac",
        "native:companion",
    ]
    assert "failed native lanes: ios" in result.stderr
    assert "FAILED legs: native" in result.stderr


def _first_push_refs(root: Path) -> str:
    after = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    return f"refs/heads/main {after} refs/heads/main {'0' * 40}\n"


def test_publication_hook_runs_every_leg_after_python_test_failures(
    tmp_path: Path,
) -> None:
    root, log = _publication_fixture(tmp_path)
    refs = _first_push_refs(root)
    result = _run_publication_fixture(root, log, refs, PY_RC="1", FAIL_MODE="companion")
    assert result.returncode == 1
    assert log.read_text().splitlines() == [
        "sensitive",
        "python",
        "lock",
        "native:cleanup",
        "native:shared",
        "native:ios",
        "native:mac",
        "native:companion",
    ]
    assert "FAILED legs: python companion" in result.stderr


@pytest.mark.parametrize(
    ("extra_env", "expected_rc", "expected_calls"),
    [
        ({"PY_RC": "2"}, 2, ["sensitive", "python"]),
        (
            {"FAIL_MODE": "cleanup"},
            2,
            ["sensitive", "python", "lock", "native:cleanup"],
        ),
    ],
)
def test_publication_hook_stops_early_on_preflight_failures(
    tmp_path: Path,
    extra_env: dict[str, str],
    expected_rc: int,
    expected_calls: list[str],
) -> None:
    root, log = _publication_fixture(tmp_path)
    result = _run_publication_fixture(root, log, _first_push_refs(root), **extra_env)
    assert result.returncode == expected_rc
    assert log.read_text().splitlines() == expected_calls


@pytest.mark.parametrize(
    ("changed_path", "native_calls"),
    [
        ("scarecrow/session.py", []),
        (
            "native/ScarecrowShared/Model.swift",
            ["native:shared", "native:ios", "native:mac"],
        ),
        ("native/ScarecrowiOS/View.swift", ["native:ios"]),
        ("native/ScarecrowMac/View.swift", ["native:mac"]),
        ("native/ScarecrowMac-Info.plist", ["native:mac"]),
        ("scripts/native_defaults_guard.py", ["native:mac"]),
        ("companion/Info.plist", ["native:companion"]),
        (
            "native/ScarecrowMVP.xcodeproj/project.pbxproj",
            ["native:shared", "native:ios", "native:mac"],
        ),
        (
            "native/UnexpectedBuildConfig.xcconfig",
            ["native:shared", "native:ios", "native:mac"],
        ),
        (
            ".pre-commit-config.yaml",
            ["native:shared", "native:ios", "native:mac", "native:companion"],
        ),
    ],
)
def test_publication_hook_path_map(
    tmp_path: Path, changed_path: str, native_calls: list[str]
) -> None:
    root, log = _publication_fixture(tmp_path)
    before, after = _commit_fixture_path(root, changed_path)
    refs = f"refs/heads/main {after} refs/heads/main {before}\n"
    result = _run_publication_fixture(root, log, refs)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        "sensitive",
        "python",
        "lock",
        "native:cleanup",
        *native_calls,
    ]


def test_publication_hook_selects_deleted_paths_and_rejects_partial_refs(
    tmp_path: Path,
) -> None:
    root, log = _publication_fixture(tmp_path)
    _, with_mac = _commit_fixture_path(root, "native/ScarecrowMac/Deleted.swift")
    (root / "native/ScarecrowMac/Deleted.swift").unlink()
    subprocess.run(["git", "-C", str(root), "commit", "-qam", "delete"], check=True)
    after = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    refs = f"refs/heads/main {after} refs/heads/main {with_mac}\n"
    result = _run_publication_fixture(root, log, refs)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        "sensitive",
        "python",
        "lock",
        "native:cleanup",
        "native:mac",
    ]

    log.unlink()
    partial = _run_publication_fixture(
        root, log, "", PRE_COMMIT_FROM_REF=with_mac, PRE_COMMIT_TO_REF=""
    )
    assert partial.returncode == 2
    assert "incomplete pre-commit ref environment" in partial.stderr
    assert log.read_text().splitlines() == ["sensitive"]


def test_publication_hook_uses_complete_pre_commit_ref_fallback(
    tmp_path: Path,
) -> None:
    root, log = _publication_fixture(tmp_path)
    before, after = _commit_fixture_path(root, "native/ScarecrowiOS/View.swift")
    result = _run_publication_fixture(
        root,
        log,
        "",
        PRE_COMMIT_FROM_REF=before,
        PRE_COMMIT_TO_REF=after,
    )
    assert result.returncode == 0, result.stderr
    assert Path(str(log) + ".stdin").read_bytes() == b""
    assert log.read_text().splitlines() == [
        "sensitive",
        "python",
        "lock",
        "native:cleanup",
        "native:ios",
    ]


def test_publication_hook_branch_deletion_skips_native_build_lanes(
    tmp_path: Path,
) -> None:
    root, log = _publication_fixture(tmp_path)
    after = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    refs = f"refs/heads/main {'0' * 40} refs/heads/main {after}\n"
    result = _run_publication_fixture(root, log, refs)
    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == [
        "sensitive",
        "python",
        "lock",
        "native:cleanup",
    ]

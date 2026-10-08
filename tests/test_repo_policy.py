"""Tests for repository policy enforcement hooks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import check_repo_policy


def test_check_history_updated_is_noop_for_public_clones(
    capsys: pytest.CaptureFixture[str],
) -> None:
    staged = ["scarecrow/app.py"]
    failures = check_repo_policy.check_history_updated(staged)
    assert failures == []
    captured = capsys.readouterr()
    assert captured.err == ""


def test_check_history_updated_no_warning_when_history_staged(
    capsys: pytest.CaptureFixture[str],
) -> None:
    staged = ["scarecrow/app.py", "HISTORY.md"]
    failures = check_repo_policy.check_history_updated(staged)
    assert failures == []
    captured = capsys.readouterr()
    assert captured.err == ""


def test_required_docs_excludes_local_history() -> None:
    assert check_repo_policy.REQUIRED_DOCS == ("README.md", "INVARIANTS.md")


def test_public_clone_without_history_still_passes_required_docs(
    tmp_path: Path,
) -> None:
    original_root = check_repo_policy.REPO_ROOT
    try:
        check_repo_policy.REPO_ROOT = tmp_path
        (tmp_path / "README.md").write_text("# Scarecrow\n", encoding="utf-8")
        (tmp_path / "INVARIANTS.md").write_text("# Invariants\n", encoding="utf-8")
        assert check_repo_policy.check_required_docs() == []
    finally:
        check_repo_policy.REPO_ROOT = original_root


def test_check_history_updated_no_warning_for_non_code_changes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    staged = ["some_other_file.txt"]
    failures = check_repo_policy.check_history_updated(staged)
    assert failures == []
    captured = capsys.readouterr()
    assert captured.err == ""


def test_check_bugs_regression_refs_rejects_pending_squash(tmp_path: Path) -> None:
    original_root = check_repo_policy.REPO_ROOT
    try:
        check_repo_policy.REPO_ROOT = tmp_path
        (tmp_path / "BUGS.md").write_text(
            "## [BUG-demo]\n- Status: squashed\n- Regression test: pending\n",
            encoding="utf-8",
        )
        failures = check_repo_policy.check_bugs_regression_refs()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert failures == ["[BUG-demo]: squashed bug must name a regression test."]


def test_check_bugs_regression_refs_accepts_named_test(tmp_path: Path) -> None:
    original_root = check_repo_policy.REPO_ROOT
    try:
        check_repo_policy.REPO_ROOT = tmp_path
        (tmp_path / "BUGS.md").write_text(
            "## [BUG-demo]\n"
            "- Status: squashed\n"
            "- Regression test: tests/test_demo.py::test_demo\n",
            encoding="utf-8",
        )
        failures = check_repo_policy.check_bugs_regression_refs()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert failures == []


def test_check_bugs_regression_refs_rejects_na_substring(tmp_path: Path) -> None:
    """'n/a (not applicable)' must also be rejected, not just exact 'n/a'."""
    original_root = check_repo_policy.REPO_ROOT
    try:
        check_repo_policy.REPO_ROOT = tmp_path
        (tmp_path / "BUGS.md").write_text(
            "## [BUG-demo]\n"
            "- Status: squashed\n"
            "- Regression test: n/a (not applicable)\n",
            encoding="utf-8",
        )
        failures = check_repo_policy.check_bugs_regression_refs()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert failures == ["[BUG-demo]: squashed bug must name a regression test."]


def test_check_bugs_regression_refs_rejects_manual_only(tmp_path: Path) -> None:
    """'manual only' regression test entries must be rejected."""
    original_root = check_repo_policy.REPO_ROOT
    try:
        check_repo_policy.REPO_ROOT = tmp_path
        (tmp_path / "BUGS.md").write_text(
            "## [BUG-demo]\n"
            "- Status: squashed\n"
            "- Regression test: manual only — not automated\n",
            encoding="utf-8",
        )
        failures = check_repo_policy.check_bugs_regression_refs()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert failures == ["[BUG-demo]: squashed bug must name a regression test."]


def test_check_bugs_regression_refs_rejects_script_command(tmp_path: Path) -> None:
    """A script command (not a test path) must be rejected as a regression test."""
    original_root = check_repo_policy.REPO_ROOT
    try:
        check_repo_policy.REPO_ROOT = tmp_path
        (tmp_path / "BUGS.md").write_text(
            "## [BUG-demo]\n"
            "- Status: squashed\n"
            "- Regression test: scripts/check_repo_policy.py --staged-only\n",
            encoding="utf-8",
        )
        failures = check_repo_policy.check_bugs_regression_refs()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert failures == ["[BUG-demo]: squashed bug must name a regression test."]


def test_check_bugs_regression_refs_rejects_informal_text(tmp_path: Path) -> None:
    """Informal validation prose must be rejected as a regression test."""
    original_root = check_repo_policy.REPO_ROOT
    try:
        check_repo_policy.REPO_ROOT = tmp_path
        (tmp_path / "BUGS.md").write_text(
            "## [BUG-demo]\n"
            "- Status: squashed\n"
            "- Regression test: not a formal test — validated by crash absence\n",
            encoding="utf-8",
        )
        failures = check_repo_policy.check_bugs_regression_refs()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert failures == ["[BUG-demo]: squashed bug must name a regression test."]


def test_check_bugs_regression_refs_skips_wont_fix(tmp_path: Path) -> None:
    """Won't-fix bugs are exempt from regression test requirements."""
    original_root = check_repo_policy.REPO_ROOT
    try:
        check_repo_policy.REPO_ROOT = tmp_path
        (tmp_path / "BUGS.md").write_text(
            "## [BUG-demo]\n"
            "- Status: won't fix\n"
            "- Regression test: n/a (component removed)\n",
            encoding="utf-8",
        )
        failures = check_repo_policy.check_bugs_regression_refs()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert failures == []


def test_required_docs_does_not_include_bugs() -> None:
    """BUGS.md is being consolidated into HISTORY.md and must not be required."""
    assert "BUGS.md" not in check_repo_policy.REQUIRED_DOCS


def test_check_bugs_regression_refs_scans_history_md(tmp_path: Path) -> None:
    """HISTORY.md bug entries (### [BUG-) are validated like BUGS.md entries."""
    original_root = check_repo_policy.REPO_ROOT
    try:
        check_repo_policy.REPO_ROOT = tmp_path
        (tmp_path / "HISTORY.md").write_text(
            "# History\n\n"
            "## 2026-03-29\n\n"
            "### [BUG-demo]\n"
            "- Status: squashed\n"
            "- Regression test: tests/test_demo.py::test_demo\n",
            encoding="utf-8",
        )
        failures = check_repo_policy.check_bugs_regression_refs()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert failures == []


def test_check_bugs_regression_refs_history_md_rejects_pending(tmp_path: Path) -> None:
    """A squashed bug in HISTORY.md with a pending regression test is rejected."""
    original_root = check_repo_policy.REPO_ROOT
    try:
        check_repo_policy.REPO_ROOT = tmp_path
        (tmp_path / "HISTORY.md").write_text(
            "# History\n\n"
            "## 2026-03-29\n\n"
            "### [BUG-demo]\n"
            "- Status: squashed\n"
            "- Regression test: pending\n",
            encoding="utf-8",
        )
        failures = check_repo_policy.check_bugs_regression_refs()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert failures == ["[BUG-demo]: squashed bug must name a regression test."]


def test_check_bugs_regression_refs_history_md_skips_non_bug_h3(
    tmp_path: Path,
) -> None:
    """Non-bug h3 sections in HISTORY.md are not validated as bug entries."""
    original_root = check_repo_policy.REPO_ROOT
    try:
        check_repo_policy.REPO_ROOT = tmp_path
        (tmp_path / "HISTORY.md").write_text(
            "# History\n\n## 2026-03-29\n\n### Added\n- Some new feature\n",
            encoding="utf-8",
        )
        failures = check_repo_policy.check_bugs_regression_refs()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert failures == []


def _write_daemon_contract_fixture(root: Path) -> None:
    (root / "scarecrow").mkdir()
    (root / "scripts").mkdir()
    (root / "examples").mkdir()
    (root / "scarecrow" / "transcriber.py").write_text(
        "from speech_stack import client\n"
        "def warm():\n    return client.stt_pcm(b'')\n"
        "def transcribe():\n    return client.stt_pcm(b'')\n",
        encoding="utf-8",
    )
    (root / "scripts" / "launch.sh").write_text(
        'SCRIPT_DIR="${0:A:h}"\n'
        'REPO_ROOT="${SCRIPT_DIR:h}"\n'
        'exec "$REPO_ROOT/.venv/bin/python" -m scarecrow "$@"\n',
        encoding="utf-8",
    )
    (root / "examples" / "scarecrow-iterm-profile.json").write_text(
        json.dumps(
            {
                "Profiles": [
                    {
                        "Name": "Scarecrow",
                        "Command": (
                            "cd repo && scripts/launch.sh --help; rc=$?; exit $rc"
                        ),
                    }
                ]
            }
        ),
        encoding="utf-8",
    )


def test_check_daemon_launch_contract_accepts_current_shape(tmp_path: Path) -> None:
    original_root = check_repo_policy.REPO_ROOT
    try:
        _write_daemon_contract_fixture(tmp_path)
        check_repo_policy.REPO_ROOT = tmp_path
        failures = check_repo_policy.check_daemon_launch_contract()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert failures == []


@pytest.mark.parametrize(
    ("path", "replacement", "expected"),
    [
        ("scarecrow/transcriber.py", "SCARECROW_STT_BACKEND", "SCARECROW_STT_BACKEND"),
        ("scarecrow/transcriber.py", "client = None", "nullable speech-stack client"),
        (
            "scarecrow/transcriber.py",
            "client: object | None = None",
            "nullable speech-stack client",
        ),
        (
            "scripts/launch.sh",
            "exec .venv/bin/scarecrow",
            "repository .venv Python",
        ),
        (
            "examples/scarecrow-iterm-profile.json",
            "direct-entrypoint",
            "valid Command field",
        ),
    ],
)
def test_check_daemon_launch_contract_rejects_mutations(
    tmp_path: Path, path: str, replacement: str, expected: str
) -> None:
    original_root = check_repo_policy.REPO_ROOT
    try:
        _write_daemon_contract_fixture(tmp_path)
        (tmp_path / path).write_text(replacement, encoding="utf-8")
        check_repo_policy.REPO_ROOT = tmp_path
        failures = check_repo_policy.check_daemon_launch_contract()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert any(expected in failure for failure in failures)


def test_check_daemon_launch_contract_rejects_multiline_guarded_import(
    tmp_path: Path,
) -> None:
    original_root = check_repo_policy.REPO_ROOT
    try:
        _write_daemon_contract_fixture(tmp_path)
        (tmp_path / "scarecrow" / "transcriber.py").write_text(
            "try:\n"
            "    from speech_stack import client\n"
            "except ImportError:\n"
            "    raise RuntimeError('speech daemon required')\n"
            "def warm():\n    return client.stt_pcm(b'')\n"
            "def transcribe():\n    return client.stt_pcm(b'')\n",
            encoding="utf-8",
        )
        check_repo_policy.REPO_ROOT = tmp_path
        failures = check_repo_policy.check_daemon_launch_contract()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert any("unconditionally" in failure for failure in failures)
    assert any("must not guard" in failure for failure in failures)


def test_check_daemon_launch_contract_rejects_aliased_client_import(
    tmp_path: Path,
) -> None:
    original_root = check_repo_policy.REPO_ROOT
    try:
        _write_daemon_contract_fixture(tmp_path)
        (tmp_path / "scarecrow" / "transcriber.py").write_text(
            "from speech_stack import client as daemon_client\n"
            "def warm():\n    return daemon_client.stt_pcm(b'')\n"
            "def transcribe():\n    return daemon_client.stt_pcm(b'')\n",
            encoding="utf-8",
        )
        check_repo_policy.REPO_ROOT = tmp_path
        failures = check_repo_policy.check_daemon_launch_contract()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert any("must not alias" in failure for failure in failures)


def test_check_daemon_launch_contract_ignores_comment_only_launcher_match(
    tmp_path: Path,
) -> None:
    original_root = check_repo_policy.REPO_ROOT
    try:
        _write_daemon_contract_fixture(tmp_path)
        (tmp_path / "scripts" / "launch.sh").write_text(
            '# exec "$REPO_ROOT/.venv/bin/python" -m scarecrow "$@"\n',
            encoding="utf-8",
        )
        check_repo_policy.REPO_ROOT = tmp_path
        failures = check_repo_policy.check_daemon_launch_contract()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert any("repository .venv Python" in failure for failure in failures)


def test_check_daemon_launch_contract_rejects_profile_without_command(
    tmp_path: Path,
) -> None:
    original_root = check_repo_policy.REPO_ROOT
    try:
        _write_daemon_contract_fixture(tmp_path)
        (tmp_path / "examples" / "scarecrow-iterm-profile.json").write_text(
            json.dumps({"Profiles": [{"Name": "Scarecrow", "Command": "wrong"}]}),
            encoding="utf-8",
        )
        check_repo_policy.REPO_ROOT = tmp_path
        failures = check_repo_policy.check_daemon_launch_contract()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert any("scripts/launch.sh" in failure for failure in failures)


def test_check_daemon_launch_contract_rejects_stale_direct_profile_command(
    tmp_path: Path,
) -> None:
    original_root = check_repo_policy.REPO_ROOT
    try:
        _write_daemon_contract_fixture(tmp_path)
        (tmp_path / "examples" / "scarecrow-iterm-profile.json").write_text(
            json.dumps(
                {
                    "Profiles": [
                        {
                            "Name": "Scarecrow",
                            "Command": (
                                "echo '&& scripts/launch.sh; rc=$?'; "
                                ".venv/bin/scarecrow; rc=$?"
                            ),
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        check_repo_policy.REPO_ROOT = tmp_path
        failures = check_repo_policy.check_daemon_launch_contract()
    finally:
        check_repo_policy.REPO_ROOT = original_root

    assert any("must not bypass" in failure for failure in failures)

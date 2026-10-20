"""The native Mac lane must not leak test keys into the app's defaults domain.

Every run uses a fake ``defaults`` on ``PATH`` (the only entry in ``PATH`` for
the in-process tests), so nothing here can read or edit the real
``com.zerodelta.scarecrow.mac`` domain.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import clean_leaked_test_defaults as clean
from scripts import native_defaults_guard as guard
from tests._native_defaults_fake import (
    DOMAIN,
    call_sequence,
    defaults_calls,
    fake_defaults_env,
    install_fake_defaults,
)
from tests.test_native_mvp_gate_cache import _entries, _run, _tree

ROOT = Path(__file__).resolve().parents[1]
UUID_A = "3F2504E0-4F89-11D3-9A0C-0305E82C3301"
UUID_B = "9b2e7c1a-0d44-4f6e-8a51-c2d3e4f50617"
LEAKED_A = f"com.zerodelta.scarecrow.tests.{UUID_A}.install-generation"
LEAKED_B = f"com.zerodelta.scarecrow.tests.{UUID_B}.install-generation"
KEPT = {
    "com.zerodelta.scarecrow.tests.x": "kept: not a generation key",
    f"com.zerodelta.scarecrow.tests.{UUID_A}.other": "kept: wrong suffix",
    f"com.zerodelta.scarecrow.tests.{UUID_A[:-1]}.install-generation": "kept: short id",
    "com.zerodelta.scarecrow.mac.nearby.xctest.install-generation": "kept: app key",
    "recordingsPath": "/synthetic/recordings",
}
LEAKED = {LEAKED_A: "g1", LEAKED_B: "g2"}


@pytest.fixture
def fake(tmp_path, monkeypatch):
    """Install the fake as the only ``defaults`` on ``PATH``; return its root."""
    install_fake_defaults(tmp_path / "bin")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    for name, value in fake_defaults_env(tmp_path, {**LEAKED, **KEPT}).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("FAKE_DEFAULTS_BACKUP_DIR", str(tmp_path / "backups"))
    return tmp_path


def _state(root: Path) -> dict[str, str]:
    return json.loads((root / "defaults-state.json").read_text(encoding="utf-8"))


def _argv(root: Path) -> list[list[str]]:
    return [call["argv"] for call in defaults_calls(root)]


def test_count_test_keys_counts_only_the_test_prefix(fake) -> None:
    assert guard.count_test_keys() == 2 + 3  # every key under the prefix, even odd ones
    assert _argv(fake) == [["export", DOMAIN, "-"]]


@pytest.mark.parametrize("mode", ["fail", "garbage"])
def test_unreadable_domain_fails_the_guard_instead_of_passing(
    fake, monkeypatch, mode
) -> None:
    monkeypatch.setenv("FAKE_DEFAULTS_EXPORT_MODE", mode)
    with pytest.raises(SystemExit, match="defaults guard"):
        guard.count_test_keys()


def test_missing_defaults_command_fails_the_guard(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(SystemExit, match="defaults guard"):
        guard.count_test_keys()


def test_a_rising_test_key_count_fails_with_the_delta(fake, capsys) -> None:
    state = fake / "defaults-state.json"
    state.write_text(json.dumps({LEAKED_A: "g1", LEAKED_B: "g2"}), encoding="utf-8")
    before = guard.count_test_keys()
    assert before == 2
    assert guard.require_no_new_test_keys(before) == 0
    assert "no new test keys" in capsys.readouterr().err

    state.write_text(
        json.dumps(
            {LEAKED_A: "g1", LEAKED_B: "g2", "com.zerodelta.scarecrow.tests.c": 1}
        )
    )
    with pytest.raises(guard.DefaultsGuardError, match=r"delta=1 \(2 -> 3\)"):
        guard.require_no_new_test_keys(before)

    state.write_text(json.dumps({LEAKED_A: "g1"}), encoding="utf-8")
    assert guard.require_no_new_test_keys(before) == -1


@pytest.mark.parametrize(
    ("snapshots", "passes"),
    [
        ([["a", "b"], ["a", "b", "c"]], False),
        ([["a", "b"], ["a", "b"]], True),
    ],
    ids=["count rises from 2 to 3", "count unchanged"],
)
def test_mac_lane_fails_on_a_rising_count_and_passes_when_unchanged(
    tmp_path, snapshots, passes
) -> None:
    gate, xcode_log, env = _tree(tmp_path / "lane")
    sequence = tmp_path / "lane" / "snapshots.json"
    prefixed = [
        [f"com.zerodelta.scarecrow.tests.{name}" for name in names]
        for names in snapshots
    ]
    sequence.write_text(json.dumps(prefixed), encoding="utf-8")
    env["FAKE_DEFAULTS_SEQUENCE"] = str(sequence)

    result = _run(gate, env, "mac")

    assert any(row["result"] for row in _entries(xcode_log)), (
        "the Mac test lane must run first"
    )
    if passes:
        assert result.returncode == 0, result.stderr
        assert "defaults guard: no new test keys" in result.stderr
    else:
        assert result.returncode != 0
        assert "delta=1 (2 -> 3)" in result.stderr
    exports = [argv for argv in _argv(tmp_path / "lane") if argv[0] == "export"]
    assert exports == [["export", DOMAIN, "-"]] * 2
    # The before-count precedes the Xcode test run and the after-count follows it.
    assert call_sequence(tmp_path / "lane") == ["export", "xcodebuild-test", "export"]


def test_failed_mac_lane_still_reports_a_leaked_key_and_keeps_its_own_error(
    tmp_path,
) -> None:
    gate, _log, env = _tree(tmp_path / "lane")
    sequence = tmp_path / "lane" / "snapshots.json"
    keys = [f"{guard.TEST_KEY_PREFIX}{name}" for name in ("a", "b", "c")]
    sequence.write_text(json.dumps([keys[:2], keys]), encoding="utf-8")
    env["FAKE_DEFAULTS_SEQUENCE"] = str(sequence)
    env["FAKE_XCODE_FAIL"] = "1"

    result = _run(gate, env, "mac")

    assert result.returncode != 0
    assert "delta=1 (2 -> 3)" in result.stderr, "the leak went unreported"
    last = result.stderr.rstrip().splitlines()[-1]
    assert "COMMAND_FAILED exit=7" in last, "the leak report replaced the lane error"
    exports = [argv for argv in _argv(tmp_path / "lane") if argv[0] == "export"]
    assert exports == [["export", DOMAIN, "-"]] * 2
    assert call_sequence(tmp_path / "lane") == ["export", "xcodebuild-test", "export"]


def _leak_one_key(root: Path) -> None:
    state = {**_state(root), f"{guard.TEST_KEY_PREFIX}new": 1}
    (root / "defaults-state.json").write_text(json.dumps(state), encoding="utf-8")


def test_context_fails_a_clean_body_that_leaked(fake) -> None:
    with (
        pytest.raises(guard.DefaultsGuardError, match=r"delta=1 \(5 -> 6\)"),
        guard.no_new_test_keys(),
    ):
        _leak_one_key(fake)


def test_context_reports_a_leak_without_masking_the_body_failure(fake, capsys) -> None:
    with (
        pytest.raises(RuntimeError, match="lane failed"),
        guard.no_new_test_keys(),
    ):
        _leak_one_key(fake)
        raise RuntimeError("lane failed")

    assert "delta=1 (5 -> 6)" in capsys.readouterr().err


def test_context_survives_an_unreadable_domain_after_a_body_failure(
    fake, monkeypatch, capsys
) -> None:
    with (
        pytest.raises(RuntimeError, match="lane failed"),
        guard.no_new_test_keys(),
    ):
        monkeypatch.setenv("FAKE_DEFAULTS_EXPORT_MODE", "fail")
        raise RuntimeError("lane failed")

    assert "defaults guard" in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["shared", "ios"])
def test_lanes_without_the_app_host_never_read_the_defaults(tmp_path, mode) -> None:
    gate, _log, env = _tree(tmp_path / "other")
    assert _run(gate, env, mode).returncode == 0
    assert defaults_calls(tmp_path / "other") == []


def test_dry_run_prints_the_count_and_deletes_nothing(fake, capsys) -> None:
    before = _state(fake)

    assert clean.main([]) == 0

    assert capsys.readouterr().out.startswith("2 leaked test keys")
    assert _state(fake) == before
    assert _argv(fake) == [["export", DOMAIN, "-"]]
    assert not (fake / "backups").exists()


def test_apply_backs_up_first_then_deletes_only_matching_keys(fake, capsys) -> None:
    original = _state(fake)

    assert clean.main(["--apply", "--backup-dir", str(fake / "backups")]) == 0

    backups = list((fake / "backups").glob("defaults-backup-*.plist"))
    assert len(backups) == 1
    assert re.fullmatch(r"defaults-backup-\d{8}T\d{6}Z\.plist", backups[0].name)
    assert plistlib.loads(backups[0].read_bytes()) == original
    assert oct(backups[0].stat().st_mode & 0o777) == "0o600"
    calls = defaults_calls(fake)
    deletes = [call for call in calls if call["argv"][0] == "delete"]
    assert sorted(call["argv"][2] for call in deletes) == sorted([LEAKED_A, LEAKED_B])
    assert calls[0]["argv"][0] == "export"
    assert all(call["backup_present"] for call in deletes), (
        "the backup precedes every delete"
    )
    assert all(call["argv"][1] == DOMAIN for call in calls)
    assert _state(fake) == KEPT
    assert "deleted 2 leaked test keys; 0 remain" in capsys.readouterr().out


def test_apply_writes_its_backup_under_logs_by_default(fake, monkeypatch) -> None:
    monkeypatch.setattr(clean, "ROOT", fake / "repo")
    assert clean.main(["--apply"]) == 0
    assert len(list((fake / "repo" / ".logs").glob("defaults-backup-*.plist"))) == 1


def test_apply_deletes_nothing_when_the_export_fails(fake, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_DEFAULTS_EXPORT_MODE", "fail")
    with pytest.raises(SystemExit, match="defaults guard"):
        clean.main(["--apply", "--backup-dir", str(fake / "backups")])
    assert _state(fake) == {**LEAKED, **KEPT}
    assert all(argv[0] == "export" for argv in _argv(fake))
    assert not (fake / "backups").exists()


def test_apply_reports_a_failed_delete_and_still_removes_the_rest(
    fake, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("FAKE_DEFAULTS_DELETE_FAIL", LEAKED_A)

    assert clean.main(["--apply", "--backup-dir", str(fake / "backups")]) == 1

    assert _state(fake) == {LEAKED_A: "g1", **KEPT}
    assert "deleted 1 leaked test keys; 1 remain" in capsys.readouterr().out


def test_apply_with_nothing_leaked_writes_no_backup(fake, capsys) -> None:
    (fake / "defaults-state.json").write_text(json.dumps(KEPT), encoding="utf-8")

    assert clean.main(["--apply", "--backup-dir", str(fake / "backups")]) == 0

    assert "nothing to delete" in capsys.readouterr().out
    assert not (fake / "backups").exists()
    assert _argv(fake) == [["export", DOMAIN, "-"]]


def test_cleanup_runs_as_a_plain_script(fake) -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "clean_leaked_test_defaults.py")],
        env={**os.environ, "PATH": str(fake / "bin")},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("2 leaked test keys")


STANDARD_DEFAULTS = re.compile(r"\bdefaults\s*:\s*(?:UserDefaults\s*)?\.\s*standard\b")


def unisolated_keychains(source: str) -> list[str]:
    """Return each ``ScarecrowNearbyKeychain(...)`` call that can reach the app domain.

    A call leaks an install-generation key when it omits ``defaults:`` or passes
    the standard defaults (``.standard`` / ``UserDefaults.standard``).
    """
    calls = []
    for match in re.finditer(r"ScarecrowNearbyKeychain\(", source):
        depth, end = 0, match.end() - 1
        while end < len(source):
            depth += {"(": 1, ")": -1}.get(source[end], 0)
            if depth == 0:
                break
            end += 1
        call = source[match.start() : end + 1]
        if "defaults:" not in call or STANDARD_DEFAULTS.search(call):
            calls.append(call)
    return calls


def test_native_tests_isolate_their_defaults() -> None:
    """Static guard for the leaks the Mac host cannot show without a lane run."""
    for path in sorted((ROOT / "native").glob("*Tests/*.swift")):
        source = path.read_text(encoding="utf-8")
        assert not (leaks := unisolated_keychains(source)), (
            f"{path.name}: a ScarecrowNearbyKeychain on the standard defaults "
            f"leaks an install-generation key: {leaks[0][:90]!r}"
        )
        suites = source.count("UserDefaults(suiteName:")
        # ScarecrowTestSuite.remove also deletes the plist the suite created.
        removals = source.count("removePersistentDomain(") + source.count(
            "ScarecrowTestSuite.remove("
        )
        assert removals >= suites, (
            f"{path.name}: {suites} suites but {removals} removals"
        )


@pytest.mark.parametrize(
    "call",
    [
        'ScarecrowNearbyKeychain(service: "s")',
        'ScarecrowNearbyKeychain(service: "s", defaults: .standard)',
        'ScarecrowNearbyKeychain(service: "s", defaults: UserDefaults.standard)',
        'ScarecrowNearbyKeychain(service: "s", defaults:\n UserDefaults . standard)',
    ],
    ids=["no defaults", ".standard", "UserDefaults.standard", "spaced standard"],
)
def test_isolation_check_rejects_unisolated_keychains(call: str) -> None:
    assert unisolated_keychains(f"let k = {call}\n") == [call]


def test_isolation_check_accepts_suite_backed_keychains() -> None:
    source = (
        'let a = ScarecrowNearbyKeychain(service: "\\(UUID().uuidString)",'
        " defaults: defaults)\n"
        "let b = ScarecrowNearbyKeychain(service: name, defaults: suiteDefaults,"
        " useVolatileStore: true)\n"
    )
    assert unisolated_keychains(source) == []

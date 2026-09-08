"""Behavior tests for the automatic native-Mac deployment wrapper."""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "build_install_mac_app.sh"


def executable(path: Path, body: str) -> Path:
    """Write one isolated fake command."""
    path.write_text("#!/usr/bin/env bash\nset -Eeuo pipefail\n" + body)
    path.chmod(0o755)
    return path


def environment(
    tmp_path: Path, *, build_exit: int = 0, install_exit: int = 0
) -> dict[str, str]:
    """Return fake build/install/open commands with a shared order log."""
    log = tmp_path / "calls.log"
    fake_build = executable(
        tmp_path / "xcodebuild",
        f"""
printf 'build\\n' >> {log!s}
printf '%s\\n' "$*" >> {tmp_path / "build-args.log"!s}
for value in "$@"; do
  case "$value" in CONFIGURATION_BUILD_DIR=*) output="${{value#*=}}";; esac
done
if (({build_exit} == 0)); then mkdir -p "$output/ScarecrowMac.app"; fi
exit {build_exit}
""",
    )
    fake_install = executable(
        tmp_path / "installer",
        f"""
printf 'install %s\\n' "$*" >> {log!s}
[[ -d "$2" ]]
[[ "${{SCARECROW_PRIVATE_TMP_ROOT}}" == */.skip-private-tmp ]]
exit {install_exit}
""",
    )
    fake_open = executable(
        tmp_path / "open",
        f"printf 'open %s\\n' \"$*\" >> {log!s}\n",
    )
    return {
        **os.environ,
        "SCARECROW_XCODEBUILD": str(fake_build),
        "SCARECROW_MAC_INSTALLER": str(fake_install),
        "SCARECROW_OPEN": str(fake_open),
        "SCARECROW_MAC_TEMP_PARENT": str(tmp_path),
    }


def run_wrapper(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    """Run the wrapper without touching the host app."""
    return subprocess.run(
        [str(SCRIPT), *args],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def assert_clean(tmp_path: Path) -> None:
    """The wrapper must remove every unique candidate root."""
    assert not list(tmp_path.glob("scarecrow-mac-install.*"))


def test_happy_path_builds_installs_then_launches_and_cleans(tmp_path: Path) -> None:
    result = run_wrapper(environment(tmp_path))

    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls.log").read_text().splitlines()
    assert calls[0] == "build"
    assert calls[1].startswith("install --candidate ")
    assert calls[1].endswith("/ScarecrowMac.app --replace")
    assert calls[2] == "open -b com.zerodelta.scarecrow.mac"
    assert "mac-deploy.complete" in result.stderr
    assert_clean(tmp_path)


def test_debug_launch_forwards_the_environment_to_the_gui_app(
    tmp_path: Path,
) -> None:
    """A Dock-equivalent launch is the only launch worth debugging.

    The bridge takes its debug flag from the environment because a GUI launch
    has no command line, so an attended --debug session that ran the binary by
    path would be testing a launch the user never performs.
    """
    env = environment(tmp_path)
    env["SCARECROW_DEBUG"] = "1"

    result = run_wrapper(env)

    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "calls.log").read_text().splitlines()
    assert calls[2] == ("open -b com.zerodelta.scarecrow.mac --env SCARECROW_DEBUG=1")


def test_build_failure_prevents_install_and_launch(tmp_path: Path) -> None:
    result = run_wrapper(environment(tmp_path, build_exit=7))

    assert result.returncode == 7
    assert (tmp_path / "calls.log").read_text().splitlines() == ["build"]
    assert_clean(tmp_path)


def test_install_failure_prevents_launch_and_cleans(tmp_path: Path) -> None:
    result = run_wrapper(environment(tmp_path, install_exit=9))

    assert result.returncode == 9
    calls = (tmp_path / "calls.log").read_text().splitlines()
    assert calls[0] == "build"
    assert calls[1].startswith("install --candidate ")
    assert len(calls) == 2
    assert_clean(tmp_path)


def test_rejects_arguments_before_side_effects(tmp_path: Path) -> None:
    result = run_wrapper(environment(tmp_path), "--replace")

    assert result.returncode == 2
    assert not (tmp_path / "calls.log").exists()
    assert_clean(tmp_path)


def test_missing_dependency_fails_before_side_effects(tmp_path: Path) -> None:
    env = environment(tmp_path)
    env["SCARECROW_XCODEBUILD"] = str(tmp_path / "missing-xcodebuild")
    result = run_wrapper(env)

    assert result.returncode == 1
    assert "dependency is not executable" in result.stderr
    assert not (tmp_path / "calls.log").exists()
    assert_clean(tmp_path)


# Source roots Xcode compiles by directory listing rather than from an explicit
# file list, so an untracked file in one is built without making git dirty.
_SYNCHRONIZED_MAC_ROOTS = ("native/ScarecrowMac", "native/ScarecrowShared")


def _expected_stamp() -> str:
    """Recompute the stamp exactly as scripts/build_install_mac_app.sh does."""
    described = subprocess.run(
        ["git", "describe", "--always", "--long", "--dirty"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()
    untracked = subprocess.run(
        [
            *["git", "ls-files", "--others", "--exclude-standard", "--"],
            *_SYNCHRONIZED_MAC_ROOTS,
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()
    return f"{described}+untracked" if untracked else described


def test_build_passes_a_git_describe_stamp_to_xcodebuild(tmp_path: Path) -> None:
    """The stamp must reach xcodebuild, which seals it into the signed plist."""
    expected = _expected_stamp()

    result = run_wrapper(environment(tmp_path))

    assert result.returncode == 0, result.stderr
    args = (tmp_path / "build-args.log").read_text()
    assert f"SCARECROW_BUILD_STAMP={expected}" in args
    assert f"mac-deploy.build stamp={expected}" in result.stderr


def test_build_keeps_its_build_directories_inside_the_candidate_root(
    tmp_path: Path,
) -> None:
    """Intermediates must die with the candidate root, not outlive it.

    Left at their defaults they land under the shared
    ``~/Library/Developer/Xcode/DerivedData``, which xcodebuild keys on the
    project's absolute path, so every copy of this tree a harness builds from
    leaves a permanent entry naming a directory that no longer exists.

    ``-derivedDataPath`` would say this in one flag, but xcodebuild rejects it on
    a ``-target`` build with no ``-scheme``; the build settings are accepted
    everywhere. ``tests/test_xcodebuild_derived_data_policy.py`` holds the rule
    for every script, this holds the wrapper to the paths it actually passes.
    """
    result = run_wrapper(environment(tmp_path))

    assert result.returncode == 0, result.stderr
    args = (tmp_path / "build-args.log").read_text()
    candidate_root = next(
        value.removeprefix("CONFIGURATION_BUILD_DIR=")
        for value in args.split()
        if value.startswith("CONFIGURATION_BUILD_DIR=")
    )
    for setting in ("OBJROOT", "SYMROOT", "SHARED_PRECOMPS_DIR"):
        assert f"{setting}={candidate_root}/BuildRoot/" in args
    # The wrapper removes the candidate root on exit, which is the whole point.
    assert not Path(candidate_root).exists()


def test_stamp_is_long_and_accounts_for_untracked_synchronized_sources() -> None:
    """Two ways a stamp can name a build it did not come from.

    Asserted against the script text rather than by behaviour: the script
    derives its repository from ``BASH_SOURCE``, so it always describes this
    checkout, and the only behavioural test available would have to create an
    untracked file in the shared working tree.
    """
    script = (ROOT / "scripts/build_install_mac_app.sh").read_text(encoding="utf-8")

    # Without --long an exact tag stamps "v1.1" with no commit, so a moved tag
    # makes the installed revision unrecoverable.
    assert "describe --always --long --dirty" in script

    # --dirty ignores untracked files, and both these roots are compiled by
    # directory listing, so a new .swift in either ships under a clean stamp.
    assert "ls-files --others --exclude-standard" in script
    for root in _SYNCHRONIZED_MAC_ROOTS:
        assert root in script
    assert "+untracked" in script


def test_info_plist_and_project_carry_the_build_stamp_setting() -> None:
    """A renamed key or a missing default would stamp every build "unknown"."""
    plist = (ROOT / "native/ScarecrowMac-Info.plist").read_text(encoding="utf-8")
    assert "<key>ScarecrowBuildStamp</key>" in plist
    assert "$(SCARECROW_BUILD_STAMP)" in plist

    project = (ROOT / "native/ScarecrowMVP.xcodeproj/project.pbxproj").read_text(
        encoding="utf-8"
    )
    # Both Mac configurations, so an unstamped xcodebuild never leaves the
    # literal $(SCARECROW_BUILD_STAMP) token in a shipped bundle.
    assert project.count("SCARECROW_BUILD_STAMP = unknown;") == 2

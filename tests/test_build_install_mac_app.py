"""Behavior tests for the automatic native-Mac deployment wrapper."""

import concurrent.futures
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "build_install_mac_app.sh"


def executable(path: Path, body: str) -> Path:
    """Write one isolated fake command."""
    path.write_text("#!/usr/bin/env bash\nset -Eeuo pipefail\n" + body)
    path.chmod(0o755)
    return path


PACKAGE = "9.9.9"


def write_version_metadata(checkout: Path, *, runtime: str = PACKAGE) -> None:
    """Tied package, runtime and CHANGELOG versions for the synthetic checkout."""
    (checkout / "pyproject.toml").write_text(
        f'[project]\nname = "scarecrow"\nversion = "{PACKAGE}"\n'
    )
    (checkout / "scarecrow").mkdir(exist_ok=True)
    (checkout / "scarecrow/__init__.py").write_text(f'__version__ = "{runtime}"\n')
    (checkout / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [Unreleased]\n\n## [{PACKAGE}] - 2026-01-01\n"
        "\n### Added\n- Mac 0.3.1 ships.\n"
    )


def GUARD_ENV(tmp_path: Path) -> dict[str, str]:  # noqa: N802
    """Guard inputs: a stub verdict and a shim path containing a space."""
    return {
        "SCARECROW_INSTALL_PYTHON": "/bin/bash",
        "SCARECROW_BRIDGE_SHIM_PATH": str(tmp_path / "Application Support/shim"),
    }


def environment(
    tmp_path: Path, *, build_exit: int = 0, install_exit: int = 0
) -> dict[str, str]:
    """Return fake build/install/open commands with a shared order log."""
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    wrapper = checkout / "scripts" / "build_install_mac_app.sh"
    wrapper.write_text(SCRIPT.read_text())
    wrapper.chmod(0o755)
    cache = checkout / ".build" / "native-ui-derived-data"
    cache.mkdir(parents=True)
    (cache / "retained-sentinel").write_text("existing cache")
    build_num_script = ROOT / "scripts" / "mac_build_number.py"
    (checkout / "scripts" / "mac_build_number.py").write_text(
        build_num_script.read_text(encoding="utf-8"), encoding="utf-8"
    )
    project = checkout / "native/ScarecrowMVP.xcodeproj/project.pbxproj"
    project.parent.mkdir(parents=True)
    project.write_text(
        "/* Mac Debug */ = {CURRENT_PROJECT_VERSION = 1; MARKETING_VERSION = 0.3.1;};\n"
        "/* Mac Release */ = {CURRENT_PROJECT_VERSION = 1; "
        "MARKETING_VERSION = 0.3.1;};\n"
    )
    write_version_metadata(checkout)
    (checkout / "scripts/lib").mkdir()
    for name in ("lib/app_identity.sh", "check_versions.py"):
        shutil.copy2(ROOT / "scripts" / name, checkout / "scripts" / name)
    # The real guard is covered by tests/test_mac_installer_guards.py; here it
    # is a stub so these tests control its verdict.
    executable(
        checkout / "scripts/active_recordings.py",
        'printf \'%s\' "${FAKE_ACTIVE_OUTPUT:-}"\nexit "${FAKE_ACTIVE_EXIT:-0}"\n',
    )
    git_env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    real_git = shutil.which(
        "git", path="/opt/homebrew/bin:/usr/local/bin:" + os.environ["PATH"]
    )
    assert real_git is not None
    for args in (
        ["init", "-q"],
        ["add", "scripts", "native", "pyproject.toml", "scarecrow", "CHANGELOG.md"],
        [
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "fixture",
        ],
    ):
        subprocess.run(
            [real_git, "-C", str(checkout), *args],
            env=git_env,
            check=True,
            capture_output=True,
        )
    fake_git = executable(
        tmp_path / "git",
        "export GIT_CONFIG_NOSYSTEM=1\nexport GIT_CONFIG_GLOBAL=/dev/null\n"
        f'exec "{real_git}" "$@"\n',
    )
    log = tmp_path / "calls.log"
    fake_build = executable(
        tmp_path / "xcodebuild",
        f"""
printf 'build\\n' >> {log!s}
printf '%s\\n' "$*" >> {tmp_path / "build-args.log"!s}
printf '%s\\n' "$@" >> {tmp_path / "build-argv.log"!s}
previous=''
for value in "$@"; do
  case "$value" in CONFIGURATION_BUILD_DIR=*) output="${{value#*=}}";; esac
  if [[ "$previous" == -derivedDataPath ]]; then cache="$value"; fi
  previous="$value"
done
[[ -f "$cache/retained-sentinel" ]]
printf 'reuse\\n' >> "$cache/build-receipts"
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
        **{key: value for key, value in os.environ.items() if key != "SCARECROW_DEBUG"},
        "SCARECROW_TEST_WRAPPER": str(wrapper),
        "PATH": str(fake_git.parent) + os.pathsep + os.environ["PATH"],
        "SCARECROW_XCODEBUILD": str(fake_build),
        "SCARECROW_MAC_INSTALLER": str(fake_install),
        "SCARECROW_OPEN": str(fake_open),
        "SCARECROW_MAC_TEMP_PARENT": str(tmp_path),
        "SCARECROW_APPLICATIONS_DIR": str(tmp_path / "Applications"),
        **GUARD_ENV(tmp_path),
    }


def run_wrapper(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    """Run the wrapper without touching the host app."""
    return subprocess.run(
        [env["SCARECROW_TEST_WRAPPER"], *args],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        input="",
        timeout=15,
    )


def environment_reuse(tmp_path: Path) -> dict[str, str]:
    """Reuse the same synthetic checkout and preexisting build cache."""
    return {
        **{key: value for key, value in os.environ.items() if key != "SCARECROW_DEBUG"},
        "SCARECROW_TEST_WRAPPER": str(
            tmp_path / "checkout/scripts/build_install_mac_app.sh"
        ),
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "SCARECROW_XCODEBUILD": str(tmp_path / "xcodebuild"),
        "SCARECROW_MAC_INSTALLER": str(tmp_path / "installer"),
        "SCARECROW_OPEN": str(tmp_path / "open"),
        "SCARECROW_MAC_TEMP_PARENT": str(tmp_path),
        "SCARECROW_APPLICATIONS_DIR": str(tmp_path / "Applications"),
        **GUARD_ENV(tmp_path),
    }


def assert_clean(tmp_path: Path) -> None:
    """The wrapper must remove every unique candidate root."""
    assert not list(tmp_path.glob("scarecrow-mac-install.*"))
    cache = tmp_path / "checkout" / ".build" / "native-ui-derived-data"
    assert (cache / "retained-sentinel").read_text() == "existing cache"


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


def _expected_stamp(checkout: Path) -> str:
    """Recompute the stamp exactly as scripts/build_install_mac_app.sh does."""
    git_env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "XDG_CONFIG_HOME": "/dev/null",
    }
    described = subprocess.run(
        ["git", "describe", "--always", "--long", "--dirty"],
        cwd=checkout,
        text=True,
        capture_output=True,
        check=True,
        env=git_env,
    ).stdout.strip()
    untracked = subprocess.run(
        [
            *["git", "ls-files", "--others", "--exclude-standard", "--"],
            *_SYNCHRONIZED_MAC_ROOTS,
        ],
        cwd=checkout,
        text=True,
        capture_output=True,
        check=True,
        env=git_env,
    ).stdout.strip()
    return f"{described}+untracked" if untracked else described


def test_build_passes_a_git_describe_stamp_to_xcodebuild(tmp_path: Path) -> None:
    """The stamp must reach xcodebuild, which seals it into the signed plist."""
    env = environment(tmp_path)
    expected = _expected_stamp(tmp_path / "checkout")

    result = run_wrapper(env)

    assert result.returncode == 0, result.stderr
    args = (tmp_path / "build-args.log").read_text()
    assert f"SCARECROW_BUILD_STAMP={expected}" in args
    assert f"mac-deploy.build stamp={expected}" in result.stderr


def test_build_keeps_its_build_directories_inside_the_candidate_root(
    tmp_path: Path,
) -> None:
    """The worktree cache survives while each candidate root is disposable."""
    result = run_wrapper(environment(tmp_path))

    assert result.returncode == 0, result.stderr
    args = (tmp_path / "build-args.log").read_text()
    candidate_root = next(
        value.removeprefix("CONFIGURATION_BUILD_DIR=")
        for value in args.split()
        if value.startswith("CONFIGURATION_BUILD_DIR=")
    )
    assert "-scheme ScarecrowMac" in args
    cache = tmp_path / "checkout" / ".build" / "native-ui-derived-data"
    assert f"-derivedDataPath {cache}" in args
    assert (cache / "build-receipts").read_text() == "reuse\n"
    second = run_wrapper({**environment_reuse(tmp_path)})
    assert second.returncode == 0, second.stderr
    assert (cache / "build-receipts").read_text() == "reuse\nreuse\n"
    # The wrapper removes the candidate root on exit, which is the whole point.
    assert not Path(candidate_root).exists()


def test_stamp_is_long_and_accounts_for_untracked_synchronized_sources() -> None:
    """Two ways a stamp can name a build it did not come from.

    Keep structural guards for long stamps and synchronized roots; the
    untracked-source branch also runs in an isolated behavior fixture below.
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
    assert "<key>CFBundleVersion</key>" in plist
    assert "<string>$(CURRENT_PROJECT_VERSION)</string>" in plist

    project = (ROOT / "native/ScarecrowMVP.xcodeproj/project.pbxproj").read_text(
        encoding="utf-8"
    )
    # Both Mac configurations, so an unstamped xcodebuild never leaves the
    # literal $(SCARECROW_BUILD_STAMP) token in a shipped bundle.
    assert project.count("SCARECROW_BUILD_STAMP = unknown;") == 2


def test_unavailable_temp_parent_fails_before_build(tmp_path: Path) -> None:
    env = environment(tmp_path)
    env["SCARECROW_MAC_TEMP_PARENT"] = str(tmp_path / "absent")
    result = run_wrapper(env)
    assert result.returncode == 1
    assert "temporary parent is unavailable" in result.stderr
    assert not (tmp_path / "calls.log").exists()
    assert_clean(tmp_path)


def test_existing_candidate_like_directory_is_not_removed(tmp_path: Path) -> None:
    env = environment(tmp_path)
    retained = tmp_path / "scarecrow-mac-install.existing"
    retained.mkdir()
    (retained / "sentinel").write_text("owner bytes")
    result = run_wrapper(env)
    assert result.returncode == 0, result.stderr
    assert (retained / "sentinel").read_text() == "owner bytes"
    assert list(tmp_path.glob("scarecrow-mac-install.*")) == [retained]


def test_build_passes_current_project_version_to_xcodebuild(tmp_path: Path) -> None:
    """The reserved numeric build override reaches xcodebuild before signing."""
    result = run_wrapper(environment(tmp_path))

    assert result.returncode == 0, result.stderr
    args = (tmp_path / "build-args.log").read_text()
    assert "CURRENT_PROJECT_VERSION=2" in args
    assert "mac-deploy.build number=2" in result.stderr


def test_successive_builds_increment_build_numbers(tmp_path: Path) -> None:
    """Successive builds monotonically increment the project build counter."""
    first = run_wrapper(environment(tmp_path))
    assert first.returncode == 0, first.stderr
    assert "CURRENT_PROJECT_VERSION=2" in (tmp_path / "build-args.log").read_text()

    second = run_wrapper(environment_reuse(tmp_path))
    assert second.returncode == 0, second.stderr
    second_args = (tmp_path / "build-args.log").read_text().splitlines()
    assert "CURRENT_PROJECT_VERSION=3" in second_args[-1]

    third = run_wrapper(environment_reuse(tmp_path))
    assert third.returncode == 0, third.stderr
    third_args = (tmp_path / "build-args.log").read_text().splitlines()
    assert "CURRENT_PROJECT_VERSION=4" in third_args[-1]


def test_concurrent_build_number_reservations_are_unique(tmp_path: Path) -> None:
    """Concurrent reservation requests must produce unique sequential integers."""
    checkout = tmp_path / "checkout"
    environment(tmp_path)
    worker_env = {
        **environment_reuse(tmp_path),
    }
    script_path = str(ROOT / "scripts" / "mac_build_number.py")

    def _run_worker(_: int) -> int:
        proc = subprocess.run(
            [sys.executable, script_path, "--repo-root", str(checkout)],
            capture_output=True,
            text=True,
            check=True,
            env=worker_env,
            timeout=30,
        )
        return int(proc.stdout.strip())

    count = 8
    with concurrent.futures.ThreadPoolExecutor(max_workers=count) as executor:
        results = list(executor.map(_run_worker, range(count)))

    assert len(results) == count
    assert len(set(results)) == count, f"Duplicates found: {results}"
    assert sorted(results) == list(range(2, 2 + count))


def test_failed_build_consumes_build_number(tmp_path: Path) -> None:
    """A failed build attempt consumes its number so subsequent builds advance."""
    failed = run_wrapper(environment(tmp_path, build_exit=7))
    assert failed.returncode == 7
    first_args = (tmp_path / "build-args.log").read_text()
    assert "CURRENT_PROJECT_VERSION=2" in first_args

    executable(
        tmp_path / "xcodebuild",
        f"""printf 'build\\n' >> {tmp_path / "calls.log"!s}
printf '%s\\n' "$*" >> {tmp_path / "build-args.log"!s}
previous=''
for value in "$@"; do
  case "$value" in CONFIGURATION_BUILD_DIR=*) output="${{value#*=}}";; esac
  if [[ "$previous" == -derivedDataPath ]]; then cache="$value"; fi
  previous="$value"
done
[[ -f "$cache/retained-sentinel" ]]
printf 'reuse\\n' >> "$cache/build-receipts"
mkdir -p "$output/ScarecrowMac.app"
exit 0
""",
    )

    succeeded = run_wrapper(environment_reuse(tmp_path))
    assert succeeded.returncode == 0, succeeded.stderr
    second_args = (tmp_path / "build-args.log").read_text().splitlines()
    assert "CURRENT_PROJECT_VERSION=3" in second_args[-1]


def test_corrupt_state_fails_before_build(tmp_path: Path) -> None:
    """Corrupt state causes early failure before any build side effects."""
    env = environment(tmp_path)
    state_file = tmp_path / "checkout/.build/mac_build_number"
    state_file.write_text("corrupted-not-an-int\n", encoding="utf-8")

    result = run_wrapper(env)
    assert result.returncode != 0
    assert "corrupt build state" in result.stderr
    assert "corrupted-not-an-int" not in result.stderr
    assert not (tmp_path / "calls.log").exists()
    assert state_file.read_text(encoding="utf-8") == "corrupted-not-an-int\n"
    assert_clean(tmp_path)


def test_unrequested_numeric_override_cannot_reuse_build_number(tmp_path: Path) -> None:
    """Old unrequested aliases cannot bypass the monotonic issuer."""
    env = environment(tmp_path)
    env["SCARECROW_MAC_BUILD_NUMBER"] = "1"

    result = run_wrapper(env)
    assert result.returncode == 0, result.stderr
    args = (tmp_path / "build-args.log").read_text()
    assert "CURRENT_PROJECT_VERSION=2" in args
    assert "mac-deploy.build number=2" in result.stderr

    next_res = run_wrapper(environment_reuse(tmp_path))
    assert next_res.returncode == 0, next_res.stderr
    next_args = (tmp_path / "build-args.log").read_text().splitlines()
    assert "CURRENT_PROJECT_VERSION=3" in next_args[-1]


def test_installed_and_both_declared_floors(tmp_path: Path) -> None:
    import plistlib

    env = environment(tmp_path)
    project = tmp_path / "checkout/native/ScarecrowMVP.xcodeproj/project.pbxproj"
    text = project.read_text()
    import re

    text = re.sub(
        r"(/\* Mac Release \*/ = \{[^}]*?CURRENT_PROJECT_VERSION = )1;",
        r"\g<1>5;",
        text,
    )
    project.write_text(text)
    result = run_wrapper(env)
    assert result.returncode == 0, result.stderr
    assert "CURRENT_PROJECT_VERSION=6" in (tmp_path / "build-args.log").read_text()
    info = tmp_path / "Applications/ScarecrowMac.app/Contents/Info.plist"
    info.parent.mkdir(parents=True)
    info.write_bytes(plistlib.dumps({"CFBundleVersion": "9"}))
    result = run_wrapper(env)
    assert result.returncode == 0, result.stderr
    assert "CURRENT_PROJECT_VERSION=10" in (tmp_path / "build-args.log").read_text()


def test_nonregular_state_and_linked_checkout_rejected(tmp_path: Path) -> None:
    env = environment(tmp_path)
    state = tmp_path / "checkout/.build/mac_build_number"
    state.symlink_to(tmp_path / "owner")
    result = run_wrapper(env)
    assert result.returncode != 0
    assert "corrupt build state" in result.stderr
    assert not (tmp_path / "calls.log").exists()
    state.unlink()
    git_dir = tmp_path / "checkout/.git"
    git_dir.rename(tmp_path / "saved-git")
    git_dir.write_text("gitdir: ../saved-git")
    result = run_wrapper(env)
    assert result.returncode != 0
    assert "unsupported noncanonical" in result.stderr
    assert not (tmp_path / "calls.log").exists()


def test_untracked_native_source_changes_stamp(tmp_path: Path) -> None:
    env = environment(tmp_path)
    source = tmp_path / "checkout/native/ScarecrowMac/Untracked.swift"
    source.parent.mkdir(parents=True)
    source.write_text("// synthetic untracked fixture")
    expected = _expected_stamp(tmp_path / "checkout")
    assert expected.endswith("+untracked")
    result = run_wrapper(env)
    assert result.returncode == 0, result.stderr
    assert (
        f"SCARECROW_BUILD_STAMP={expected}" in (tmp_path / "build-args.log").read_text()
    )


def test_build_names_the_launcher_shim_and_runtime_version(tmp_path: Path) -> None:
    """The plist gets a per-user shim, not this checkout, plus the runtime version.

    Each xcodebuild argument is logged on its own line, so a shim path with a
    space must arrive as one argument rather than being split.
    """
    result = run_wrapper(environment(tmp_path))

    assert result.returncode == 0, result.stderr
    argv = (tmp_path / "build-argv.log").read_text().splitlines()
    shim = tmp_path / "Application Support/shim"
    assert f"SCARECROW_BRIDGE_LAUNCHER={shim}" in argv
    assert f"SCARECROW_RUNTIME_VERSION={PACKAGE}" in argv
    assert f"mac-deploy.versions package={PACKAGE} mac=0.3.1" in result.stderr


def test_active_recording_stops_the_deploy_before_building(tmp_path: Path) -> None:
    env = environment(tmp_path)
    env["FAKE_ACTIVE_EXIT"] = "3"
    env["FAKE_ACTIVE_OUTPUT"] = "/r/2026-10-19_0900\trecording\n"

    result = run_wrapper(env)

    assert result.returncode == 1
    assert "a recording is active" in result.stderr
    assert "active=/r/2026-10-19_0900 state=recording" in result.stderr
    assert not (tmp_path / "calls.log").exists()
    assert_clean(tmp_path)


def test_unknown_recording_state_stops_the_deploy_before_building(
    tmp_path: Path,
) -> None:
    env = environment(tmp_path)
    env["FAKE_ACTIVE_EXIT"] = "1"

    result = run_wrapper(env)

    assert result.returncode == 1
    assert "cannot confirm that no recording is active" in result.stderr
    assert not (tmp_path / "calls.log").exists()


def test_untied_versions_stop_the_deploy_before_building(tmp_path: Path) -> None:
    env = environment(tmp_path)
    write_version_metadata(tmp_path / "checkout", runtime="9.9.8")

    result = run_wrapper(env)

    assert result.returncode == 1
    assert "pyproject 9.9.9 != scarecrow.__version__ 9.9.8" in result.stderr
    assert not (tmp_path / "calls.log").exists()

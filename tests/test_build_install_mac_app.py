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

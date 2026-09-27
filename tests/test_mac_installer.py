from __future__ import annotations

import os
import plistlib
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LIBRARY = ROOT / "scripts/lib/app_identity.sh"
INSTALLER = ROOT / "scripts/install_mac_app.sh"
BUNDLE_ID = "com.zerodelta.scarecrow.mac"
BUILD_STAMP_KEY = "ScarecrowBuildStamp"


def _cleanup_production_bundles(root: Path) -> None:
    for info_plist in list(root.rglob("Info.plist")):
        try:
            with info_plist.open("rb") as stream:
                identifier = plistlib.load(stream).get("CFBundleIdentifier")
        except (OSError, plistlib.InvalidFileException):
            continue
        if identifier == BUNDLE_ID:
            shutil.rmtree(info_plist.parent.parent, ignore_errors=True)


@pytest.fixture(autouse=True)
def _remove_planted_production_bundles(tmp_path: Path):
    yield
    _cleanup_production_bundles(tmp_path)


def _plant_bundle(
    path: Path, identifier: str = BUNDLE_ID, marker: str = "default"
) -> None:
    (path / "Contents/MacOS").mkdir(parents=True, exist_ok=True)
    (path / "Contents/MacOS/build-marker").write_text(marker, encoding="utf-8")
    with (path / "Contents/Info.plist").open("wb") as stream:
        plistlib.dump(
            {
                "CFBundleIdentifier": identifier,
                "CFBundleShortVersionString": "1.0",
            },
            stream,
        )


def _plant_quarantined_bundle(path: Path, *, marker: str, mtime: float) -> None:
    """Create a non-launchable recoverable app with a controlled mtime."""
    _plant_bundle(path, marker=marker)
    info = path / "Contents/Info.plist"
    info.rename(path / "Contents/Info.plist.scarecrow-disabled")
    os.utime(path, (mtime, mtime))


def _bash(
    script: str, *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/bash", "-c", script],
        cwd=ROOT,
        env={**os.environ, **(env or {})},
        text=True,
        capture_output=True,
        check=False,
    )


def _write_lsregister(path: Path) -> Path:
    path.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
state="${FAKE_LS_STATE:?}"
if [[ -n "${FAKE_LS_CALL_LOG:-}" ]]; then printf '%s\\n' "$*" >> "$FAKE_LS_CALL_LOG"; fi
case "$1" in
  -dump)
    while IFS= read -r app; do
      [[ -n "$app" ]] || continue
      printf '%s\\n' '--------------------'
      printf 'identifier: com.zerodelta.scarecrow.mac\\n'
      printf 'path: %s (0x1)\\n' "$app"
    done < "$state"
    ;;
  -u)
    if [[ "${FAKE_LS_KEEP_DUPLICATE:-0}" == 1 ]]; then
      exit 1
    fi
    grep -Fvx "$2" "$state" > "$state.next" || true
    mv "$state.next" "$state"
    ;;
  -f)
    grep -Fvx "$2" "$state" > "$state.next" || true
    printf '%s\\n' "$2" >> "$state.next"
    mv "$state.next" "$state"
    ;;
  -gc) ;;
  *) exit 2 ;;
esac
""",
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _write_tool_shims(bin_dir: Path) -> None:
    bin_dir.mkdir()
    (bin_dir / "codesign").write_text(
        "#!/usr/bin/env bash\n[[ ${FAKE_CODESIGN_FAIL:-0} != 1 ]]\n", encoding="utf-8"
    )
    (bin_dir / "ditto").write_text(
        '#!/usr/bin/env bash\nset -e\ncp -R "$1" "$2"\n', encoding="utf-8"
    )
    (bin_dir / "osascript").write_text(
        "#!/usr/bin/env bash\nexit 0\n", encoding="utf-8"
    )
    (bin_dir / "ps").write_text(
        "#!/usr/bin/env bash\n# Hermetic: report no live processes.\nexit 0\n",
        encoding="utf-8",
    )
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)


def _installer_env(
    tmp_path: Path, applications: Path, ls_state: Path
) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    _write_tool_shims(bin_dir)
    lsregister = _write_lsregister(tmp_path / "lsregister")
    return {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "SCARECROW_APPLICATIONS_DIR": str(applications),
        "SCARECROW_REPOSITORY_ROOT": str(tmp_path / "repo"),
        "SCARECROW_MAC_APP_QUARANTINE_DIR": str(
            tmp_path / "repo/.logs/mac-app-quarantine"
        ),
        "SCARECROW_DERIVED_DATA_ROOT": str(tmp_path / "DerivedData"),
        "SCARECROW_PRIVATE_TMP_ROOT": str(tmp_path / "private-tmp"),
        "SCARECROW_USER_TEMP_ROOT": str(tmp_path / "user-tmp"),
        "SCARECROW_LSREGISTER": str(lsregister),
        "FAKE_LS_STATE": str(ls_state),
        "FAKE_LS_CALL_LOG": str(tmp_path / "ls-call-log"),
    }


def test_quarantine_retains_recoverable_non_launchable_bundle(tmp_path: Path) -> None:
    quarantine = tmp_path / "repo/.logs/mac-app-quarantine"
    first = tmp_path / "one/ScarecrowMac.app"
    duplicate_name = tmp_path / "two/ScarecrowMac.app"
    _plant_bundle(first, marker="first")
    _plant_bundle(duplicate_name, marker="second")

    result = _bash(
        f'source "{LIBRARY}"; '
        f'scarecrow_move_bundle_to_quarantine "{first}" "{quarantine}"; '
        f'scarecrow_move_bundle_to_quarantine "{duplicate_name}" "{quarantine}"'
    )

    assert result.returncode == 0, result.stderr
    quarantined = sorted(quarantine.iterdir())
    assert len(quarantined) == 2
    assert all(
        item.name.endswith("-ScarecrowMac.scarecrow-bundle") for item in quarantined
    )
    assert all(".app" not in item.name for item in quarantined)
    assert all(not (item / "Contents/Info.plist").exists() for item in quarantined)
    assert all(
        (item / "Contents/Info.plist.scarecrow-disabled").is_file()
        for item in quarantined
    )


def test_quarantine_touch_failure_leaves_source_bundle_in_place(tmp_path: Path) -> None:
    source = tmp_path / "one/ScarecrowMac.app"
    quarantine = tmp_path / "quarantine"
    _plant_bundle(source)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_touch = bin_dir / "touch"
    fake_touch.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    fake_touch.chmod(0o755)

    result = _bash(
        f'source "{LIBRARY}"; scarecrow_move_bundle_to_quarantine '
        f'"{source}" "{quarantine}"',
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )

    assert result.returncode != 0
    assert (source / "Contents/Info.plist").is_file()
    assert not list(quarantine.glob("*.scarecrow-bundle*"))


def test_duplicate_prune_removes_first_temp_file_when_second_mktemp_fails(
    tmp_path: Path,
) -> None:
    build = tmp_path / "repo/build"
    keep = tmp_path / "Applications/ScarecrowMac.app"
    build.mkdir(parents=True)
    _plant_bundle(keep)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_mktemp = bin_dir / "mktemp"
    fake_mktemp.write_text(
        """#!/usr/bin/env bash
if [[ -e "$FAKE_MKTEMP_COUNT" ]]; then exit 71; fi
: > "$FAKE_MKTEMP_COUNT"
exec /usr/bin/mktemp "$@"
""",
        encoding="utf-8",
    )
    fake_mktemp.chmod(0o755)

    result = _bash(
        f'source "{LIBRARY}"; scarecrow_prune_duplicate_bundles '
        f'"{BUNDLE_ID}" "{keep}" "{tmp_path}/quarantine" "{build}"',
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "TMPDIR": str(tmp_path),
            "FAKE_MKTEMP_COUNT": str(tmp_path / "mktemp-count"),
        },
    )

    assert result.returncode != 0
    assert not list(tmp_path.glob("scarecrow-app-bundles-*"))


def test_installer_signal_cleans_prune_temp_files(tmp_path: Path) -> None:
    applications = tmp_path / "Applications"
    applications.mkdir()
    candidate = tmp_path / "candidate/ScarecrowMac.app"
    _plant_bundle(candidate)
    repo_build = tmp_path / "repo/build"
    repo_build.mkdir(parents=True)
    ls_state = tmp_path / "registrations"
    ls_state.write_text("", encoding="utf-8")
    env = _installer_env(tmp_path, applications, ls_state)
    marker = tmp_path / "find-started"
    bin_dir = tmp_path / "bin"
    fake_find = bin_dir / "find"
    fake_find.write_text(
        """#!/usr/bin/env bash
if [[ "${1:-}" == "$FAKE_BLOCK_FIND_ROOT" ]]; then
  : > "$FAKE_FIND_STARTED"
  while true; do /bin/sleep 1; done
fi
exec /usr/bin/find "$@"
""",
        encoding="utf-8",
    )
    fake_find.chmod(0o755)
    env.update(
        {
            "TMPDIR": str(tmp_path),
            "FAKE_BLOCK_FIND_ROOT": str(repo_build),
            "FAKE_FIND_STARTED": str(marker),
        }
    )
    process = subprocess.Popen(
        [str(INSTALLER), "--candidate", str(candidate)],
        cwd=ROOT,
        env={**os.environ, **env},
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    try:
        deadline = time.monotonic() + 5
        while (
            not marker.exists()
            and process.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        assert marker.exists(), "installer did not reach the blocked find shim"
        os.killpg(process.pid, signal.SIGTERM)
        _stdout, stderr = process.communicate(timeout=5)
        assert process.returncode == 143, stderr
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)

    assert not list(tmp_path.glob("scarecrow-app-bundles-*"))


def test_cleanup_removes_production_identity_from_app_and_quarantine_containers(
    tmp_path: Path,
) -> None:
    app_bundle = tmp_path / "one/ScarecrowMac.app"
    neutralized = (
        tmp_path / "repo/.logs/mac-app-quarantine/ScarecrowMac.scarecrow-bundle"
    )
    unrelated = tmp_path / "Other.app"
    _plant_bundle(app_bundle)
    _plant_bundle(neutralized)
    _plant_bundle(unrelated, "com.example.other")

    _cleanup_production_bundles(tmp_path)

    assert not app_bundle.exists()
    assert not neutralized.exists()
    assert unrelated.is_dir()


def test_duplicate_bundle_pruning_preserves_keep_and_unrelated(tmp_path: Path) -> None:
    build = tmp_path / "repo/build"
    native_build = tmp_path / "repo/native/build"
    derived = tmp_path / "DerivedData"
    private_tmp = tmp_path / "private-tmp"
    user_tmp = tmp_path / "user-tmp"
    quarantine = tmp_path / "repo/.logs/mac-app-quarantine"
    keep = private_tmp / "keep/ScarecrowMac.app"
    duplicate_paths = [
        build / "one/ScarecrowMac.app",
        native_build / "native/ScarecrowMac.app",
        derived / "two/ScarecrowMac.app",
        user_tmp / "three/ScarecrowMac.app",
    ]
    unrelated = private_tmp / "other/Other.app"
    for bundle in [keep, *duplicate_paths]:
        _plant_bundle(bundle)
    _plant_bundle(unrelated, "com.example.other")

    result = _bash(
        f'source "{LIBRARY}"; scarecrow_prune_duplicate_bundles '
        f'"{BUNDLE_ID}" "{keep}" "{quarantine}" "{build}" "{native_build}" '
        f'"{derived}" '
        f'"{private_tmp}" "{user_tmp}"'
    )

    assert result.returncode == 0, result.stderr
    assert keep.is_dir()
    assert unrelated.is_dir()
    assert all(not path.exists() for path in duplicate_paths)
    assert len(list(quarantine.iterdir())) == len(duplicate_paths)
    assert all(".app" not in item.name for item in quarantine.iterdir())
    assert all(
        not (item / "Contents/Info.plist").exists() for item in quarantine.iterdir()
    )
    assert str(keep) not in result.stderr
    for root in (build, native_build, derived, private_tmp, user_tmp):
        assert f"install.prune scan={root}" in result.stderr
    for duplicate in duplicate_paths:
        assert f"install.prune moved={duplicate}" in result.stderr


def test_duplicate_bundle_pruning_propagates_quarantine_failure(tmp_path: Path) -> None:
    build = tmp_path / "repo/native/build"
    duplicate = build / "product/ScarecrowMac.app"
    keep = tmp_path / "Applications/ScarecrowMac.app"
    invalid_quarantine = tmp_path / "not-a-directory"
    _plant_bundle(duplicate)
    _plant_bundle(keep)
    invalid_quarantine.write_text("occupied", encoding="utf-8")

    result = _bash(
        f'source "{LIBRARY}"; scarecrow_prune_duplicate_bundles '
        f'"{BUNDLE_ID}" "{keep}" "{invalid_quarantine}" "{build}"'
    )

    assert result.returncode != 0
    assert duplicate.is_dir()
    assert f"install.error prune move-failed root={build}" in result.stderr
    assert f"quarantine={invalid_quarantine}" in result.stderr


def test_duplicate_prune_reports_prior_move_before_later_failure(
    tmp_path: Path,
) -> None:
    build = tmp_path / "build"
    first = build / "a-first/ScarecrowMac.app"
    second = build / "z-second/ScarecrowMac.app"
    keep = tmp_path / "Applications/ScarecrowMac.app"
    quarantine = tmp_path / "repo/.logs/mac-app-quarantine"
    _plant_bundle(first)
    _plant_bundle(second)
    _plant_bundle(keep)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_mv = bin_dir / "mv"
    fake_mv.write_text(
        """#!/usr/bin/env bash
if [[ "$1" == *z-second* ]]; then exit 1; fi
exec /bin/mv "$@"
""",
        encoding="utf-8",
    )
    fake_mv.chmod(0o755)

    result = _bash(
        f'source "{LIBRARY}"; scarecrow_prune_duplicate_bundles '
        f'"{BUNDLE_ID}" "{keep}" "{quarantine}" "{build}"',
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )

    assert result.returncode != 0
    assert not first.exists()
    assert second.is_dir()
    assert f"install.prune moved={first}" in result.stderr
    assert (
        f"install.error prune move-failed root={build} bundle={second}" in result.stderr
    )


def test_duplicate_prune_keeps_accessible_results_from_partial_scan(
    tmp_path: Path,
) -> None:
    build = tmp_path / "build"
    duplicate = build / "accessible/ScarecrowMac.app"
    keep = tmp_path / "Applications/ScarecrowMac.app"
    quarantine = tmp_path / "repo/.logs/mac-app-quarantine"
    _plant_bundle(duplicate)
    _plant_bundle(keep)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_find = bin_dir / "find"
    fake_find.write_text(
        f"#!/usr/bin/env bash\nprintf '%s\\n' '{duplicate}'\nexit 1\n",
        encoding="utf-8",
    )
    fake_find.chmod(0o755)

    result = _bash(
        f'source "{LIBRARY}"; scarecrow_prune_duplicate_bundles '
        f'"{BUNDLE_ID}" "{keep}" "{quarantine}" "{build}"',
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}"},
    )

    assert result.returncode == 0, result.stderr
    assert not duplicate.exists()
    assert f"install.prune moved={duplicate}" in result.stderr
    assert f"install.warning prune scan-partial root={build}" in result.stderr


def test_registration_sweep_unregisters_duplicates_and_registers_target(
    tmp_path: Path,
) -> None:
    lsregister = _write_lsregister(tmp_path / "lsregister")
    target = tmp_path / "Applications/ScarecrowMac.app"
    duplicate = tmp_path / "old/ScarecrowMac.app"
    _plant_bundle(target)
    _plant_bundle(duplicate)
    state = tmp_path / "registrations"
    state.write_text(f"{duplicate}\n{target}\n{duplicate}\n", encoding="utf-8")
    call_log = tmp_path / "ls-call-log"
    env = {
        "SCARECROW_LSREGISTER": str(lsregister),
        "FAKE_LS_STATE": str(state),
        "FAKE_LS_CALL_LOG": str(call_log),
    }

    result = _bash(
        f'source "{LIBRARY}"; scarecrow_sweep_registrations '
        f'"{BUNDLE_ID}" "{target}"; scarecrow_registered_bundle_paths "{BUNDLE_ID}"',
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(target)
    assert state.read_text(encoding="utf-8").splitlines() == [str(target)]
    calls = call_log.read_text(encoding="utf-8").splitlines()
    assert "-gc" in calls
    assert calls.index("-gc") < calls.index(f"-f {target}")


def test_installer_happy_path_replaces_prunes_and_registers_once(
    tmp_path: Path,
) -> None:
    applications = tmp_path / "Applications"
    applications.mkdir()
    target = applications / "ScarecrowMac.app"
    candidate = tmp_path / "private-tmp/candidate/ScarecrowMac.app"
    derived_duplicate = tmp_path / "DerivedData/run/ScarecrowMac.app"
    user_tmp_duplicate = tmp_path / "user-tmp/run/ScarecrowMac.app"
    _plant_bundle(target, marker="old-target")
    _plant_bundle(candidate, marker="candidate")
    _plant_bundle(derived_duplicate, marker="derived-duplicate")
    _plant_bundle(user_tmp_duplicate, marker="user-tmp-duplicate")
    quarantine = tmp_path / "repo/.logs/mac-app-quarantine"
    old_bundles = [
        quarantine / f"ScarecrowMac.scarecrow-bundle.{index}" for index in range(3)
    ]
    for index, bundle in enumerate(old_bundles):
        _plant_quarantined_bundle(
            bundle, marker=f"old-copy-{index}", mtime=1_600_000_000 + index
        )
    receipt = quarantine / "install-receipt.json"
    receipt.write_text('{"run":"kept"}\n', encoding="utf-8")
    ls_state = tmp_path / "registrations"
    ls_state.write_text(
        f"{target}\n{derived_duplicate}\n{user_tmp_duplicate}\n",
        encoding="utf-8",
    )
    env = _installer_env(tmp_path, applications, ls_state)
    env.pop("SCARECROW_MAC_APP_QUARANTINE_DIR")

    result = subprocess.run(
        [str(INSTALLER), "--candidate", str(candidate), "--replace"],
        env={**os.environ, **env},
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert (target / "Contents/MacOS/build-marker").read_text() == "candidate", (
        result.stderr
    )
    assert ls_state.read_text(encoding="utf-8").splitlines() == [str(target)]
    assert not candidate.exists()
    assert not derived_duplicate.exists()
    assert not user_tmp_duplicate.exists()
    quarantined = [
        item
        for item in quarantine.iterdir()
        if item.is_dir() and (item / "Contents/Info.plist.scarecrow-disabled").is_file()
    ]
    assert len(quarantined) == 2
    assert all(".app" not in item.name for item in quarantined)
    assert all(not (item / "Contents/Info.plist").exists() for item in quarantined)
    assert all(
        (item / "Contents/Info.plist.scarecrow-disabled").is_file()
        for item in quarantined
    )
    retained_markers = {
        (item / "Contents/MacOS/build-marker").read_text() for item in quarantined
    }
    assert retained_markers.isdisjoint({f"old-copy-{index}" for index in range(3)})
    assert all(
        not (quarantine / f"ScarecrowMac.scarecrow-bundle.{index}").exists()
        for index in range(3)
    )
    assert receipt.read_text(encoding="utf-8") == '{"run":"kept"}\n'
    assert "install.quarantine-retention remove=" in result.stderr
    assert "install.copy stage-candidate" in result.stderr
    assert f"install.prune scan={tmp_path / 'DerivedData'}" in result.stderr
    assert f"install.prune moved={derived_duplicate}" in result.stderr
    assert "install.register verify-exactly-one" in result.stderr
    assert "install.neutralize previous-target" in result.stderr
    assert "install.quarantine previous-target" in result.stderr
    assert f"install.complete path={target}" in result.stderr
    assert result.stdout == ""


def test_installer_reports_the_sealed_build_stamp_without_writing_it(
    tmp_path: Path,
) -> None:
    """The plist is sealed by the signature; writing to it would invalidate it.

    Confirmed 2026-09-04 against the real installed bundle: adding one key with
    PlistBuddy turns `codesign --verify --deep --strict` into "invalid
    Info.plist (plist or signature have been modified)". The app's microphone
    grant is keyed to that signature, so the installer reads the stamp the
    build sealed in and must never author it.
    """
    applications = tmp_path / "Applications"
    applications.mkdir()
    target = applications / "ScarecrowMac.app"
    candidate = tmp_path / "candidate/ScarecrowMac.app"
    _plant_bundle(candidate)
    with (candidate / "Contents/Info.plist").open("rb") as stream:
        plist = plistlib.load(stream)
    plist[BUILD_STAMP_KEY] = "v1.2.3-4-gdeadbee-dirty"
    with (candidate / "Contents/Info.plist").open("wb") as stream:
        plistlib.dump(plist, stream)
    sealed_bytes = (candidate / "Contents/Info.plist").read_bytes()
    ls_state = tmp_path / "registrations"
    ls_state.write_text("", encoding="utf-8")
    env = _installer_env(tmp_path, applications, ls_state)

    result = subprocess.run(
        [str(INSTALLER), "--candidate", str(candidate)],
        env={**os.environ, **env},
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "build_stamp=v1.2.3-4-gdeadbee-dirty" in result.stderr
    assert (target / "Contents/Info.plist").read_bytes() == sealed_bytes


def test_installer_reports_unknown_when_the_build_left_no_stamp(
    tmp_path: Path,
) -> None:
    applications = tmp_path / "Applications"
    applications.mkdir()
    target = applications / "ScarecrowMac.app"
    candidate = tmp_path / "candidate/ScarecrowMac.app"
    _plant_bundle(candidate)
    sealed_bytes = (candidate / "Contents/Info.plist").read_bytes()
    ls_state = tmp_path / "registrations"
    ls_state.write_text("", encoding="utf-8")
    env = _installer_env(tmp_path, applications, ls_state)

    result = subprocess.run(
        [str(INSTALLER), "--candidate", str(candidate)],
        env={**os.environ, **env},
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "build_stamp=unknown" in result.stderr
    assert (target / "Contents/Info.plist").read_bytes() == sealed_bytes


def test_installer_restores_prior_target_when_duplicate_registration_survives(
    tmp_path: Path,
) -> None:
    applications = tmp_path / "Applications"
    applications.mkdir()
    target = applications / "ScarecrowMac.app"
    candidate = tmp_path / "candidate/ScarecrowMac.app"
    stale_registration = tmp_path / "gone/ScarecrowMac.app"
    _plant_bundle(target, marker="old-target")
    _plant_bundle(candidate, marker="candidate")
    quarantine = tmp_path / "repo/.logs/mac-app-quarantine"
    old_bundles = [
        quarantine / f"ScarecrowMac.scarecrow-bundle.{index}" for index in range(3)
    ]
    for index, bundle in enumerate(old_bundles):
        _plant_quarantined_bundle(
            bundle, marker=f"old-copy-{index}", mtime=1_600_000_000 + index
        )
    receipt = quarantine / "install-receipt.json"
    receipt.write_text('{"run":"kept"}\n', encoding="utf-8")
    ls_state = tmp_path / "registrations"
    ls_state.write_text(f"{target}\n{stale_registration}\n", encoding="utf-8")
    env = _installer_env(tmp_path, applications, ls_state)
    env["FAKE_LS_KEEP_DUPLICATE"] = "1"

    result = subprocess.run(
        [str(INSTALLER), "--candidate", str(candidate), "--replace"],
        env={**os.environ, **env},
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "expected exactly one registration" in result.stderr
    assert (target / "Contents/MacOS/build-marker").read_text() == "old-target", (
        result.stderr
    )
    assert all(bundle.is_dir() for bundle in old_bundles)
    assert receipt.read_text(encoding="utf-8") == '{"run":"kept"}\n'


def test_installer_escalates_quit_term_kill_without_live_signals(
    tmp_path: Path,
) -> None:
    applications = tmp_path / "Applications"
    applications.mkdir()
    target = applications / "ScarecrowMac.app"
    candidate = tmp_path / "candidate/ScarecrowMac.app"
    running = tmp_path / "running/ScarecrowMac.app"
    _plant_bundle(target, marker="old-target")
    _plant_bundle(candidate, marker="candidate")
    _plant_bundle(running, marker="running")
    ls_state = tmp_path / "registrations"
    ls_state.write_text(f"{target}\n", encoding="utf-8")
    env = _installer_env(tmp_path, applications, ls_state)
    process_state = tmp_path / "process-state"
    process_state.write_text("running\n", encoding="utf-8")
    signal_log = tmp_path / "signal-log"
    bin_dir = tmp_path / "bin"
    (bin_dir / "ps").write_text(
        """#!/usr/bin/env bash
if [[ "$(cat "$FAKE_PROCESS_STATE")" != exited ]]; then
  printf '4242 %s\n' "$FAKE_RUNNING_EXECUTABLE"
fi
""",
        encoding="utf-8",
    )
    (bin_dir / "osascript").write_text(
        """#!/usr/bin/env bash
printf 'quit\n' >> "$FAKE_SIGNAL_LOG"
""",
        encoding="utf-8",
    )
    (bin_dir / "sleep").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake_kill = bin_dir / "kill"
    fake_kill.write_text(
        """#!/usr/bin/env bash
printf '%s %s\n' "$1" "$2" >> "$FAKE_SIGNAL_LOG"
if [[ "$1" == -KILL ]]; then printf 'exited\n' > "$FAKE_PROCESS_STATE"; fi
""",
        encoding="utf-8",
    )
    for shim in (bin_dir / "ps", bin_dir / "osascript", bin_dir / "sleep", fake_kill):
        shim.chmod(0o755)
    env.update(
        {
            "FAKE_PROCESS_STATE": str(process_state),
            "FAKE_RUNNING_EXECUTABLE": str(running / "Contents/MacOS/ScarecrowMac"),
            "FAKE_SIGNAL_LOG": str(signal_log),
            "SCARECROW_KILL_COMMAND": str(fake_kill),
        }
    )

    result = subprocess.run(
        [str(INSTALLER), "--candidate", str(candidate), "--replace"],
        env={**os.environ, **env},
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert signal_log.read_text(encoding="utf-8").splitlines() == [
        "quit",
        "-TERM 4242",
        "-KILL 4242",
    ]
    assert "install.stop request-quit count=1" in result.stderr
    assert "install.stop request-term" in result.stderr
    assert "install.stop request-kill" in result.stderr
    assert process_state.read_text(encoding="utf-8").strip() == "exited"


def test_installer_guards_identity_signature_foreign_target_and_replace_flag(
    tmp_path: Path,
) -> None:
    applications = tmp_path / "Applications"
    applications.mkdir()
    candidate = tmp_path / "candidate/ScarecrowMac.app"
    target = applications / "ScarecrowMac.app"
    _plant_bundle(candidate)
    _plant_bundle(target)
    ls_state = tmp_path / "registrations"
    ls_state.write_text(f"{target}\n", encoding="utf-8")
    base_env = _installer_env(tmp_path, applications, ls_state)

    no_replace = subprocess.run(
        [str(INSTALLER), "--candidate", str(candidate)],
        env={**os.environ, **base_env},
        text=True,
        capture_output=True,
        check=False,
    )
    assert no_replace.returncode != 0
    assert "pass --replace" in no_replace.stderr

    _plant_bundle(target, "com.example.foreign")
    foreign = subprocess.run(
        [str(INSTALLER), "--candidate", str(candidate), "--replace"],
        env={**os.environ, **base_env},
        text=True,
        capture_output=True,
        check=False,
    )
    assert foreign.returncode != 0
    assert "is foreign" in foreign.stderr

    _plant_bundle(target)
    bad_signature = subprocess.run(
        [str(INSTALLER), "--candidate", str(candidate), "--replace"],
        env={**os.environ, **base_env, "FAKE_CODESIGN_FAIL": "1"},
        text=True,
        capture_output=True,
        check=False,
    )
    assert bad_signature.returncode != 0
    assert "signature verification" in bad_signature.stderr

    _plant_bundle(candidate, "com.example.wrong")
    wrong_identity = subprocess.run(
        [str(INSTALLER), "--candidate", str(candidate), "--replace"],
        env={**os.environ, **base_env},
        text=True,
        capture_output=True,
        check=False,
    )
    assert wrong_identity.returncode != 0
    assert "candidate identifier" in wrong_identity.stderr


def test_canonical_runner_wires_installer_regression() -> None:
    runner = (ROOT / "scripts/run_test_suite.sh").read_text(encoding="utf-8")
    assert "tests/test_mac_installer.py" in runner

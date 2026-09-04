from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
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
        "SCARECROW_TRASH_DIR": str(tmp_path / "Trash"),
        "SCARECROW_DERIVED_DATA_ROOT": str(tmp_path / "DerivedData"),
        "SCARECROW_PRIVATE_TMP_ROOT": str(tmp_path / "private-tmp"),
        "SCARECROW_USER_TEMP_ROOT": str(tmp_path / "user-tmp"),
        "SCARECROW_LSREGISTER": str(lsregister),
        "FAKE_LS_STATE": str(ls_state),
        "FAKE_LS_CALL_LOG": str(tmp_path / "ls-call-log"),
    }


def test_trash_neutralization_preserves_unrelated_items_and_removes_app_suffix(
    tmp_path: Path,
) -> None:
    trash = tmp_path / "Trash"
    duplicate = trash / "ScarecrowMac.app"
    numbered_duplicate = trash / "ScarecrowMac.app.1"
    unrelated = trash / "Other.app"
    numbered_unrelated = trash / "Other.app.1"
    _plant_bundle(duplicate)
    _plant_bundle(numbered_duplicate)
    _plant_bundle(unrelated, "com.example.other")
    _plant_bundle(numbered_unrelated, "com.example.other")

    result = _bash(
        f'source "{LIBRARY}"; scarecrow_neutralize_trash_bundles '
        f'"{trash}" "{BUNDLE_ID}"'
    )

    assert result.returncode == 0, result.stderr
    assert not duplicate.exists()
    assert not numbered_duplicate.exists()
    assert unrelated.is_dir()
    assert numbered_unrelated.is_dir()
    renamed = [
        item for item in trash.iterdir() if item not in {unrelated, numbered_unrelated}
    ]
    assert {item.name for item in renamed} == {
        "ScarecrowMac.scarecrow-bundle",
        "ScarecrowMac.1.scarecrow-bundle",
    }
    assert all(".app" not in item.name for item in renamed)
    assert all(not (item / "Contents/Info.plist").exists() for item in renamed)
    assert all(
        (item / "Contents/Info.plist.scarecrow-disabled").is_file() for item in renamed
    )
    assert f"install.trash neutralized={duplicate}" in result.stderr
    assert f"install.trash neutralized={numbered_duplicate}" in result.stderr


def test_cleanup_removes_production_identity_from_app_and_neutralized_containers(
    tmp_path: Path,
) -> None:
    app_bundle = tmp_path / "one/ScarecrowMac.app"
    neutralized = tmp_path / "Trash/ScarecrowMac.scarecrow-bundle"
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
    trash = tmp_path / "Trash"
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
        f'"{BUNDLE_ID}" "{keep}" "{trash}" "{build}" "{native_build}" '
        f'"{derived}" '
        f'"{private_tmp}" "{user_tmp}"'
    )

    assert result.returncode == 0, result.stderr
    assert keep.is_dir()
    assert unrelated.is_dir()
    assert all(not path.exists() for path in duplicate_paths)
    assert len(list(trash.iterdir())) == len(duplicate_paths)
    assert all(".app" not in item.name for item in trash.iterdir())
    assert all(not (item / "Contents/Info.plist").exists() for item in trash.iterdir())
    assert str(keep) not in result.stderr
    for root in (build, native_build, derived, private_tmp, user_tmp):
        assert f"install.prune scan={root}" in result.stderr
    for duplicate in duplicate_paths:
        assert f"install.prune moved={duplicate}" in result.stderr


def test_duplicate_bundle_pruning_propagates_trash_failure(tmp_path: Path) -> None:
    build = tmp_path / "repo/native/build"
    duplicate = build / "product/ScarecrowMac.app"
    keep = tmp_path / "Applications/ScarecrowMac.app"
    invalid_trash = tmp_path / "not-a-directory"
    _plant_bundle(duplicate)
    _plant_bundle(keep)
    invalid_trash.write_text("occupied", encoding="utf-8")

    result = _bash(
        f'source "{LIBRARY}"; scarecrow_prune_duplicate_bundles '
        f'"{BUNDLE_ID}" "{keep}" "{invalid_trash}" "{build}"'
    )

    assert result.returncode != 0
    assert duplicate.is_dir()
    assert f"install.error prune move-failed root={build}" in result.stderr
    assert f"trash={invalid_trash}" in result.stderr


def test_duplicate_prune_reports_prior_move_before_later_failure(
    tmp_path: Path,
) -> None:
    build = tmp_path / "build"
    first = build / "a-first/ScarecrowMac.app"
    second = build / "z-second/ScarecrowMac.app"
    keep = tmp_path / "Applications/ScarecrowMac.app"
    trash = tmp_path / "Trash"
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
        f'"{BUNDLE_ID}" "{keep}" "{trash}" "{build}"',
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
    trash = tmp_path / "Trash"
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
        f'"{BUNDLE_ID}" "{keep}" "{trash}" "{build}"',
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
    ls_state = tmp_path / "registrations"
    ls_state.write_text(
        f"{target}\n{derived_duplicate}\n{user_tmp_duplicate}\n",
        encoding="utf-8",
    )
    env = _installer_env(tmp_path, applications, ls_state)

    result = subprocess.run(
        [str(INSTALLER), "--candidate", str(candidate), "--replace"],
        env={**os.environ, **env},
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert (target / "Contents/MacOS/build-marker").read_text() == "candidate"
    assert ls_state.read_text(encoding="utf-8").splitlines() == [str(target)]
    assert not candidate.exists()
    assert not derived_duplicate.exists()
    assert not user_tmp_duplicate.exists()
    trashed_markers = {
        path.read_text(encoding="utf-8")
        for path in (tmp_path / "Trash").rglob("build-marker")
    }
    assert {
        "old-target",
        "candidate",
        "derived-duplicate",
        "user-tmp-duplicate",
    } <= trashed_markers
    assert all(".app" not in item.name for item in (tmp_path / "Trash").iterdir())
    assert all(
        not (item / "Contents/Info.plist").exists()
        for item in (tmp_path / "Trash").iterdir()
    )
    assert "install.copy stage-candidate" in result.stderr
    assert f"install.prune scan={tmp_path / 'DerivedData'}" in result.stderr
    assert f"install.prune moved={derived_duplicate}" in result.stderr
    assert "install.register verify-exactly-one" in result.stderr
    assert "install.neutralize previous-target" in result.stderr
    assert "install.trash previous-target" in result.stderr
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
    assert (target / "Contents/MacOS/build-marker").read_text() == "old-target"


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

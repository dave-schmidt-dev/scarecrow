"""Shared fakes for the Mac installer tests: hermetic bundles, tools and env.

Every environment points the installer at temporary Applications, recordings,
shim and LaunchServices state, and stubs ``ps``/``osascript``, so no test can
see, quit or signal the owner's running app or read real recordings.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIBRARY = ROOT / "scripts/lib/app_identity.sh"
INSTALLER = ROOT / "scripts/install_mac_app.sh"
BUNDLE_ID = "com.zerodelta.scarecrow.mac"
# The project's team requirement (native/ScarecrowMac-designated.req).
IDENTITY_REQUIREMENT = (
    'designated => (identifier "com.zerodelta.scarecrow.mac"'
    ' or identifier "com.zerodelta.scarecrow.shared") and anchor apple generic'
    ' and certificate leaf[subject.OU] = "4CJ49V6QHW"'
)
BUILD_STAMP_KEY = "ScarecrowBuildStamp"
sys.path.insert(0, str(ROOT / "scripts"))

from check_versions import package_version  # noqa: E402

PACKAGE_VERSION = package_version(ROOT)


def _cleanup_production_bundles(root: Path) -> None:
    for info_plist in list(root.rglob("Info.plist")):
        try:
            with info_plist.open("rb") as stream:
                identifier = plistlib.load(stream).get("CFBundleIdentifier")
        except (OSError, plistlib.InvalidFileException):
            continue
        if identifier == BUNDLE_ID:
            shutil.rmtree(info_plist.parent.parent, ignore_errors=True)


def _plant_bundle(
    path: Path,
    identifier: str = BUNDLE_ID,
    marker: str = "default",
    *,
    launcher: str = "/bin/sh",
    runtime: str = PACKAGE_VERSION,
) -> None:
    (path / "Contents/MacOS").mkdir(parents=True, exist_ok=True)
    (path / "Contents/MacOS/build-marker").write_text(marker, encoding="utf-8")
    with (path / "Contents/Info.plist").open("wb") as stream:
        plistlib.dump(
            {
                "CFBundleIdentifier": identifier,
                "CFBundleShortVersionString": "1.0",
                "ScarecrowBridgeLauncher": launcher,
                "ScarecrowRuntimeVersion": runtime,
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
    if [[ -f "$2/Contents/MacOS/build-marker" && -n "${FAKE_LS_MARKERS:-}" ]]; then
      cat "$2/Contents/MacOS/build-marker" >> "$FAKE_LS_MARKERS"
    fi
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
        "#!/usr/bin/env bash\n[[ ${FAKE_CODESIGN_FAIL:-0} != 1 ]] || exit 1\n"
        "[[ $1 == --display ]] || exit 0\n"
        "printf '%s\\n' \"${FAKE_CODESIGN_REQUIREMENT:-$FAKE_IDENTITY_REQUIREMENT}\"\n",
        encoding="utf-8",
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
        "SCARECROW_INSTALL_PYTHON": sys.executable,
        "FAKE_IDENTITY_REQUIREMENT": IDENTITY_REQUIREMENT,
        "SCARECROW_INSTALL_RECORDINGS_ROOTS": str(tmp_path / "recordings"),
        "SCARECROW_BRIDGE_SHIM_PATH": str(
            tmp_path / "Application Support/Scarecrow/Launcher/native-bridge-launch"
        ),
    }
